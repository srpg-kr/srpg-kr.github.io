from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tomllib


@dataclass(frozen=True)
class Paths:
    vfs_root: Path
    bundle_store: Path
    baseline_download_dir: Path | None
    assetstudio_cli: Path
    catalog_dumper: Path
    asset_map: Path
    catalog: Path
    resources: Path
    work_root: Path
    raw_vfs: bool = False


@dataclass(frozen=True)
class CDN:
    zone_api: str
    platform_folder: str = "AssetBundles_Windows"
    vfs_name: str = "08dfe7d89b6fe56375d6dfec87ffcc8a"
    concurrency: int = 12
    retries: int = 8
    compare_digest: bool = False


@dataclass(frozen=True)
class Config:
    paths: Paths
    cdn: CDN
    model_roots: dict[str, str]


def _path(value: str, base: Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (base / path).resolve()


def load_config(path: Path) -> Config:
    path = path.resolve()
    with path.open("rb") as stream:
        raw = tomllib.load(stream)
    base = path.parent
    p = raw["paths"]
    paths = Paths(
        vfs_root=_path(p["vfs_root"], base),
        bundle_store=_path(p["bundle_store"], base),
        baseline_download_dir=(
            _path(p["baseline_download_dir"], base)
            if p.get("baseline_download_dir")
            else None
        ),
        assetstudio_cli=_path(p["assetstudio_cli"], base),
        catalog_dumper=_path(p["catalog_dumper"], base),
        asset_map=_path(p["asset_map"], base),
        catalog=_path(p["catalog"], base),
        resources=_path(p["resources"], base),
        work_root=_path(p["work_root"], base),
        raw_vfs=p.get("raw_vfs", False),
    )
    c = raw["cdn"]
    return Config(
        paths=paths,
        cdn=CDN(
            zone_api=c["zone_api"],
            platform_folder=c.get("platform_folder", "AssetBundles_Windows"),
            vfs_name=c.get("vfs_name", "08dfe7d89b6fe56375d6dfec87ffcc8a"),
            concurrency=int(c.get("concurrency", 12)),
            retries=int(c.get("retries", 8)),
            compare_digest=bool(c.get("compare_digest", False)),
        ),
        model_roots={key.casefold(): value for key, value in raw.get("model_roots", {}).items()},
    )
