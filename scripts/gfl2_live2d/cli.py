from __future__ import annotations

import argparse
import hashlib
from datetime import datetime
import json
from pathlib import Path
import shutil
import sys

from . import raw_sync, snapshot
from .asset_map import AssetMap
from .build import build_maps, dump_catalog
from .catalog import Catalog
from .config import Config, load_config
from .download import download_diff
from .extract import Extractor, write_report
from .repair import repair_store
from .unity import UnityReader
from .vfs import extract_changed_bundles, find_and_unpack_definition


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="live2d_pipeline.py",
        description="Download, resolve, and extract GFL2 CN Live2D assets.",
    )
    result.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).parents[1] / "live2d_pipeline.local.toml",
    )
    commands = result.add_subparsers(dest="command", required=True)

    extract = commands.add_parser("extract", help="extract models from an existing asset map")
    extract.add_argument("--models", nargs="*", default=[])
    extract.add_argument("--output", type=Path)
    extract.add_argument("--include-existing", action="store_true")
    extract.add_argument("--allow-incomplete", action="store_true")
    extract.add_argument("--report", type=Path)

    probe = commands.add_parser("probe", help="show model path resolution without writing assets")
    probe.add_argument("--models", nargs="*", default=[])

    download = commands.add_parser("download", help="download the CDN difference")
    download.add_argument("--from-version", required=True)
    download.add_argument("--run-dir", type=Path, required=True)

    unpack = commands.add_parser("unpack-vfs", help="extract changed hidden VFS bundles")
    unpack.add_argument("--download-dir", type=Path, required=True)
    unpack.add_argument("--run-dir", type=Path, required=True)

    repair = commands.add_parser(
        "repair-store",
        help="download and install pool bundles missing from the local VFS store",
    )
    repair.add_argument("--run-dir", type=Path, required=True)

    commands.add_parser("sync-map", help="verify CDN bundles and publish a VFS map without extracting models")
    commands.add_parser("build-map", help="rebuild AssetStudio asset and CAB maps")

    dump = commands.add_parser("dump-catalog", help="dump an Addressables catalog binary")
    dump.add_argument("catalog_bin", type=Path)

    run = commands.add_parser("run", help="run the complete update pipeline")
    run.add_argument("--from-version")
    run.add_argument("--run-dir", type=Path, help="reuse a previous run directory")
    run.add_argument("--allow-incomplete", action="store_true")
    run.add_argument(
        "--reuse-asset-map",
        action="store_true",
        help=(
            "skip AssetStudio map rebuilding and use the configured asset map; "
            "safe only when that map already represents the current bundle store"
        ),
    )
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if not args.config.exists():
        raise SystemExit(
            f"configuration not found: {args.config}\n"
            "Copy scripts/live2d_pipeline.example.toml to "
            "scripts/live2d_pipeline.local.toml and adjust paths."
        )
    config = load_config(args.config)
    if args.command == "sync-map":
        raw_sync.sync(config, verify=True)
        return 0
    if config.paths.raw_vfs:
        if args.command in ("extract", "probe", "build-map"):
            config = snapshot.current(config)
        if args.command == "build-map":
            root = config.paths.bundle_store.parent
            snapshot.prepare(config, root, json.loads((root / "current.json").read_bytes())["version"], rebuild=True)
            return 0
        if args.command in ("repair-store", "unpack-vfs"):
            raise SystemExit("Use sync-map to repair the raw snapshot")
    if args.command == "download":
        outcome = download_diff(config.cdn, args.from_version, args.run_dir.resolve())
        print(f"Downloaded {len(outcome.files)} changed files for {outcome.latest_version}")
        return 0
    if args.command == "unpack-vfs":
        definition = find_and_unpack_definition(
            args.download_dir.resolve(), config.cdn.vfs_name, args.run_dir.resolve() / "definition"
        )
        written = extract_changed_bundles(
            definition,
            args.download_dir.resolve(),
            config.paths.bundle_store,
            args.run_dir.resolve(),
        )
        print(f"Extracted {len(written)} changed Unity bundles")
        return 0
    if args.command == "repair-store":
        outcome = repair_store(config, args.run_dir.resolve())
        print(
            f"Store repair completed for {outcome.latest_version}: "
            f"{outcome.downloaded} downloaded, {outcome.extracted} installed"
        )
        return 0
    if args.command == "build-map":
        path = build_maps(
            config.paths.assetstudio_cli, config.paths.bundle_store, config.paths.asset_map
        )
        print(path)
        return 0
    if args.command == "dump-catalog":
        print(dump_catalog(config.paths.catalog_dumper, args.catalog_bin.resolve()))
        return 0
    if args.command in ("extract", "probe"):
        return _extract_or_probe(config, args)
    if args.command == "run":
        return _run(config, args)
    return 2


def _components(config: Config, catalog_path: Path | None = None):
    print("Loading asset map...")
    asset_map = AssetMap(config.paths.asset_map)
    print("Loading Addressables catalog...")
    catalog = Catalog(catalog_path or config.paths.catalog)
    unity = UnityReader(
        assetstudio_cli=config.paths.assetstudio_cli,
        asset_map_path=config.paths.asset_map,
    )
    print("Recovering original Live2D roots from motion metadata...")
    extractor = Extractor(asset_map, catalog, unity, model_roots=config.model_roots)
    return asset_map, catalog, unity, extractor


def _extract_or_probe(config: Config, args: argparse.Namespace) -> int:
    _asset_map, _catalog, _unity, extractor = _components(config)
    output = (args.output.resolve() if getattr(args, "output", None) else config.paths.resources)
    models = extractor.select_models(
        output,
        requested=args.models,
        include_existing=getattr(args, "include_existing", False) or args.command == "probe",
    )
    if args.models and not models:
        print("No matching model3 assets were found.", file=sys.stderr)
        return 2
    if args.command == "probe":
        for asset in models:
            root = extractor.model_root(asset)
            print(f"{asset.name}\t{root or 'UNRESOLVED'}\t{asset.source}")
        print(f"{len(models)} model(s)")
        return 0 if all(
            extractor.model_root(asset) for asset in models
        ) else 1
    report = extractor.extract(output, models, allow_incomplete=args.allow_incomplete)
    report_path = (
        args.report.resolve()
        if args.report
        else config.paths.work_root / "extract-report.json"
    )
    write_report(report, report_path)
    _print_report(report.to_dict(), report_path)
    return 0 if report.complete else 1


def _run(config: Config, args: argparse.Namespace) -> int:
    state_path = config.paths.work_root / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    from_version = args.from_version or state.get("last_version")
    if config.paths.raw_vfs:
        from_version = from_version or "initial"
    if not from_version:
        raise SystemExit("--from-version is required for the first run")
    if args.run_dir:
        run_dir = args.run_dir.resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        run_dir = config.paths.work_root / f"{from_version}-{stamp}"
        run_dir.mkdir(parents=True, exist_ok=False)
    print(f"Run directory: {run_dir}")
    if config.paths.raw_vfs:
        config = raw_sync.sync(config, reuse=args.reuse_asset_map)
        root = config.paths.bundle_store.parent
        version = json.loads((root / "current.json").read_bytes())["version"]
        previous = config.paths.work_root / "last-success-hashes.tsv"
        if (from_version != state.get("last_version") or not previous.is_file()
                or state.get("hashes_sha256") != hashlib.sha256(previous.read_bytes()).hexdigest()):
            previous = None
        bundles = snapshot.changed_sources(config.paths.bundle_store, previous)
        print(f"VFS {version}: {len(bundles)} changed logical bundles")
        return _finish(config, args, state_path, run_dir, config.paths.catalog, bundles, version)
    _seed_baseline(config, state, run_dir)
    outcome = download_diff(config.cdn, from_version, run_dir)
    print(f"Downloaded {len(outcome.files)} changed files")
    if not outcome.files:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "last_version": outcome.latest_version,
                    "last_run": str(run_dir),
                    "catalog": str(state.get("catalog", config.paths.catalog)),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"No CDN changes; state is current at {outcome.latest_version}")
        return 0
    download_dir = run_dir / "downloaded"
    definition = find_and_unpack_definition(
        download_dir, config.cdn.vfs_name, run_dir / "definition"
    )
    bundles = extract_changed_bundles(
        definition, download_dir, config.paths.bundle_store, run_dir
    )
    print(f"Extracted {len(bundles)} changed Unity bundles")
    if args.reuse_asset_map:
        if not config.paths.asset_map.is_file() or config.paths.asset_map.stat().st_size == 0:
            raise SystemExit(
                "--reuse-asset-map was requested, but the configured asset map "
                f"is missing or empty: {config.paths.asset_map}"
            )
        print(
            f"Reusing existing asset map: {config.paths.asset_map}\n"
            "AssetStudio map rebuilding was skipped. This is safe only if the map "
            "was built after these bundles were installed."
        )
    else:
        build_maps(
            config.paths.assetstudio_cli, config.paths.bundle_store, config.paths.asset_map,
            timing_path=run_dir / "asset-map-timing.json",
        )
    catalog_bins = sorted(download_dir.rglob(f"catalog_main_{outcome.latest_version}.bin"))
    if catalog_bins:
        catalog_path = dump_catalog(config.paths.catalog_dumper, catalog_bins[0])
        saved_catalog = config.paths.vfs_root / "catalogs" / catalog_path.name
        saved_catalog.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(catalog_path, saved_catalog)
        catalog_path = saved_catalog
    else:
        catalog_path = Path(state.get("catalog", config.paths.catalog))
        print(f"No new catalog binary in the diff; using {catalog_path}")
    return _finish(config, args, state_path, run_dir, catalog_path, bundles, outcome.latest_version)


def _finish(config, args, state_path, run_dir, catalog_path, bundles, version):
    _asset_map, _catalog, _unity, extractor = _components(config, catalog_path)
    new_models = extractor.select_models(config.paths.resources)
    changed_models = extractor.affected_models(bundles) if bundles else []
    # Prefabs can change without a model3 or texture change.
    if config.paths.raw_vfs and bundles:
        custom = [p.parent.name for p in config.paths.resources.glob("*/*.custom.json")]
        if custom:
            changed_models.extend(extractor.select_models(
                config.paths.resources, requested=custom, include_existing=True))
    models_by_name = {
        extractor.canonical_name(model).casefold(): model
        for model in [*new_models, *changed_models]
    }
    models = sorted(models_by_name.values(), key=lambda model: model.name.casefold())
    print(f"Models selected: {len(new_models)} new, {len(changed_models)} affected by changes")
    report = extractor.extract(
        config.paths.resources,
        models,
        allow_incomplete=args.allow_incomplete,
        replace_existing=True,
    )
    report_path = run_dir / "extraction-report.json"
    write_report(report, report_path)
    _print_report(report.to_dict(), report_path)
    if report.complete:
        _save_success(config, state_path, run_dir, version, catalog_path)
        print(f"State advanced to {version}")
        return 0
    print("State was not advanced because extraction is incomplete.", file=sys.stderr)
    return 1


def _save_success(config, state_path, run_dir, version, catalog_path):
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state = {"last_version": version, "last_run": str(run_dir), "catalog": str(catalog_path)}
    if config.paths.raw_vfs:
        previous = config.paths.work_root / "last-success-hashes.tsv"
        tmp = previous.with_suffix(".tmp")
        shutil.copyfile(config.paths.bundle_store / "hashes.tsv", tmp)
        state["hashes_sha256"] = hashlib.sha256(tmp.read_bytes()).hexdigest()
        tmp.replace(previous)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    tmp.replace(state_path)


def _seed_baseline(config: Config, state: dict, run_dir: Path) -> None:
    source = config.paths.baseline_download_dir
    marker = run_dir / "baseline-seeded.txt"
    if state or source is None or not source.exists() or marker.exists():
        return
    print(f"Importing first-run baseline bundles from {source}")
    baseline_run = run_dir / "baseline"
    definition = find_and_unpack_definition(
        source,
        config.cdn.vfs_name,
        baseline_run / "definition",
    )
    written = extract_changed_bundles(
        definition,
        source,
        config.paths.bundle_store,
        baseline_run,
    )
    marker.write_text(f"{len(written)} bundles\n", encoding="utf-8")
    print(f"Imported {len(written)} baseline Unity bundles")


def _print_report(data: dict, path: Path) -> None:
    summary = data["summary"]
    print(
        f"Models: {summary['models']}; complete: {summary['complete']}; "
        f"incomplete: {summary['incomplete']}"
    )
    for model in data["models"]:
        if model.get("warnings"):
            print(f"  {model['model']}: {'; '.join(model['warnings'])}")
        if model["errors"]:
            print(f"  {model['model']}: {'; '.join(model['errors'])}", file=sys.stderr)
    print(f"Report: {path}")
