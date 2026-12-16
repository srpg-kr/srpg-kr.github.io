"""One active CDN store. Only changed files pass through .pending."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter
from pathlib import Path
import hashlib
import json
import os
import re
import shutil

from . import snapshot, virtual
from .download import download_file, fetch_bytes, fetch_json, parse_version_text


def valid(path, item):
    if not path.is_file() or path.stat().st_size != item.size:
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "md5").hexdigest().lower() == item.digest.lower()


def _atomic_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf8")
    tmp.replace(path)


def _recover(root, config):
    """A journal exists only between the first replacement and map publication."""
    backup = root / ".rollback"
    committed = root / ".committed"
    for directory in (backup, committed):
        if directory.resolve() != directory:
            raise ValueError(f"Unexpected transaction path: {directory}")
    journal = backup / "changes.json"
    if journal.exists():
        record = json.loads(journal.read_bytes())
        changes = record["files"]
        version = record["version"]
        if not version.isdigit():
            raise ValueError(version)
        if (backup / "cab.bin").is_file():
            (backup / "cab.bin").replace(snapshot.cab_path(config, version))
        for name, existed in changes.items():
            dest = root / name
            if dest.resolve().parent not in (root, root / "virtual"):
                raise ValueError(f"Unsafe restore target {dest}")
            saved = backup / name
            if name in record["staged"] and dest.is_file() and (saved.exists() or not existed):
                dest.replace(root / ".pending" / name)
            if saved.is_file():
                saved.replace(dest)
            elif not existed:
                dest.unlink(missing_ok=True)
        virtual.entries.cache_clear()
        journal.unlink()
    if committed.exists():
        # Only retire files listed by our own completed transaction.
        receipt = committed / "changes.json"
        if receipt.is_file():
            for name in json.loads(receipt.read_bytes())["files"]:
                file = committed / name
                if file.resolve().parent not in (committed, committed / "virtual"):
                    raise ValueError(file)
                file.unlink(missing_ok=True)
            receipt.unlink()
    for directory in (backup, committed):
        if directory.exists():
            for name in ("changes.tmp", "cab.bin", "bundle-index.jsonl"):
                (directory / name).unlink(missing_ok=True)
            if (directory / "virtual").is_dir():
                (directory / "virtual").rmdir()
            directory.rmdir()


def _publish(config, root, version, staged, retired, rebuild):
    pending = root / ".pending"
    backup = root / ".rollback"
    managed = {"Version.txt", "sync.json", "current.json", "verified.json", *staged, *retired}
    if rebuild:
        managed.update(("virtual/" + virtual.INDEX, "virtual/hashes.tsv", "assets_map.json",
                        "map-timing.json"))
    backup.mkdir()
    (backup / "virtual").mkdir()
    changes = {name: (root / name).is_file() for name in managed}
    if rebuild:
        # The CLI atomically replaces the cache, but writes the CAB map in place.
        cache = root / "bundle-index.jsonl"
        if cache.is_file():
            changes[cache.name] = True
            shutil.copyfile(cache, backup / cache.name)
        cab = snapshot.cab_path(config, version)
        if cab.is_file():
            shutil.copyfile(cab, backup / "cab.bin")
    _atomic_json(backup / "changes.json", {
        "files": changes, "staged": sorted(staged), "version": version,
    })
    try:
        for name, exists in changes.items():
            if exists and name != "bundle-index.jsonl":
                (root / name).replace(backup / name)
        for name in staged | {"Version.txt", "sync.json", "verified.json"}:
            (pending / name).replace(root / name)
        active = snapshot.prepare(config, root, version, rebuild=rebuild)
        _atomic_json(root / "current.json", {"version": version})
        backup.rename(root / ".committed")
    except BaseException:
        _recover(root, config)
        raise
    _recover(root, config)
    return active


def sync(config, *, verify=False, reuse=False):
    root = (config.paths.vfs_root / "raw").resolve()
    root.mkdir(parents=True, exist_ok=True)
    # OS releases the writer lock even after a forced shutdown.
    with (root / ".sync.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _recover(root, config)
        return _sync(config, root, verify, reuse)


def _sync(config, root, verify, reuse):
    cdn = config.cdn
    zone = fetch_json(cdn.zone_api)["data"]
    version = str(zone["ResVersion"]).split(".")[-1]
    if not version.isdigit():
        raise ValueError(f"Invalid resource version: {version}")
    prefix = zone["ResUrlCdn"].rstrip("/") + "/" + cdn.platform_folder
    text = fetch_bytes(f"{prefix}/{version}/Version.txt").decode("utf-8-sig")
    required = {cdn.vfs_name + ".gf", f"catalog_main_{version}.bin"}
    manifest = parse_version_text(text)
    if not required <= manifest.keys():
        raise ValueError("Missing VFS or catalog in CDN manifest")
    items = [i for i in manifest.values() if i.name.endswith(".bundle") or i.name in required]
    for i in items:
        if (not re.fullmatch(r"[0-9a-f]{32}\.bundle", i.name) and i.name not in required
                or not i.version.isdigit() or not re.fullmatch(r"[0-9a-fA-F]{32}", i.digest)
                or i.size <= 0):
            raise ValueError(i)
    old_file = root / "Version.txt"
    old = parse_version_text(old_file.read_text("utf8")) if old_file.exists() else {}
    retired = {n for n in old.keys() - manifest.keys() if re.fullmatch(r"[0-9a-f]{32}\.bundle", n)}
    for name in old.keys() - manifest.keys():
        if re.fullmatch(r"catalog_main_\d+\.bin", name):
            retired.update((name, name + ".dumped.json", name + ".bundles.json"))
    pending = root / ".pending"
    if pending.resolve() != pending:
        raise ValueError(pending)
    pending.mkdir(exist_ok=True)
    cache = root / "verified.json"
    stamps = json.loads(cache.read_bytes()) if cache.exists() and not verify else {}
    sources = [p for p in root.iterdir() if p.name.isdigit() and p.is_dir()]
    sources.extend(config.paths.work_root.glob("*/downloaded"))
    print(f"Raw store {version}: {len(items)} files, {sum(i.size for i in items)/2**30:.2f} GiB")

    def get(item):
        current = root / item.name
        if current.is_file():
            st = current.stat()
            if st.st_size == item.size and stamps.get(item.name) == [item.digest, st.st_mtime_ns]:
                return "unchanged"
            if valid(current, item):
                return "verified"
        target = pending / item.name
        if valid(target, item):
            return "resumed"
        for folder in sources:
            source = folder / item.name
            if valid(source, item):
                target.unlink(missing_ok=True)
                try:
                    os.link(source, target)
                except OSError:
                    shutil.copyfile(source, target)
                return "reused"
        url = f"{prefix}/{item.version}/{item.name}"
        for _ in range(3):
            download_file(url, target, item.size, retries=cdn.retries)
            if valid(target, item):
                return "downloaded"
        raise ValueError("MD5 mismatch: " + item.name)

    counts, sizes = Counter(), Counter()
    staged, verified = set(), {}
    with ThreadPoolExecutor(cdn.concurrency) as pool:
        futures = {pool.submit(get, item): item for item in sorted(items, key=lambda x: -x.size)}
        for n, future in enumerate(as_completed(futures), 1):
            item = futures[future]
            action = future.result()
            if action not in ("verified", "unchanged"):
                staged.add(item.name)
            file = (pending if item.name in staged else root) / item.name
            verified[item.name] = [item.digest, file.stat().st_mtime_ns]
            counts[action] += 1
            sizes[action] += item.size
            if n % 1000 == 0 or n == len(items):
                print(n, dict(counts), dict(sizes), flush=True)
    marker = root / "current.json"
    current_version = json.loads(marker.read_bytes())["version"] if marker.exists() else None
    rebuild = (current_version != version or bool(retired) or not snapshot.maps_exist(config, root, version)
               or any(i.name not in old or i.digest != old[i.name].digest for i in items))
    if reuse and rebuild:
        raise SystemExit("No matching map for this version. Run sync-map first.")
    if f"catalog_main_{version}.bin" in staged:
        retired.update(f"catalog_main_{version}.bin.{suffix}.json" for suffix in ("dumped", "bundles"))
    if not rebuild and not staged and not retired and snapshot.activate(config, root, version).paths.catalog.is_file():
        _atomic_json(root / "verified.json", verified)
        _atomic_json(root / "sync.json", {"version": version, "counts": counts, "bytes": sizes})
        return snapshot.current(config)
    _atomic_json(pending / "verified.json", verified)
    _atomic_json(pending / "sync.json", {"version": version, "counts": counts, "bytes": sizes})
    (pending / "Version.txt").write_text(text, encoding="utf8", newline="")
    return _publish(config, root, version, staged, retired, rebuild)


if __name__ == "__main__":
    from .config import load_config
    sync(load_config(Path(__file__).parents[1] / "live2d_pipeline.local.toml"), verify=True)
