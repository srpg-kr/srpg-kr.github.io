from __future__ import annotations

from datetime import datetime
import json
from . import virtual
from pathlib import Path
import os
import subprocess
import time


def build_maps(
    assetstudio_cli: Path,
    bundle_store: Path,
    asset_map: Path,
    *,
    timing_path: Path | None = None,
    cache: Path | None = None,
) -> Path:
    asset_map.parent.mkdir(parents=True, exist_ok=True)
    map_name = asset_map.stem
    command = [
        str(assetstudio_cli),
        str(bundle_store),
        str(asset_map.parent),
        "--game",
        "GirlsFrontline",
        "--key_index",
        "23",
        "--map_op",
        "Both",
        "--map_type",
        "JSON",
        "--map_name",
        map_name,
        "--types",
        "TextAsset",
        "Texture2D",
        "Animator",
        *(["MonoBehaviour"] if (bundle_store / virtual.INDEX).is_file() else []),
    ]
    generated = asset_map.parent / f"{map_name}.json"
    timing_path = timing_path or asset_map.with_suffix(".timing.json")
    timing_path.parent.mkdir(parents=True, exist_ok=True)
    timing = {
        "started_at": datetime.now().astimezone().isoformat(),
        "status": "running",
        "bundle_store": str(bundle_store),
        "asset_map": str(generated),
        "map_op": "Both",
    }
    timing_path.write_text(json.dumps(timing, indent=2) + "\n", encoding="utf-8")
    print(f"Asset-map build started: {timing['started_at']}", flush=True)
    started = time.perf_counter()
    status = "failed"
    try:
        env = os.environ.copy()
        env.pop("GFL2_BUNDLE_LIST", None)
        env.pop("GFL2_MAP_CACHE", None)
        if cache:
            env["GFL2_MAP_CACHE"] = str(cache)
        subprocess.run(command, cwd=assetstudio_cli.parent, check=True, env=env)
        if not generated.exists():
            raise RuntimeError(f"AssetStudio did not create {generated}")
        status = "completed"
    finally:
        elapsed = time.perf_counter() - started
        timing.update(
            status=status,
            finished_at=datetime.now().astimezone().isoformat(),
            duration_seconds=elapsed,
        )
        timing_path.write_text(json.dumps(timing, indent=2) + "\n", encoding="utf-8")
        print(
            f"Asset-map build {status}: {elapsed:.2f}s ({elapsed / 60:.2f} min); "
            f"timing: {timing_path}", flush=True,
        )
    return generated


def dump_catalog(catalog_dumper: Path, catalog_bin: Path) -> Path:
    subprocess.run([str(catalog_dumper), "dump", str(catalog_bin)], cwd=catalog_dumper.parent, check=True)
    dumped = catalog_bin.with_name(catalog_bin.name + ".dumped.json")
    if not dumped.exists():
        raise RuntimeError(f"catalog dumper did not create {dumped}")
    return dumped
