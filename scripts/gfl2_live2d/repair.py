from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
import json
from pathlib import Path

from .config import Config
from .download import VersionFile, download_file, fetch_bytes, fetch_json, parse_version_text
from .vfs import VFSDefinition, extract_changed_bundles, find_and_unpack_definition


@dataclass(frozen=True)
class RepairResult:
    latest_version: str
    downloaded: int
    downloaded_bytes: int
    extracted: int
    unavailable: tuple[str, ...]


def repair_store(config: Config, run_dir: Path) -> RepairResult:
    run_dir.mkdir(parents=True, exist_ok=True)
    download_dir = run_dir / "downloaded"
    download_dir.mkdir(parents=True, exist_ok=True)

    zone = fetch_json(config.cdn.zone_api)["data"]
    cdn_url = str(zone["ResUrlCdn"]).rstrip("/") + "/"
    latest = str(zone["ResVersion"]).split(".")[-1]
    prefix = f"{cdn_url}{config.cdn.platform_folder}"
    version_text = fetch_bytes(f"{prefix}/{latest}/Version.txt").decode("utf-8-sig")
    manifest = parse_version_text(version_text)
    (run_dir / "Version.txt").write_text(version_text, encoding="utf-8")

    definition_item = next(
        (
            item
            for item in manifest.values()
            if Path(item.name).stem.casefold() == config.cdn.vfs_name.casefold()
        ),
        None,
    )
    if definition_item is None:
        raise RuntimeError(f"VFS definition {config.cdn.vfs_name} is absent from Version.txt")
    _download_manifest_item(config, prefix, definition_item, download_dir)
    definition_path = find_and_unpack_definition(
        download_dir,
        config.cdn.vfs_name,
        run_dir / "definition",
    )

    definition = VFSDefinition(definition_path)
    missing, unavailable = missing_pool_files(
        definition,
        manifest,
        config.paths.bundle_store,
    )
    total_bytes = sum(item.size for item in missing)
    print(
        f"Store repair: {len(missing)} missing pool bundles "
        f"({total_bytes / (1024 ** 3):.2f} GiB)"
    )
    if unavailable:
        print(f"  {len(unavailable)} VFS pools are absent from Version.txt")

    completed_bytes = 0
    with ThreadPoolExecutor(max_workers=config.cdn.concurrency) as executor:
        futures = {
            executor.submit(
                _download_manifest_item,
                config,
                prefix,
                item,
                download_dir,
            ): item
            for item in missing
        }
        for index, future in enumerate(as_completed(futures), start=1):
            future.result()
            completed_bytes += futures[future].size
            if index == len(futures) or index % 25 == 0:
                print(
                    f"  [{index}/{len(futures)}] "
                    f"{completed_bytes / (1024 ** 3):.2f}/{total_bytes / (1024 ** 3):.2f} GiB"
                )

    extracted = extract_changed_bundles(
        definition_path,
        download_dir,
        config.paths.bundle_store,
        run_dir,
    )
    print(f"Installed {len(extracted)} direct and hidden Unity bundles")

    remaining, remaining_unavailable = missing_pool_files(
        definition,
        manifest,
        config.paths.bundle_store,
    )
    if remaining:
        raise RuntimeError(f"store repair left {len(remaining)} pool bundles missing")

    result = RepairResult(
        latest_version=latest,
        downloaded=len(missing),
        downloaded_bytes=total_bytes,
        extracted=len(extracted),
        unavailable=tuple(sorted(set((*unavailable, *remaining_unavailable)))),
    )
    (run_dir / "repair-report.json").write_text(
        json.dumps(asdict(result), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return result


def missing_pool_files(
    definition: VFSDefinition,
    manifest: dict[str, VersionFile],
    bundle_store: Path,
) -> tuple[tuple[VersionFile, ...], tuple[str, ...]]:
    missing: dict[str, VersionFile] = {}
    unavailable: list[str] = []
    for item in definition.files:
        if Path(item.name).stem.casefold() != item.pool_hash.casefold():
            continue
        version_item = manifest.get(item.name)
        if version_item is None:
            if not (bundle_store / item.name).is_file():
                unavailable.append(item.name)
            continue
        destination = bundle_store / item.name
        if destination.is_file() and destination.stat().st_size == version_item.size:
            continue
        missing[item.name] = version_item
    return tuple(missing.values()), tuple(unavailable)


def _download_manifest_item(
    config: Config,
    prefix: str,
    item: VersionFile,
    download_dir: Path,
) -> None:
    destination = download_dir / item.name
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file() and destination.stat().st_size == item.size:
        return
    download_file(
        f"{prefix}/{item.version}/{item.name}",
        destination,
        item.size,
        retries=config.cdn.retries,
    )
