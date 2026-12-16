from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tomllib


@dataclass(frozen=True)
class Paths:
    bundle_store: Path
    asset_map: Path
    assetstudio_cli: Path
    catalog_dumper: Path
    dummy_dlls: Path
    cache_root: Path
    output_root: Path
    baseline_parsed_dir: Path | None
    manifest_overrides: Path | None


@dataclass(frozen=True)
class CDN:
    zone_api: str
    translation_url: str
    platform_folder: str = "AssetBundles_Windows"


@dataclass(frozen=True)
class Config:
    paths: Paths
    cdn: CDN


def _path(value: str, base: Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (base / path).resolve()


def _optional_path(value: str | None, base: Path) -> Path | None:
    return _path(value, base) if value else None


def load_config(path: Path) -> Config:
    path = path.resolve()
    with path.open("rb") as stream:
        raw = tomllib.load(stream)
    base = path.parent
    p = raw["paths"]
    c = raw["cdn"]
    if p.get("raw_root"):
        root = _path(p["raw_root"], base)
        if (root / ".rollback").exists() or not (root / "current.json").is_file():
            raise RuntimeError("Finish sync-map before extracting Books")
        p["bundle_store"] = str(root / "virtual")
        p["asset_map"] = str(root / "assets_map.json")
    return Config(
        paths=Paths(
            bundle_store=_path(p["bundle_store"], base),
            asset_map=_path(p["asset_map"], base),
            assetstudio_cli=_path(p["assetstudio_cli"], base),
            catalog_dumper=_path(p["catalog_dumper"], base),
            dummy_dlls=_path(p["dummy_dlls"], base),
            cache_root=_path(p["cache_root"], base),
            output_root=_path(p["output_root"], base),
            baseline_parsed_dir=_optional_path(p.get("baseline_parsed_dir"), base),
            manifest_overrides=_optional_path(p.get("manifest_overrides"), base),
        ),
        cdn=CDN(
            zone_api=c["zone_api"],
            translation_url=c["translation_url"],
            platform_folder=c.get("platform_folder", "AssetBundles_Windows"),
        ),
    )
