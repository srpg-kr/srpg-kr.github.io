from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import urllib.request
from zipfile import ZipFile

from gfl2_live2d.build import dump_catalog
from gfl2_live2d import virtual
from gfl2_live2d.catalog import Catalog
from gfl2_live2d.download import (
    download_file,
    fetch_bytes,
    fetch_json,
    parse_version_text,
)

from .config import Config
from .legacy import (
    LegacyBook,
    ensure_legacy_dump_cache,
    find_exported_dump,
    find_path_mapping_dump,
    parse_book_dump,
    parse_path_mapping_dump,
    resolve_legacy_book,
)
from .protobuf import (
    Fields,
    first_int,
    first_text,
    language_id,
    load_locale as _load_locale,
    nested_int,
    parse_table,
)


REQUIRED_TABLES = {
    "Avg3dContentData.bytes",
    "Avg3DPlotData.bytes",
    "AvgContentData.bytes",
    "AvgData.bytes",
    "AvgPlotData.bytes",
    "ChapterData.bytes",
    "CharacterAvgData.bytes",
    "GunData.bytes",
    "AmoActivityMainclass3dData.bytes",
    "LobbyGunStoryData.bytes",
    "LobbyActionListData.bytes",
    "LobbyAsmrGunData.bytes",
    "LobbyDialogueData.bytes",
    "LobbyDurabilityNodeData.bytes",
    "LobbyEventData.bytes",
    "LobbyFestivalData.bytes",
    "LobbyPlantGunAvgData.bytes",
    "LobbyPlantingConfigData.bytes",
    "LobbyWeddingData.bytes",
    "LoveAvgData.bytes",
    "StoryData.bytes",
}


@dataclass
class Plot:
    code: str
    candidates: list[str]
    plot_id: int
    generation: str
    plot_type: int
    gun_id: int = 0
    short_name: str = ""
    full_name: str = ""
    chapter_title: str = ""
    category: str = ""


@dataclass(frozen=True)
class FeatureMetadata:
    short_name: str = ""
    full_name: str = ""
    category: str = ""
    gun_id: int = 0


@dataclass
class BuildResult:
    stc_version: str
    asset_version: str
    resources_in_tables: int
    resources_found: int
    legacy_resources_found: int
    csv_written: int
    manifest_entries: int
    missing_resources: list[str] = field(default_factory=list)
    unparsed_resources: list[str] = field(default_factory=list)


def run(config: Config, *, force_extract: bool = False) -> BuildResult:
    _validate_paths(config)
    zone = fetch_json(config.cdn.zone_api)["data"]
    stc_version = str(zone["StcVersion"])
    asset_version = str(zone["ResVersion"]).split(".")[-1]
    resource_cdn = str(zone["ResUrlCdn"]).rstrip("/")
    data_root = resource_cdn + "/data"
    run_dir = config.paths.cache_root / f"{stc_version}-{asset_version}"
    tables_dir = run_dir / "tables"
    run_dir.mkdir(parents=True, exist_ok=True)

    print(f"Versions: tables={stc_version}, assets={asset_version}")
    _download_tables(data_root, stc_version, run_dir, tables_dir)
    translation = _download_translation(config.cdn.translation_url, config.paths.cache_root)

    locale = _load_locale(translation)
    plots = _load_plots(tables_dir, locale)
    selected, missing = _select_assets(config.paths.asset_map, plots)
    legacy_selected: dict[str, tuple[Plot, LegacyBook]] = {}
    if missing:
        catalog_path = _download_catalog(
            config,
            resource_cdn,
            asset_version,
            run_dir,
        )
        print("Loading current Addressables catalog for legacy Books...")
        catalog = Catalog(catalog_path)
        legacy_dump_root = ensure_legacy_dump_cache(
            config.paths.assetstudio_cli,
            config.paths.dummy_dlls,
            config.paths.bundle_store,
            config.paths.cache_root,
        )
        mapping_dump = find_path_mapping_dump(
            legacy_dump_root,
            catalog,
        )
        path_mapping = parse_path_mapping_dump(mapping_dump)
        legacy_selected, missing = _select_legacy_assets(
            plots,
            missing,
            path_mapping,
            catalog,
            legacy_dump_root,
        )
    else:
        legacy_dump_root = run_dir / "legacy-extracted"
    resources_found = len(selected) + len(legacy_selected)
    print(
        f"Book resources: {len(plots)} in tables, {resources_found} resolved "
        f"({len(selected)} TextAssets, {len(legacy_selected)} legacy MonoBehaviours), "
        f"{len(missing)} unavailable"
    )

    extracted_dir = run_dir / "extracted"
    state_path = run_dir / "extract-state.json"
    fingerprint = _selection_fingerprint(config.paths.asset_map, selected)
    can_reuse = (
        not force_extract
        and extracted_dir.is_dir()
        and state_path.is_file()
        and json.loads(state_path.read_text(encoding="utf-8")).get("fingerprint")
        == fingerprint
    )
    if can_reuse:
        print(f"Reusing extracted TextAssets: {extracted_dir}")
    else:
        _extract_assets(config, selected, run_dir, extracted_dir)
        state_path.write_text(
            json.dumps(
                {"fingerprint": fingerprint, "resources": len(selected)},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    parsed_dir = config.paths.output_root / "Parsed"
    parsed_dir.mkdir(parents=True, exist_ok=True)
    _seed_baseline(config.paths.baseline_parsed_dir, parsed_dir)
    avg2d = _load_content(tables_dir / "AvgContentData.bytes", locale)
    avg3d = _load_content(tables_dir / "Avg3dContentData.bytes", locale)
    written, unparsed = _parse_selected_books(
        extracted_dir,
        selected,
        parsed_dir,
        avg2d,
        avg3d,
        run_dir,
    )
    written += _parse_selected_legacy_books(
        legacy_dump_root,
        legacy_selected,
        parsed_dir,
        avg2d,
    )

    manifest = _build_manifest(
        parsed_dir,
        plots,
        config.paths.manifest_overrides,
    )
    manifest_path = config.paths.output_root / "parsed_books.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    report = {
        "stc_version": stc_version,
        "asset_version": asset_version,
        "resources_in_tables": len(plots),
        "resources_found": resources_found,
        "legacy_resources_found": len(legacy_selected),
        "csv_written": written,
        "manifest_entries": len(manifest),
        "missing_resources": missing,
        "unparsed_resources": unparsed,
    }
    (run_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {written} CSV files and {len(manifest)} manifest entries")
    print(f"Story viewer data: {config.paths.output_root}")
    return BuildResult(**report)


def _validate_paths(config: Config) -> None:
    for path, description in (
        (config.paths.bundle_store, "VFS bundle store"),
        (config.paths.asset_map, "asset map"),
        (config.paths.assetstudio_cli, "AssetStudio CLI"),
        (config.paths.catalog_dumper, "Addressables catalog dumper"),
        (config.paths.dummy_dlls, "decoded game assemblies"),
    ):
        if not path.exists():
            raise FileNotFoundError(f"{description} does not exist: {path}")


def _download_catalog(
    config: Config,
    resource_cdn: str,
    asset_version: str,
    run_dir: Path,
) -> Path:
    if (config.paths.bundle_store / virtual.INDEX).is_file():
        base = config.paths.bundle_store.parent
        if json.loads((base / "current.json").read_bytes())["version"] != asset_version:
            raise RuntimeError("Refresh the bundle snapshot with sync-map before extracting Books")
        return base / f"catalog_main_{asset_version}.bin.dumped.json"
    catalog_dir = run_dir / "catalog"
    catalog_dir.mkdir(parents=True, exist_ok=True)
    name = f"catalog_main_{asset_version}.bin"
    binary = catalog_dir / name
    dumped = binary.with_name(binary.name + ".dumped.json")
    if dumped.is_file():
        return dumped

    prefix = f"{resource_cdn}/{config.cdn.platform_folder}"
    version_text = fetch_bytes(f"{prefix}/{asset_version}/Version.txt").decode(
        "utf-8-sig"
    )
    versions = parse_version_text(version_text)
    item = versions.get(name)
    if item is None:
        choices = [value for key, value in versions.items() if Path(key).name == name]
        item = choices[0] if choices else None
    if item is None:
        raise FileNotFoundError(f"{name} is absent from CDN Version.txt")
    if not binary.is_file() or binary.stat().st_size != item.size:
        print(f"Downloading Addressables catalog ({item.size / 1024 / 1024:.1f} MiB)")
        download_file(
            f"{prefix}/{item.version}/{item.name}",
            binary,
            item.size,
            retries=8,
        )
    return dump_catalog(config.paths.catalog_dumper, binary)


def _download_tables(
    data_root: str,
    version: str,
    run_dir: Path,
    tables_dir: Path,
) -> None:
    size = int(fetch_json(f"{data_root}/{version}/bk_stc_pb_size.json")["size"])
    archive = run_dir / "bk_stc_pb.zip"
    if not archive.exists() or archive.stat().st_size != size:
        print(f"Downloading table archive ({size / 1024 / 1024:.1f} MiB)")
        download_file(
            f"{data_root}/{version}/bk_stc_pb.zip",
            archive,
            size,
            retries=8,
        )
    tables_dir.mkdir(parents=True, exist_ok=True)
    missing = {name for name in REQUIRED_TABLES if not (tables_dir / name).is_file()}
    if not missing:
        return
    with ZipFile(archive) as source:
        members = {Path(name).name: name for name in source.namelist()}
        unavailable = missing - members.keys()
        if unavailable:
            raise FileNotFoundError(
                "required tables are absent from bk_stc_pb.zip: "
                + ", ".join(sorted(unavailable))
            )
        for name in sorted(missing):
            destination = tables_dir / name
            with source.open(members[name]) as input_stream, destination.open("wb") as output:
                shutil.copyfileobj(input_stream, output)


def _download_translation(url: str, cache_root: Path) -> Path:
    destination = cache_root / "translation" / "LangPackageTableCnData.bytes"
    metadata_path = destination.with_suffix(".metadata.json")
    destination.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(
        url,
        method="HEAD",
        headers={"User-Agent": "gfl2-books-pipeline/0.1"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        size = int(response.headers["Content-Length"])
        etag = response.headers.get("ETag", "")
    old_metadata = {}
    if metadata_path.is_file():
        old_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if (
        not destination.is_file()
        or destination.stat().st_size != size
        or old_metadata.get("etag") != etag
    ):
        print(f"Downloading Korean language table ({size / 1024 / 1024:.1f} MiB)")
        download_file(url, destination, size, retries=8)
        metadata_path.write_text(
            json.dumps({"url": url, "size": size, "etag": etag}, indent=2) + "\n",
            encoding="utf-8",
        )
    return destination


def _localized(record: Fields, field_number: int, locale: dict[int, str]) -> str:
    return locale.get(language_id(record, field_number), "")


def _load_content(path: Path, locale: dict[int, str]) -> dict[int, tuple[str, str]]:
    result: dict[int, tuple[str, str]] = {}
    for record in parse_table(path):
        identifier = first_int(record, 1)
        if identifier:
            result[identifier] = (
                _localized(record, 2, locale),
                _localized(record, 3, locale),
            )
    return result


def _split_resources(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _normal_code(value: str) -> str:
    return value.removeprefix("CN_")


def _resource_pairs(cn_value: str, default_value: str) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for value in (*_split_resources(cn_value), *_split_resources(default_value)):
        code = _normal_code(value)
        candidates = result.setdefault(code, [])
        if value not in candidates:
            candidates.append(value)
    return result


def _load_plots(tables: Path, locale: dict[int, str]) -> dict[str, Plot]:
    guns = {
        first_int(row, 1): _localized(row, 2, locale)
        for row in parse_table(tables / "GunData.bytes")
    }
    chapter_rows = parse_table(tables / "ChapterData.bytes")
    chapters = {
        first_int(row, 1): _localized(row, 3, locale)
        for row in chapter_rows
    }
    numbered_main_chapters: dict[int, str] = {}
    for row in chapter_rows:
        match = re.fullmatch(r"(\d+)\.0", first_text(row, 2))
        title = _localized(row, 3, locale)
        if match and title:
            numbered_main_chapters.setdefault(int(match.group(1)), title)
    stories = parse_table(tables / "StoryData.bytes")
    story_by_id = {first_int(row, 1): row for row in stories}
    avg_metadata: dict[int, tuple[int, str, int]] = {}
    for row in parse_table(tables / "AvgData.bytes"):
        name = _localized(row, 5, locale)
        avg_metadata[first_int(row, 1)] = (
            first_int(row, 2),
            name,
            first_int(row, 7),
        )
    character_metadata = {
        first_int(row, 1): (first_int(row, 3), _localized(row, 4, locale))
        for row in parse_table(tables / "CharacterAvgData.bytes")
    }
    love_metadata = {
        first_int(row, 1): (first_int(row, 3), _localized(row, 5, locale))
        for row in parse_table(tables / "LoveAvgData.bytes")
    }
    lobby_metadata: dict[int, tuple[int, str]] = {}
    for row in parse_table(tables / "LobbyGunStoryData.bytes"):
        value = (first_int(row, 3), _localized(row, 4, locale))
        lobby_metadata[first_int(row, 1)] = value
        terminal_plot = first_int(row, 2)
        if terminal_plot:
            lobby_metadata[terminal_plot] = value

    # Some current 3D Books use an M-prefixed resource name even though they
    # are ambient lounge events/dialogue, not main-story chapters. Follow the
    # actual lobby-table references so these do not depend on filename guesses.
    feature_metadata: dict[int, FeatureMetadata] = {}
    propagated_feature_ids: set[int] = set()
    lobby_event_families: set[int] = set()

    lobby_plot_titles: dict[int, str] = {}
    for row in parse_table(tables / "LobbyEventData.bytes"):
        if identifier := first_int(row, 11):
            title = _localized(row, 2, locale)
            lobby_plot_titles[identifier] = title
            lobby_event_families.add(identifier // 100)
            feature_metadata[identifier] = FeatureMetadata(
                short_name=title,
                full_name=title,
                category="라운지 스토리",
            )
    for row in parse_table(tables / "LobbyDialogueData.bytes"):
        if identifier := first_int(row, 9):
            title = _localized(row, 6, locale)
            lobby_plot_titles[identifier] = title
            feature_metadata[identifier] = FeatureMetadata(
                short_name=title,
                full_name=title,
                category="라운지 스토리",
            )
    lobby_plot_ids = set(lobby_plot_titles)
    lobby_plot_ids.update(
        identifier
        for row in parse_table(tables / "LobbyActionListData.bytes")
        if (identifier := first_int(row, 13))
    )

    # Dorm ASMR Books are ranges owned by one character. Their A-prefixed
    # filenames overlap the legacy event naming convention.
    for row in parse_table(tables / "LobbyAsmrGunData.bytes"):
        start = first_int(row, 3)
        end = first_int(row, 5)
        gun_id = first_int(row, 1)
        if start and end and start <= end:
            for identifier in range(start, end + 1):
                feature_metadata[identifier] = FeatureMetadata(
                    full_name="ASMR",
                    category="ASMR",
                    gun_id=gun_id,
                )

    # Commander birthday/festival scenes do not carry a localized title, but
    # the stable feature key contains the year (for example birthday2026).
    for row in parse_table(tables / "LobbyFestivalData.bytes"):
        identifier = first_int(row, 7)
        key = first_text(row, 6)
        if not identifier:
            continue
        birthday = re.fullmatch(r"birthday(\d{4})", key, re.IGNORECASE)
        title = f"{birthday.group(1)} 생일" if birthday else (key or "기념일")
        feature_metadata[identifier] = FeatureMetadata(
            short_name=title,
            full_name=title,
            category="기념일",
        )

    # Cleaning/durability stories expose their real story title on each node.
    for row in parse_table(tables / "LobbyDurabilityNodeData.bytes"):
        if identifier := first_int(row, 7):
            feature_metadata[identifier] = FeatureMetadata(
                full_name=_localized(row, 4, locale),
                category="라운지 스토리",
            )

    # Activity and wedding tables reference the first Book of a group; their
    # metadata is propagated to the remaining Books after grouping.
    for row in parse_table(tables / "AmoActivityMainclass3dData.bytes"):
        if identifier := first_int(row, 7):
            title = _localized(row, 5, locale)
            feature_metadata[identifier] = FeatureMetadata(
                short_name=title,
                full_name=title,
                category="이벤트",
            )
            propagated_feature_ids.add(identifier)
    for row in parse_table(tables / "LobbyWeddingData.bytes"):
        if identifier := first_int(row, 4):
            feature_metadata[identifier] = FeatureMetadata(
                full_name=_localized(row, 2, locale),
                category="서약",
            )
            propagated_feature_ids.add(identifier)

    # Identify planting groups from the feature tables, including both the
    # general planting flow and per-character planting dialogue.
    planting_plot_ids: set[int] = set()
    planting_character_ids: set[int] = set()
    for row in parse_table(tables / "LobbyPlantingConfigData.bytes"):
        if identifier := first_int(row, 5):
            planting_plot_ids.add(identifier)
        for value in row.get(15, []):
            if isinstance(value, bytes):
                identifier = nested_int({15: [value]}, 15, 2)
                if identifier:
                    planting_plot_ids.add(identifier)
    for row in parse_table(tables / "LobbyPlantGunAvgData.bytes"):
        gun_id = first_int(row, 2)
        for value in row.get(4, []):
            if isinstance(value, bytes):
                identifier = nested_int({4: [value]}, 4, 2)
                if identifier:
                    planting_plot_ids.add(identifier)
                    planting_character_ids.add(identifier)
                    feature_metadata[identifier] = FeatureMetadata(
                        full_name="식물 재배",
                        category="라운지 스토리",
                        gun_id=gun_id,
                    )

    result: dict[str, Plot] = {}

    def add_plot(
        record: Fields,
        generation: str,
        default_field: int,
        cn_field: int,
        type_field: int,
    ) -> None:
        plot_id = first_int(record, 1)
        pairs = _resource_pairs(
            first_text(record, cn_field),
            first_text(record, default_field),
        )
        plot_type = first_int(record, type_field)
        embedded_gun = nested_int(record, 5)
        for code, candidates in pairs.items():
            plot = Plot(
                code=code,
                candidates=candidates,
                plot_id=plot_id,
                generation=generation,
                plot_type=plot_type,
                gun_id=embedded_gun,
            )
            if plot_id in avg_metadata:
                metadata_type, stage_title, story_id = avg_metadata[plot_id]
                plot.plot_type = metadata_type or plot.plot_type
                story = story_by_id.get(story_id)
                chapter_title = (
                    chapters.get(first_int(story, 2), "") if story else ""
                )
                main_story = re.match(r"^M(\d{2})\d{3}$", code)
                if generation == "2d" and main_story:
                    chapter_title = (
                        numbered_main_chapters.get(int(main_story.group(1)), "")
                        or chapter_title
                    )
                    plot.short_name = f"제 {int(main_story.group(1))}장"
                plot.chapter_title = chapter_title
                plot.full_name = chapter_title or stage_title
            if plot_id in character_metadata:
                plot.gun_id, _ = character_metadata[plot_id]
                plot.full_name = "엘모 서버룸"
            if plot_id in love_metadata:
                plot.gun_id, _ = love_metadata[plot_id]
                plot.full_name = "호감도 스토리"
            if plot_id in lobby_metadata:
                plot.gun_id, _ = lobby_metadata[plot_id]
                plot.full_name = "라운지 스토리"
            if generation == "3d" and not plot.gun_id:
                character_code = re.match(r"^(?:P|PD|G|K|C|F)(\d{3})", code)
                if character_code:
                    inferred_gun = 1000 + int(character_code.group(1))
                    if inferred_gun in guns:
                        plot.gun_id = inferred_gun
            if generation == "3d" and code.startswith(("P", "PD")) and not plot.full_name:
                plot.full_name = "엘모 서버룸"
            if plot.gun_id:
                plot.short_name = guns.get(plot.gun_id, "")
            if plot.plot_id in lobby_plot_ids or (
                generation == "3d" and plot.plot_id // 100 in lobby_event_families
            ):
                plot.category = "라운지 스토리"
            if metadata := feature_metadata.get(plot.plot_id):
                if metadata.gun_id:
                    plot.gun_id = metadata.gun_id
                    plot.short_name = guns.get(metadata.gun_id, plot.short_name)
                if metadata.short_name:
                    plot.short_name = metadata.short_name
                if metadata.full_name:
                    plot.full_name = metadata.full_name
                if metadata.category:
                    plot.category = metadata.category
            # Tea-time and cooking use their own stable resource prefixes.
            # Keep them separate from the broader lounge-story tables that
            # may also reference the same plots.
            if generation == "3d" and re.match(r"^C\d", code):
                plot.category = "티타임"
            elif generation == "3d" and re.match(r"^K\d", code):
                plot.category = "요리"
            # Avg3DPlotData is the current format and intentionally replaces an
            # older AvgPlotData entry when both generations reuse the same code.
            if generation == "3d" or code.casefold() not in result:
                result[code.casefold()] = plot

    for row in parse_table(tables / "AvgPlotData.bytes"):
        add_plot(row, "2d", 2, 3, 5)
    for row in parse_table(tables / "Avg3DPlotData.bytes"):
        add_plot(row, "3d", 3, 8, 7)

    planting_groups = {
        grouping[0]
        for plot in result.values()
        if plot.plot_id in planting_plot_ids
        if (grouping := _group_for_plot(plot)) is not None
    }
    for plot in result.values():
        grouping = _group_for_plot(plot)
        if grouping is not None and grouping[0] in planting_groups:
            if plot.plot_id not in planting_character_ids:
                plot.short_name = "식물 재배"
            plot.full_name = "식물 재배"
            plot.category = "라운지 스토리"

    propagated_groups: dict[str, FeatureMetadata] = {}
    for plot in result.values():
        if plot.plot_id not in propagated_feature_ids:
            continue
        grouping = _group_for_plot(plot)
        metadata = feature_metadata.get(plot.plot_id)
        if grouping is not None and metadata is not None:
            propagated_groups[grouping[0]] = FeatureMetadata(
                short_name=metadata.short_name or plot.short_name,
                full_name=metadata.full_name,
                category=metadata.category,
                gun_id=metadata.gun_id,
            )
    for plot in result.values():
        grouping = _group_for_plot(plot)
        if grouping is None or grouping[0] not in propagated_groups:
            continue
        metadata = propagated_groups[grouping[0]]
        if metadata.short_name:
            plot.short_name = metadata.short_name
        if metadata.full_name:
            plot.full_name = metadata.full_name
        if metadata.category:
            plot.category = metadata.category
    return result


def _select_assets(
    asset_map_path: Path,
    plots: dict[str, Plot],
) -> tuple[dict[str, tuple[Plot, dict]], list[str]]:
    data = json.loads(asset_map_path.read_text(encoding="utf-8-sig"))
    by_name: dict[str, list[dict]] = defaultdict(list)
    for asset in data:
        if asset.get("Type") == "TextAsset":
            by_name[str(asset.get("Name", "")).casefold()].append(asset)
    selected: dict[str, tuple[Plot, dict]] = {}
    missing: list[str] = []
    for plot in plots.values():
        choice = None
        for candidate in plot.candidates:
            choices = by_name.get(candidate.casefold(), [])
            # Duplicate names occur when a legacy BinaryFormatter TextAsset and
            # its current JSON Book coexist. The current VFS/map order places
            # the replacement last.
            choice = next(
                (
                    item
                    for item in reversed(choices)
                    if virtual.exists(Path(item.get("Source", "")))
                ),
                None,
            )
            if choice:
                break
        if choice:
            selected[plot.code.casefold()] = (plot, choice)
        else:
            missing.append(plot.code)
    return selected, sorted(missing, key=str.casefold)


def _select_legacy_assets(
    plots: dict[str, Plot],
    missing: list[str],
    path_mapping: dict[str, str],
    catalog: Catalog,
    dump_root: Path,
) -> tuple[dict[str, tuple[Plot, LegacyBook]], list[str]]:
    selected: dict[str, tuple[Plot, LegacyBook]] = {}
    unavailable: list[str] = []
    for code in missing:
        plot = plots.get(code.casefold())
        if plot is None:
            unavailable.append(code)
            continue
        asset = resolve_legacy_book(
            plot.candidates,
            path_mapping,
            catalog,
            dump_root,
        )
        if asset is None:
            unavailable.append(code)
        else:
            selected[plot.code.casefold()] = (plot, asset)
    return selected, sorted(unavailable, key=str.casefold)


def _selection_fingerprint(
    asset_map: Path,
    selected: dict[str, tuple[Plot, dict]],
) -> str:
    digest = hashlib.sha256()
    stat = asset_map.stat()
    digest.update(f"{stat.st_size}:{stat.st_mtime_ns}".encode())
    for code, (_, asset) in sorted(selected.items()):
        source = Path(asset["Source"])
        digest.update(
            f"{code}:{asset['Name']}:{source}:{virtual.size(source)}".encode("utf-8")
        )
    return digest.hexdigest()


def _extract_assets(
    config: Config,
    selected: dict[str, tuple[Plot, dict]],
    run_dir: Path,
    extracted_dir: Path,
) -> None:
    stage = run_dir / "bundle-stage"
    if stage.exists():
        shutil.rmtree(stage)
    if extracted_dir.exists():
        shutil.rmtree(extracted_dir)
    stage.mkdir(parents=True)
    extracted_dir.mkdir(parents=True)
    sources = sorted(
        {Path(asset["Source"]) for _, asset in selected.values()},
        key=lambda item: item.name.casefold(),
    )
    env = os.environ.copy()
    mounted = (config.paths.bundle_store / virtual.INDEX).is_file()
    if mounted:
        selection = stage / "bundles.txt"
        selection.write_text("\n".join(x.name for x in sources), encoding="ascii")
        env["GFL2_BUNDLE_LIST"] = str(selection)
    for source in ([] if mounted else sources):
        destination = stage / source.name
        try:
            os.link(source, destination)
        except OSError:
            shutil.copy2(source, destination)
    print(
        f"Extracting {len(selected)} Book TextAssets from {len(sources)} bundles "
        f"({sum(virtual.size(path) for path in sources) / 1024 / 1024:.1f} MiB)"
    )
    log_path = run_dir / "assetstudio-books.log"
    command = [
        str(config.paths.assetstudio_cli),
        str(config.paths.bundle_store if mounted else stage),
        str(extracted_dir),
        "--game",
        "GirlsFrontline",
        "--types",
        "TextAsset",
        "--group_assets",
        "None",
        "--export_type",
        "Convert",
        "--silent",
    ]
    with log_path.open("w", encoding="utf-8", errors="replace") as log:
        completed = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, env=env)
    if completed.returncode:
        raise RuntimeError(f"AssetStudio failed; see {log_path}")


def _seed_baseline(source: Path | None, destination: Path) -> None:
    if source is None or not source.is_dir():
        return
    copied = 0
    for path in source.glob("*.book.csv"):
        target = destination / path.name
        if not target.exists():
            shutil.copy2(path, target)
            copied += 1
    if copied:
        print(f"Seeded {copied} historical CSV files")


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _read_nrbf_book(path: Path, run_dir: Path) -> dict | None:
    try:
        header = path.read_bytes()[:17]
    except OSError:
        return None
    # BinaryFormatter SerializedStreamHeader: record type 0, root id 1,
    # header id -1, major version 1, minor version 0.
    if header != b"\x00\x01\x00\x00\x00\xff\xff\xff\xff\x01\x00\x00\x00\x00\x00\x00\x00":
        return None

    project = Path(__file__).parents[1] / "nrbf_book_converter" / "nrbf_book_converter.csproj"
    executable = (
        project.parent
        / "bin"
        / "Release"
        / "net9.0-windows"
        / "nrbf_book_converter.exe"
    )
    sources = [project, project.parent / "Program.cs"]
    needs_build = not executable.is_file() or any(
        source.stat().st_mtime_ns > executable.stat().st_mtime_ns for source in sources
    )
    if needs_build:
        print("Building the safe NRBF Book converter...")
        log_path = run_dir / "nrbf-converter-build.log"
        with log_path.open("w", encoding="utf-8", errors="replace") as log:
            completed = subprocess.run(
                ["dotnet", "build", str(project), "-c", "Release", "--nologo"],
                cwd=project.parent,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        if completed.returncode or not executable.is_file():
            print(f"Warning: NRBF converter build failed; see {log_path}")
            return None

    converted_dir = run_dir / "nrbf-json"
    converted_dir.mkdir(parents=True, exist_ok=True)
    destination = converted_dir / f"{path.name}.json"
    if not destination.is_file() or destination.stat().st_mtime_ns < path.stat().st_mtime_ns:
        completed = subprocess.run(
            [str(executable), str(path), str(destination)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if completed.returncode:
            print(
                f"Warning: NRBF conversion failed for {path.name}: "
                f"{completed.stderr.strip()}"
            )
            return None
    return _read_json(destination)


def _parse_selected_books(
    extracted_dir: Path,
    selected: dict[str, tuple[Plot, dict]],
    output_dir: Path,
    avg2d: dict[int, tuple[str, str]],
    avg3d: dict[int, tuple[str, str]],
    run_dir: Path,
) -> tuple[int, list[str]]:
    extracted = {
        path.name.casefold(): path
        for path in extracted_dir.rglob("*")
        if path.is_file()
    }
    written = 0
    unavailable: list[str] = []
    unparsed: list[str] = []
    for plot, asset in selected.values():
        path = extracted.get(str(asset["Name"]).casefold())
        if path is None:
            unavailable.append(str(asset["Name"]))
            continue
        book = _read_json(path)
        if book is None:
            book = _read_nrbf_book(path, run_dir)
        if book is None:
            unparsed.append(plot.code)
            continue
        if isinstance(book.get("pages"), list):
            rows = _parse_3d_book(book, avg3d)
        elif isinstance(book.get("importGridList"), list):
            rows = _parse_2d_book(book, avg2d)
        else:
            unparsed.append(plot.code)
            continue
        destination = output_dir / f"{plot.code}.book.csv"
        with destination.open("w", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream).writerows(rows)
        written += 1
    if unavailable:
        print(
            f"Warning: AssetStudio did not export {len(unavailable)} selected assets; "
            f"first: {', '.join(unavailable[:5])}"
        )
    unparsed.extend(
        plot.code
        for plot, asset in selected.values()
        if str(asset["Name"]) in unavailable
    )
    return written, sorted(set(unparsed), key=str.casefold)


def _parse_selected_legacy_books(
    extracted_dir: Path,
    selected: dict[str, tuple[Plot, LegacyBook]],
    output_dir: Path,
    avg2d: dict[int, tuple[str, str]],
) -> int:
    written = 0
    unavailable: list[str] = []
    for plot, asset in selected.values():
        path = find_exported_dump(extracted_dir, asset)
        if path is None:
            unavailable.append(asset.asset_name)
            continue
        rows = _parse_2d_book(parse_book_dump(path), avg2d)
        destination = output_dir / f"{plot.code}.book.csv"
        with destination.open("w", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream).writerows(rows)
        written += 1
    if unavailable:
        print(
            f"Warning: AssetStudio did not export {len(unavailable)} legacy Books; "
            f"first: {', '.join(unavailable[:5])}"
        )
    return written


def _translation(
    content: dict[int, tuple[str, str]],
    identifier: object,
    fallback: object,
) -> str:
    try:
        value = content.get(int(identifier), ("", ""))[0]
    except (TypeError, ValueError):
        value = ""
    if not value and isinstance(fallback, str):
        value = fallback
    return value.replace("{}", "지휘관") if value else ""


def _parse_3d_book(
    book: dict,
    content: dict[int, tuple[str, str]],
) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for page in book.get("pages", []):
        if not isinstance(page, dict):
            continue
        for command in page.get("commands") or []:
            if not isinstance(command, dict):
                continue
            if "AVG3DCommand_Text" not in str(command.get("$type", "")):
                continue
            text = _translation(content, command.get("avgContentId"), command.get("text"))
            if not text:
                continue
            speaker = _translation(
                content,
                command.get("speakerNameId"),
                command.get("speakerName"),
            )
            result.append((speaker or "나레이션", text))
    return result


def _parse_2d_book(
    book: dict,
    content: dict[int, tuple[str, str]],
) -> list[tuple[str, str]]:
    grids = book.get("importGridList") or []
    if not grids or not isinstance(grids[0], dict):
        return []
    result: list[tuple[str, str]] = []
    current_speaker = ""
    for row in grids[0].get("rows") or []:
        strings = row.get("strings") if isinstance(row, dict) else None
        if not strings or row.get("rowIndex", 0) <= 0:
            continue
        command = strings[0]
        if command == "ChangeMessageWindow" and len(strings) > 1:
            if strings[1] in {"AVGNarrator", "AVGCg"}:
                current_speaker = "나레이션"
        elif command == "Text" and len(strings) > 10:
            if len(strings) > 1 and strings[1]:
                current_speaker = _translation(content, strings[1], strings[1])
            text = _translation(content, strings[10], strings[10])
            if text:
                result.append((current_speaker or "나레이션", text))
    return result


def _expand_manifest_entry(entry: dict) -> set[str]:
    try:
        return {
            str(entry["file"]) + str(index).zfill(int(entry["numDigits"]))
            for index in range(int(entry["numMin"]), int(entry["numMax"]) + 1)
        }
    except (KeyError, TypeError, ValueError):
        return set()


def _group_for_plot(plot: Plot) -> tuple[str, int, int] | None:
    match = re.match(r"^(.+?)(\d+)$", plot.code)
    if not match:
        return None
    prefix, digits = match.groups()
    count = 2 if plot.generation == "3d" or plot.plot_type in {97, 98, 99} else 3
    if len(digits) <= count:
        return None
    return prefix + digits[:-count], int(digits[-count:]), count


def _heuristic_group(code: str) -> tuple[str, int, int] | None:
    match = re.match(r"^(.+?)(\d+)$", code)
    if not match:
        return None
    prefix, digits = match.groups()
    count = 2 if prefix in {"F", "P", "T", "G", "K", "C"} else 3
    if len(digits) <= count:
        return None
    return prefix + digits[:-count], int(digits[-count:]), count


_EVENT_PREFIXES = ("WE", "PL", "CL", "FE", "A", "W")


def _is_event_manifest_entry(group: str, category: str) -> bool:
    if category:
        return category == "이벤트"
    return any(
        group.startswith(prefix)
        and len(group) > len(prefix)
        and group[len(prefix)].isdigit()
        for prefix in _EVENT_PREFIXES
    )


def _use_event_title_as_list_name(entry: dict) -> dict:
    group = str(entry.get("file", ""))
    category = str(entry.get("category", ""))
    full_name = str(entry.get("fullName", ""))
    if full_name and _is_event_manifest_entry(group, category):
        entry["shortName"] = full_name
    return entry


def _build_manifest(
    parsed_dir: Path,
    plots: dict[str, Plot],
    overrides_path: Path | None,
) -> list[dict]:
    codes = {
        path.name[: -len(".book.csv")]
        for path in parsed_dir.glob("*.book.csv")
    }
    overrides: list[dict] = []
    if overrides_path and overrides_path.is_file():
        value = json.loads(overrides_path.read_text(encoding="utf-8-sig"))
        if isinstance(value, list):
            overrides = [item for item in value if isinstance(item, dict)]

    # Legacy main-story filenames encode one chapter as M##. Sunborn sometimes
    # leaves a later Book in that group linked to an older ChapterData row
    # (M24017/M24018 are one example). Use the first Book's real ChapterData
    # title for the whole filename group instead of a stage-name fallback or a
    # stale later table reference.
    main_story_titles: dict[tuple[str, int], tuple[int, str]] = {}
    for code in codes:
        plot = plots.get(code.casefold())
        grouping = _group_for_plot(plot) if plot else None
        if grouping is None:
            continue
        group, sequence, digits = grouping
        if not re.fullmatch(r"M\d{2}", group) or not plot.chapter_title:
            continue
        key = (group, digits)
        current = main_story_titles.get(key)
        if current is None or sequence < current[0]:
            main_story_titles[key] = (sequence, plot.chapter_title)

    result: list[dict] = []
    covered: set[str] = set()
    override_by_group: dict[tuple[str, int], dict] = {}
    for entry in overrides:
        entry_file = str(entry.get("file", ""))
        entry_digits = int(entry.get("numDigits", 0))
        key = (entry_file, entry_digits)
        override_by_group.setdefault(key, entry)
        try:
            numbers = []
            for index in range(int(entry["numMin"]), int(entry["numMax"]) + 1):
                code = entry_file + str(index).zfill(entry_digits)
                if code not in codes:
                    continue
                plot = plots.get(code.casefold())
                grouping = _group_for_plot(plot) if plot else None
                # Current 3D resources can reuse an old 2D filename. Do not let
                # a historical three-digit chapter range claim a current
                # two-digit story group merely because the full code collides.
                if grouping is not None and (
                    grouping[0] != entry_file or grouping[2] != entry_digits
                ):
                    continue
                numbers.append(index)
        except (KeyError, TypeError, ValueError):
            numbers = []
        if not numbers:
            continue
        start = previous = numbers[0]
        for value in numbers[1:] + [None]:
            if value is not None and value == previous + 1:
                previous = value
                continue
            compact = dict(entry)
            compact["numMin"] = start
            compact["numMax"] = previous
            if main_story := main_story_titles.get((entry_file, entry_digits)):
                compact["fullName"] = main_story[1]
            result.append(_use_event_title_as_list_name(compact))
            for index in range(start, previous + 1):
                covered.add(str(entry["file"]) + str(index).zfill(int(entry["numDigits"])))
            if value is not None:
                start = previous = value

    grouped: dict[tuple[str, int], list[tuple[int, Plot | None]]] = defaultdict(list)
    for code in sorted(codes - covered, key=str.casefold):
        plot = plots.get(code.casefold())
        grouping = _group_for_plot(plot) if plot else _heuristic_group(code)
        if grouping is None:
            continue
        group, sequence, digits = grouping
        grouped[(group, digits)].append((sequence, plot))

    for (group, digits), values in grouped.items():
        override = override_by_group.get((group, digits), {})
        by_sequence = {sequence: plot for sequence, plot in values}

        def signature(plot: Plot | None) -> tuple[str, str, str]:
            return (
                str(override.get("shortName") or (plot.short_name if plot else "") or group),
                str(
                    (main_story_titles.get((group, digits)) or (None, ""))[1]
                    or override.get("fullName")
                    or (plot.full_name if plot else "")
                    or group
                ),
                str(override.get("category") or (plot.category if plot else "")),
            )

        items = sorted(by_sequence.items())
        start = previous = items[0][0]
        current_signature = signature(items[0][1])
        for item in items[1:] + [(None, None)]:
            value, plot = item
            next_signature = signature(plot) if value is not None else None
            if (
                value is not None
                and value == previous + 1
                and next_signature == current_signature
            ):
                previous = value
                continue
            short_name, full_name, category = current_signature
            entry = {
                "shortName": short_name,
                "fullName": full_name,
                "file": group,
                "numMin": start,
                "numMax": previous,
                "numDigits": digits,
            }
            if category:
                entry["category"] = category
            result.append(_use_event_title_as_list_name(entry))
            if value is not None:
                start = previous = value
                current_signature = next_signature

    category_order = {"M": 0, "A": 1, "F": 2, "P": 3, "T": 4}
    result.sort(
        key=lambda item: (
            category_order.get(str(item["file"])[:1], 9),
            str(item["file"]).casefold(),
            int(item["numMin"]),
        )
    )
    return result
