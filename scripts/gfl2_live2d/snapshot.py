"""Publish a matching VFS index, CAB/asset maps and catalog as a unit."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile

from .build import build_maps, dump_catalog
from .virtual import build_index


def activate(config, root, version):
    return replace(config, paths=replace(
        config.paths, bundle_store=root / "virtual", asset_map=root / "assets_map.json",
        catalog=root / f"catalog_main_{version}.bin.dumped.json",
    ))


def current(config):
    base = config.paths.vfs_root / "raw"
    marker = base / "current.json"
    if not marker.exists():
        raise RuntimeError("Run sync-map first to initialize the raw VFS")
    if (base / ".rollback").exists() or not (base / "Version.txt").exists():
        raise RuntimeError("Incomplete raw store. Finish sync-map first.")
    return activate(config, base, json.loads(marker.read_bytes())["version"])


def cab_path(config, version):
    return config.paths.assetstudio_cli.parent / "Maps" / f"assets_{version}.bin"


def maps_exist(config, root, version):
    cab = cab_path(config, version)
    return all(p.is_file() and p.stat().st_size for p in (
        cab, root / "assets_map.json", root / "bundle-index.jsonl",
        root / "virtual/gfl2-vfs.tsv", root / "virtual/hashes.tsv"))


def prepare(config, root, version, *, rebuild=False):
    """Only call on an MD5-verified snapshot."""
    config = activate(config, root, version)
    paths = config.paths
    name = "assets_" + version
    cab = cab_path(config, version)
    if rebuild or not maps_exist(config, root, version):
        folder = build_index(root, config.cdn.vfs_name)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            generated = build_maps(
                paths.assetstudio_cli, folder, Path(tmp) / (name + ".json"),
                timing_path=root / "map-timing.json", cache=root / "bundle-index.jsonl",
            )
            assets = json.loads(generated.read_bytes())
            if not cab.exists() or not any(x["Type"] == "MonoBehaviour" and
                    x["Name"].endswith(".moc3") for x in assets):
                raise RuntimeError("Missing CAB or Cubism index. Check VFS-enabled AssetStudio build.")
            if any(Path(x["Source"]).parent != folder for x in assets):
                raise RuntimeError("Asset map contains non-VFS sources")
            generated.replace(paths.asset_map)
            timing = root / "map-timing.json"
            report = json.loads(timing.read_bytes())
            report.update(asset_map=str(paths.asset_map), cab_map=str(cab), assets=len(assets))
            timing.write_text(json.dumps(report, indent=2), encoding="utf8")
    if not paths.catalog.exists():
        dump_catalog(paths.catalog_dumper, root / f"catalog_main_{version}.bin")
    return config


def changed_sources(folder, previous):
    def hashes(file):
        return dict(row.split("\t") for row in file.read_text("ascii").splitlines())
    before = hashes(previous) if previous and previous.is_file() else {}
    return [folder / name for name, digest in hashes(folder / "hashes.tsv").items()
            if before.get(name) != digest]
