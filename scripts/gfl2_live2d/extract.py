from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
import json
import os
from . import virtual
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
from typing import Any, Iterable

from .asset_map import Asset, AssetMap
from .catalog import Catalog
from .custom import PrefabIndex, recover_parameters
from .paths import AssetPathIndex
from .references import UnityReferenceResolver
from .unity import UnityReader


@dataclass
class ModelResult:
    model: str
    output: str | None = None
    renderer: str = "cubism"
    model_root: str | None = None
    expressions: int = 0
    motions: int = 0
    textures: int = 0
    reused_files: int = 0
    checked_references: int = 0
    invalid_references: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.errors


@dataclass
class ExtractionReport:
    models: list[ModelResult] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return all(model.complete for model in self.models)

    def to_dict(self) -> dict[str, Any]:
        return {
            "complete": self.complete,
            "summary": {
                "models": len(self.models),
                "complete": sum(model.complete for model in self.models),
                "incomplete": sum(not model.complete for model in self.models),
                "invalid_references": sum(len(model.invalid_references) for model in self.models),
            },
            "models": [asdict(model) | {"complete": model.complete} for model in self.models],
        }


class Extractor:
    def __init__(
        self,
        asset_map: AssetMap,
        catalog: Catalog,
        unity: UnityReader,
        model_roots: dict[str, str] | None = None,
    ):
        self.asset_map = asset_map
        self.catalog = catalog
        self.unity = unity
        self.prefabs = None
        self.path_index = AssetPathIndex(asset_map, catalog, unity, overrides=model_roots)
        self.reference_resolver = UnityReferenceResolver(asset_map, catalog, unity)
        self.animator_folder_aliases: dict[str, set[str]] = {}
        for asset in asset_map.assets:
            if asset.type != "Animator" or not asset.name:
                continue
            key = self._folder_alias_key(asset.name)
            self.animator_folder_aliases.setdefault(key, set()).add(asset.name)

    def select_models(
        self,
        resources: Path,
        requested: Iterable[str] | None = None,
        include_existing: bool = False,
    ) -> list[Asset]:
        requested_keys = {value.casefold() for value in requested or []}
        existing = {
            child.name.casefold()
            for child in resources.iterdir()
            if resources.exists() and child.is_dir()
        } if resources.exists() else set()
        selected: dict[str, Asset] = {}
        for asset in self.asset_map.models():
            base = asset.name[: -len(".model3")]
            if not base.casefold().startswith("cha_"):
                continue
            if self.catalog.key_for_container(asset.container) is None:
                # The bundle store can contain historical versions. Only the
                # container present in the current catalog is authoritative.
                continue
            if requested_keys and not ({base.casefold(), asset.name.casefold()} & requested_keys):
                continue
            canonical = self.canonical_name(asset)
            if not include_existing and canonical.casefold() in existing:
                continue
            current = selected.get(canonical.casefold())
            if current is None or self._source_mtime(asset) > self._source_mtime(current):
                selected[canonical.casefold()] = asset
        return sorted(selected.values(), key=lambda asset: asset.name.casefold())

    def affected_models(self, changed_sources: Iterable[Path]) -> list[Asset]:
        changed = {source.resolve() for source in changed_sources}
        affected: dict[str, Asset] = {}
        for model in self.select_models(Path("__nonexistent__"), include_existing=True):
            canonical = self.canonical_name(model)
            if model.source.resolve() in changed or any(
                item.source.resolve() in changed
                for item in self.asset_map.named(canonical + ".moc3", "MonoBehaviour")
            ):
                affected[canonical.casefold()] = model
                continue
            root = self.model_root(model)
            if root is None:
                try:
                    refs = self.unity.text_json(model.source, model.path_id).get(
                        "FileReferences", {}
                    )
                    linked = [
                        self.reference_resolver.expression_asset(
                            model, canonical, str(item.get("File") or item.get("Name") or "")
                        )
                        for item in refs.get("Expressions", [])
                    ]
                    linked.extend(
                        self.reference_resolver.texture_asset(model, canonical, str(relative))
                        for relative in refs.get("Textures", [])
                    )
                    if any(asset is not None and asset.source.resolve() in changed
                           for asset in linked):
                        affected[canonical.casefold()] = model
                except Exception:
                    # The model bundle itself is already checked above. A
                    # broken external link is reported by extraction.
                    pass
                continue
            if any(bundle.source.resolve() in changed for bundle in self.path_index.motion_bundles(root)):
                affected[canonical.casefold()] = model
                continue
            try:
                refs = self.unity.text_json(model.source, model.path_id).get("FileReferences", {})
            except Exception:
                continue
            paths = [item.get("File") for item in refs.get("Expressions", [])]
            paths.extend(refs.get("Textures", []))
            paths.extend(
                item.get("File")
                for items in refs.get("Motions", {}).values()
                for item in items
            )
            for relative in (value for value in paths if value):
                container = self.catalog.container_for_path(
                    f"{root}/{str(relative).replace(chr(92), '/')}"
                )
                if container and any(
                    asset.source.resolve() in changed
                    for asset in self.asset_map.contained(container)
                ):
                    affected[canonical.casefold()] = model
                    break
        return sorted(affected.values(), key=lambda asset: asset.name.casefold())

    def extract(
        self,
        resources: Path,
        models: Iterable[Asset],
        allow_incomplete: bool = False,
        replace_existing: bool = False,
    ) -> ExtractionReport:
        resources.mkdir(parents=True, exist_ok=True)
        report = ExtractionReport()
        for asset in models:
            result = self._extract_one(
                resources, asset, allow_incomplete, replace_existing=replace_existing
            )
            report.models.append(result)
        return report

    def _extract_one(
        self,
        resources: Path,
        model_asset: Asset,
        allow_incomplete: bool,
        replace_existing: bool,
    ) -> ModelResult:
        canonical = self.canonical_name(model_asset)
        result = ModelResult(model=canonical)
        final = resources / canonical
        if final.exists() and not replace_existing:
            result.errors.append(f"output already exists: {final}")
            return result
        temp_parent = Path(tempfile.mkdtemp(prefix=".gfl2-live2d-", dir=resources))
        stage = temp_parent / canonical
        stage.mkdir()
        try:
            if replace_existing and final.is_dir():
                shutil.copytree(final, stage, dirs_exist_ok=True)
            model_bytes = self.unity.text_bytes(model_asset.source, model_asset.path_id)
            model_data = json.loads(model_bytes.decode("utf-8-sig"))
            refs = model_data.get("FileReferences", {})
            source_refs = copy.deepcopy(refs)
            references_changed = self._normalize_output_references(refs)
            model_filename = f"{canonical}.model3.json"

            root = self.model_root(model_asset)
            result.model_root = root
            cdi_ref = source_refs.get("DisplayInfo") or f"{canonical}.cdi3.json"
            self._extract_cdi(
                model_asset,
                root,
                str(cdi_ref),
                stage / PurePosixPath(str(cdi_ref).replace("\\", "/")).name,
                result,
            )
            self._extract_moc(model_asset, canonical, stage, source_refs, result)

            if root is None:
                self._extract_by_references(model_asset, canonical, refs, stage, result)
            else:
                references_changed |= self._extract_expressions(
                    model_asset, root, source_refs, refs, stage, result
                )
                self._extract_textures(root, source_refs, stage, result)
                self._extract_motions(root, stage, result)

            references_changed |= self._extract_referenced_motions(
                model_asset, root, source_refs, refs, stage, result
            )
            self._validate_references(stage, refs, result)

            output_model_bytes = (
                (json.dumps(model_data, ensure_ascii=False, indent="\t") + "\n").encode("utf-8")
                if references_changed
                else model_bytes
            )
            (stage / model_filename).write_bytes(output_model_bytes)
            if (root and virtual.is_virtual(model_asset.source) and not result.reused_files
                    and len(result.invalid_references) == 1
                    and result.invalid_references[0].startswith("Moc:")
                    and all("moc" in message.casefold() for message in result.errors)
                    and not (final / model_filename).exists()):
                custom = self._custom_model(model_asset, result, source_refs, temp_parent)
                if custom:
                    stage, result = custom
            elif result.complete and (stage / (canonical + ".custom.json")).exists():
                (stage / (canonical + ".custom.json")).unlink()
                if "texture.png" not in refs.get("Textures", []):
                    (stage / "texture.png").unlink(missing_ok=True)

            if result.complete or allow_incomplete:
                if final.exists():
                    previous = temp_parent / ".previous"
                    os.replace(final, previous)
                    try:
                        os.replace(stage, final)
                    except Exception:
                        os.replace(previous, final)
                        raise
                else:
                    os.replace(stage, final)
                result.output = str(final)
        except Exception as error:
            result.errors.append(f"{type(error).__name__}: {error}")
        finally:
            shutil.rmtree(temp_parent, ignore_errors=True)
        return result

    def _custom_model(self, asset, result, refs, temp_parent):
        textures = refs.get("Textures", [])
        if len(textures) != 1:
            return None
        relative = textures[0].replace(chr(92), "/")
        key = self.catalog.container_for_path(f"{result.model_root}/{relative}")
        candidates = self.asset_map.contained(key, "Texture2D") if key else []
        if len(candidates) != 1:
            return None
        texture = candidates[0]
        if self.prefabs is None:
            self.prefabs = PrefabIndex(asset.source.parent.parent)
        match = self.prefabs.find(result.model, texture, self.unity)
        if not match:
            return None
        bundle, data = match
        knobs = recover_parameters(data, temp_parent / result.model)
        if knobs:
            data = dict(data, parameters=knobs)
        stage = temp_parent / "prefab"
        stage.mkdir()
        model = stage / (result.model + ".custom.json")
        model.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                         encoding="utf8")
        self.unity.object(texture.source, texture.path_id).read().image.save(stage / "texture.png")
        return stage, ModelResult(
            model=result.model, renderer="custom", model_root=result.model_root,
            textures=1, expressions=len(data["expressions"]), motions=len(data["motions"]),
            checked_references=1, warnings=[f"CustomLive2d prefab {bundle} (no Cubism Moc)"],
        )

    def canonical_name(self, model_asset: Asset) -> str:
        try:
            refs = self.unity.text_json(model_asset.source, model_asset.path_id)["FileReferences"]
            moc_name = PurePosixPath(refs["Moc"]).name
            if moc_name.casefold().endswith(".moc3"):
                return moc_name[:-5]
        except Exception:
            pass
        return model_asset.name[: -len(".model3")]

    def model_root(self, model_asset: Asset) -> str | None:
        canonical = self.canonical_name(model_asset)
        alias_key = self._folder_alias_key(canonical)
        folder_names = {canonical, *self.animator_folder_aliases.get(alias_key, set())}
        return self.path_index.resolve_model_root(
            model_asset.name,
            model_asset.container,
            folder_names=folder_names,
        )

    def _extract_cdi(
        self,
        model_asset: Asset,
        root: str | None,
        relative: str,
        destination: Path,
        result: ModelResult,
    ) -> None:
        relative = relative.replace("\\", "/")
        asset_name = PurePosixPath(relative).name
        if asset_name.casefold().endswith(".json"):
            asset_name = asset_name[:-5]
        candidate = None
        if root is not None:
            container = self.catalog.container_for_path(f"{root}/{relative}")
            if container is not None:
                candidate = self._prefer(self.asset_map.contained(container, "TextAsset"))
        if candidate is None:
            candidates = self.asset_map.named(asset_name, "TextAsset")
            same_source = [value for value in candidates if value.source == model_asset.source]
            candidate = self._prefer(same_source)
        if candidate is None:
            # Some shipped model3 files contain a stale DisplayInfo filename.
            # A single co-located CDI is unambiguous and is preferable to a
            # same-named CDI from another character variant.
            same_source_cdis = [
                value
                for value in self.asset_map.by_source.get(model_asset.source, [])
                if value.type == "TextAsset" and value.name.casefold().endswith(".cdi3")
            ]
            if len(same_source_cdis) == 1:
                candidate = same_source_cdis[0]
                if candidate.name.casefold() != asset_name.casefold():
                    result.warnings.append(
                        f"DisplayInfo {asset_name} was absent; used co-located {candidate.name}"
                    )
        if candidate is None:
            candidate = self._prefer(self.asset_map.named(asset_name, "TextAsset"))
        if candidate is None:
            self._reuse_or_error(destination, f"missing TextAsset {asset_name}", result)
            return
        destination.write_bytes(self.unity.text_bytes(candidate.source, candidate.path_id))

    def _extract_moc(
        self,
        model_asset: Asset,
        canonical: str,
        stage: Path,
        refs: dict[str, Any],
        result: ModelResult,
    ) -> None:
        moc_ref = PurePosixPath(refs.get("Moc", f"{canonical}.moc3")).name
        try:
            (stage / moc_ref).write_bytes(self.unity.moc_bytes(model_asset.source, canonical))
        except Exception as error:
            # VFS maps also index CubismMoc payloads in separate bundles.
            matches = self.asset_map.named(moc_ref, "MonoBehaviour")
            if len(matches) == 1 and matches[0].source != model_asset.source:
                candidate = matches[0]
                data = self.unity.indexed_moc(candidate.source, candidate.path_id, canonical)
                (stage / moc_ref).write_bytes(data)
                result.warnings.append(f"Resolved separate Moc bundle: {candidate.source.name}")
                return
            fallback = self._moc_from_matching_cdi(model_asset)
            if fallback is not None:
                data, sibling = fallback
                (stage / moc_ref).write_bytes(data)
                result.warnings.append(
                    f"Moc was absent from the model bundle; reused {sibling}'s Moc "
                    "because its CDI metadata and texture alpha layout match"
                )
            else:
                self._reuse_or_error(stage / moc_ref, str(error), result)

    def _extract_expressions(
        self,
        model_asset: Asset,
        root: str,
        source_refs: dict[str, Any],
        output_refs: dict[str, Any],
        stage: Path,
        result: ModelResult,
    ) -> bool:
        changed = False
        output_expressions = output_refs.get("Expressions", [])
        kept_output: list[dict[str, Any]] = []
        for index, expression in enumerate(source_refs.get("Expressions", [])):
            output_expression = (
                output_expressions[index] if index < len(output_expressions) else expression
            )
            relative = expression.get("File") or expression.get("Name")
            if not relative:
                result.errors.append("model3 expression has no File or Name")
                kept_output.append(output_expression)
                continue
            relative = relative.replace("\\", "/")
            output_relative = self._expression_output_path(relative)
            destination = stage.joinpath(*PurePosixPath(output_relative).parts)
            paths = [f"{root}/{relative}"]
            if "/" not in relative:
                paths.append(f"{root}/expressions/{relative}")
            original_path = paths[0]
            container = None
            for candidate_path in paths:
                container = self.catalog.container_for_path(candidate_path)
                if container is not None:
                    original_path = candidate_path
                    break
            if container is None:
                if destination.is_file():
                    result.reused_files += 1
                    kept_output.append(output_expression)
                    continue
                same_source = self._same_source_text_asset(model_asset, relative)
                if same_source is not None:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(
                        self.unity.text_bytes(same_source.source, same_source.path_id)
                    )
                    result.expressions += 1
                    kept_output.append(output_expression)
                    continue
                # The current catalog is authoritative. Keeping an expression
                # reference that has no catalog key makes the viewer request a
                # file that the game itself cannot address.
                result.warnings.append(
                    f"removed non-addressable expression reference: {original_path}"
                )
                changed = True
                continue
            candidates = self.asset_map.contained(container, "TextAsset")
            candidate = self._prefer(candidates)
            if candidate is None:
                self._reuse_or_error(
                    destination,
                    f"asset map has no TextAsset for expression container {container}: {relative}",
                    result,
                )
                kept_output.append(output_expression)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(self.unity.text_bytes(candidate.source, candidate.path_id))
            result.expressions += 1
            kept_output.append(output_expression)
        if changed:
            output_refs["Expressions"] = kept_output
        return changed

    def _extract_textures(
        self,
        root: str,
        refs: dict[str, Any],
        stage: Path,
        result: ModelResult,
    ) -> None:
        for relative in refs.get("Textures", []):
            relative = relative.replace("\\", "/")
            destination = stage.joinpath(*PurePosixPath(relative).parts)
            original_path = f"{root}/{relative}"
            container = self.catalog.container_for_path(original_path)
            if container is None:
                self._reuse_or_error(
                    destination,
                    f"catalog has no key for texture: {original_path}",
                    result,
                )
                continue
            candidates = self.asset_map.contained(container, "Texture2D")
            candidate = self._prefer(candidates)
            if candidate is None:
                self._reuse_or_error(
                    destination,
                    f"asset map has no Texture2D for texture container {container}: {relative}",
                    result,
                )
                continue
            self.unity.save_texture(
                candidate.source,
                candidate.path_id,
                destination,
                name=candidate.name,
                container=candidate.container,
            )
            result.textures += 1

    def _extract_motions(self, root: str, stage: Path, result: ModelResult) -> None:
        written: set[str] = set()
        for bundle in self.path_index.motion_bundles(root):
            for motion_path in sorted(bundle.motion_paths, key=str.casefold):
                destination_name = PurePosixPath(motion_path).name
                key = destination_name.casefold()
                if key in written:
                    continue
                container = self.catalog.container_for_path(motion_path)
                destination = stage / "motions" / destination_name
                if container is None:
                    # A small number of non-addressable NPC motions have no
                    # catalog entry. Their .fade MotionName and TextAsset are
                    # shipped together, so an exact same-bundle match remains
                    # deterministic without doing a global filename search.
                    candidates = [
                        asset
                        for asset in self.asset_map.by_source.get(bundle.source, [])
                        if asset.type == "TextAsset"
                        and f"{asset.name}.json".casefold() == key
                    ]
                    asset = candidates[0] if len(candidates) == 1 else None
                    if asset is None:
                        if self._reuse_or_error(
                            destination,
                            f"catalog has no key for motion: {motion_path}",
                            result,
                        ):
                            written.add(key)
                        continue
                else:
                    candidates = self.asset_map.contained(container, "TextAsset")
                    asset = self._prefer(candidates)
                    if asset is None:
                        if self._reuse_or_error(
                            destination,
                            f"asset map has no TextAsset for motion container {container}: "
                            f"{destination_name}",
                            result,
                        ):
                            written.add(key)
                        continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(self.unity.text_bytes(asset.source, asset.path_id))
                written.add(key)
                result.motions += 1

    def _extract_referenced_motions(
        self,
        model_asset: Asset,
        root: str | None,
        source_refs: dict[str, Any],
        output_refs: dict[str, Any],
        stage: Path,
        result: ModelResult,
    ) -> bool:
        """Model3 paths remain authoritative when .fade paths retain an old root."""
        changed = False
        bundles = list(self.path_index.motion_bundles(root)) if root else []
        for group, motions in source_refs.get("Motions", {}).items():
            kept = []
            for index, motion in enumerate(motions):
                output = output_refs["Motions"][group][index]
                relative = str(motion.get("File") or "").replace("\\", "/")
                if not relative:
                    result.errors.append(f"model3 motion in group {group!r} has no File")
                    kept.append(output)
                    continue
                normalized = relative
                while "motions/motions/" in normalized:
                    normalized = normalized.replace("motions/motions/", "motions/")
                paths = [f"{root}/{relative}"] if root else []
                if root and normalized != relative:
                    paths.append(f"{root}/{normalized}")
                container = next(
                    (value for path in paths
                     if (value := self.catalog.container_for_path(path)) is not None),
                    None,
                )
                candidate = (
                    self._prefer(self.asset_map.contained(container, "TextAsset"))
                    if container else self._same_source_text_asset(model_asset, relative)
                )
                metadata_link = False
                if candidate is None and container is None:
                    matches = []
                    for bundle in bundles:
                        if not set(paths).intersection(bundle.motion_paths):
                            continue
                        metadata_link = True
                        matches.extend(
                            asset for asset in self.asset_map.by_source.get(bundle.source, [])
                            if asset.type == "TextAsset"
                            and f"{asset.name}.json".casefold()
                            == PurePosixPath(relative).name.casefold()
                        )
                    if len(matches) == 1:
                        candidate = matches[0]
                destination = stage.joinpath(*PurePosixPath(normalized).parts)
                if candidate is not None:
                    existed = destination.is_file()
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(self.unity.text_bytes(candidate.source, candidate.path_id))
                    if not existed:
                        result.motions += 1
                elif destination.is_file():
                    result.reused_files += 1
                elif root and container is None and not metadata_link:
                    result.warnings.append(
                        f"removed non-addressable motion reference: {root}/{relative}"
                    )
                    changed = True
                    continue
                else:
                    result.errors.append(f"could not resolve referenced motion: {relative}")
                if normalized != motion.get("File"):
                    output["File"] = normalized
                    changed = True
                    result.warnings.append(f"normalized motion path: {relative} -> {normalized}")
                kept.append(output)
            output_refs["Motions"][group] = kept
        return changed

    @staticmethod
    def _validate_references(stage: Path, refs: dict[str, Any], result: ModelResult) -> None:
        """Validate the files actually requested by the viewer before installing."""
        references: list[tuple[str, Any]] = []
        if not refs.get("Moc"):
            result.errors.append("model3 FileReferences has no Moc")
        for kind in ("Moc", "DisplayInfo", "Physics", "Pose", "UserData"):
            if refs.get(kind):
                references.append((kind, refs[kind]))
        references.extend(("Texture", relative) for relative in refs.get("Textures", []))
        references.extend(
            ("Expression", expression.get("File") or expression.get("Name"))
            for expression in refs.get("Expressions", [])
        )
        for motions in refs.get("Motions", {}).values():
            for motion in motions:
                references.append(("Motion", motion.get("File")))
                if motion.get("Sound"):
                    references.append(("Sound", motion["Sound"]))
        directory_entries: dict[Path, set[str]] = {}
        for kind, relative in references:
            result.checked_references += 1
            path = PurePosixPath(str(relative or "").replace("\\", "/"))
            error = None
            if not relative or path.is_absolute() or ".." in path.parts or ":" in str(path):
                error = "invalid relative path"
            else:
                candidate = stage
                for part in path.parts:
                    if candidate not in directory_entries:
                        directory_entries[candidate] = (
                            {entry.name for entry in candidate.iterdir()}
                            if candidate.is_dir() else set()
                        )
                    names = directory_entries[candidate]
                    if part not in names:
                        error = (
                            "path case mismatch"
                            if any(name.casefold() == part.casefold() for name in names)
                            else "missing file"
                        )
                        break
                    candidate = candidate / part
                if error is None and (not candidate.is_file() or candidate.stat().st_size == 0):
                    error = "empty or non-file reference"
            if error:
                result.invalid_references.append(f"{kind}: {relative}")
                result.errors.append(f"{error} for model3 {kind} reference: {relative}")

    def _extract_by_references(
        self,
        model_asset: Asset,
        canonical: str,
        refs: dict[str, Any],
        stage: Path,
        result: ModelResult,
    ) -> None:
        for expression in refs.get("Expressions", []):
            relative = expression.get("File") or expression.get("Name")
            if not relative:
                result.errors.append("model3 expression has no File or Name")
                continue
            relative = self._expression_output_path(str(relative))
            destination = stage.joinpath(*PurePosixPath(relative).parts)
            candidate = self.reference_resolver.expression_asset(
                model_asset, canonical, relative
            )
            if candidate is None:
                self._reuse_or_error(
                    destination, f"could not resolve expression object reference: {relative}", result
                )
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(self.unity.text_bytes(candidate.source, candidate.path_id))
            result.expressions += 1

        for relative in refs.get("Textures", []):
            relative = str(relative).replace("\\", "/")
            destination = stage.joinpath(*PurePosixPath(relative).parts)
            candidate = self.reference_resolver.texture_asset(
                model_asset, canonical, relative
            )
            if candidate is None:
                self._reuse_or_error(
                    destination, f"could not resolve prefab texture reference: {relative}",
                    result,
                )
                continue
            self.unity.save_texture(
                candidate.source, candidate.path_id, destination,
                name=candidate.name, container=candidate.container,
            )
            result.textures += 1

    @staticmethod
    def _reuse_or_error(destination: Path, error: str, result: ModelResult) -> bool:
        if destination.is_file():
            result.reused_files += 1
            return True
        result.errors.append(error)
        return False

    def _reuse_unresolved_references(
        self,
        stage: Path,
        refs: dict[str, Any],
        result: ModelResult,
    ) -> bool:
        references: list[str] = []
        for expression in refs.get("Expressions", []):
            relative = expression.get("File") or expression.get("Name")
            if relative:
                references.append(str(relative))
        references.extend(str(relative) for relative in refs.get("Textures", []))
        if not references:
            return False
        missing = False
        for relative in references:
            destination = stage.joinpath(
                *PurePosixPath(relative.replace("\\", "/")).parts
            )
            if destination.is_file():
                result.reused_files += 1
            else:
                missing = True
        return not missing

    def _same_source_text_asset(
        self, model_asset: Asset, relative: str
    ) -> Asset | None:
        filename = PurePosixPath(relative.replace("\\", "/")).name.casefold()
        candidates = [
            asset
            for asset in self.asset_map.by_source.get(model_asset.source, [])
            if asset.type == "TextAsset"
            and (
                asset.name.casefold() == filename
                or f"{asset.name}.json".casefold() == filename
            )
        ]
        return candidates[0] if len(candidates) == 1 else None

    def _moc_from_matching_cdi(self, model_asset: Asset) -> tuple[bytes, str] | None:
        source_cdis = [
            asset
            for asset in self.asset_map.by_source.get(model_asset.source, [])
            if asset.type == "TextAsset" and asset.name.casefold().endswith(".cdi3")
        ]
        if len(source_cdis) != 1:
            return None
        try:
            target = self.unity.text_bytes(source_cdis[0].source, source_cdis[0].path_id)
        except Exception:
            return None

        matches: dict[bytes, str] = {}
        for cdi in self.asset_map.assets:
            if (
                cdi.source == model_asset.source
                or cdi.type != "TextAsset"
                or not cdi.name.casefold().endswith(".cdi3")
            ):
                continue
            try:
                if self.unity.text_bytes(cdi.source, cdi.path_id) != target:
                    continue
            except Exception:
                continue
            sibling_models = [
                asset
                for asset in self.asset_map.by_source.get(cdi.source, [])
                if asset.type == "TextAsset" and asset.name.casefold().endswith(".model3")
            ]
            for sibling_model in sibling_models:
                if not self._alpha_layout_matches(model_asset, sibling_model):
                    continue
                sibling = self.canonical_name(sibling_model)
                try:
                    data = self.unity.moc_bytes(sibling_model.source, sibling)
                except Exception:
                    continue
                matches.setdefault(data, sibling)
        if len(matches) != 1:
            return None
        data, sibling = next(iter(matches.items()))
        return data, sibling

    def _alpha_layout_matches(self, left_model: Asset, right_model: Asset) -> bool:
        left = self._first_texture_asset(left_model)
        right = self._first_texture_asset(right_model)
        if left is None or right is None:
            return False
        try:
            from PIL import Image, ImageChops

            with tempfile.TemporaryDirectory(prefix="gfl2-alpha-match-") as directory:
                root = Path(directory)
                paths = [root / "left.png", root / "right.png"]
                for asset, destination in zip((left, right), paths):
                    self.unity.save_texture(
                        asset.source,
                        asset.path_id,
                        destination,
                        name=asset.name,
                        container=asset.container,
                    )
                with Image.open(paths[0]) as left_image, Image.open(paths[1]) as right_image:
                    if left_image.size != right_image.size:
                        return False
                    left_alpha = left_image.convert("RGBA").getchannel("A").point(
                        lambda value: 255 if value > 8 else 0
                    )
                    right_alpha = right_image.convert("RGBA").getchannel("A").point(
                        lambda value: 255 if value > 8 else 0
                    )
                    intersection = ImageChops.logical_and(
                        left_alpha.convert("1"), right_alpha.convert("1")
                    ).histogram()[255]
                    union = ImageChops.logical_or(
                        left_alpha.convert("1"), right_alpha.convert("1")
                    ).histogram()[255]
                    return union > 0 and intersection / union >= 0.995
        except Exception:
            return False

    def _first_texture_asset(self, model_asset: Asset) -> Asset | None:
        try:
            refs = self.unity.text_json(model_asset.source, model_asset.path_id)[
                "FileReferences"
            ]
            relative = str(refs["Textures"][0]).replace("\\", "/")
            root = self.model_root(model_asset)
            if root is None:
                return None
            container = self.catalog.container_for_path(f"{root}/{relative}")
            if container is None:
                return None
            return self._prefer(self.asset_map.contained(container, "Texture2D"))
        except Exception:
            return None

    @staticmethod
    def _normalize_output_references(refs: dict[str, Any]) -> bool:
        changed = False
        for expression in refs.get("Expressions", []):
            relative = expression.get("File")
            if not relative:
                continue
            normalized = Extractor._expression_output_path(str(relative))
            if normalized != relative:
                expression["File"] = normalized
                changed = True
        return changed

    @staticmethod
    def _expression_output_path(relative: str) -> str:
        normalized = relative.replace("\\", "/")
        if "/" in normalized:
            return normalized
        return f"expressions/{PurePosixPath(normalized).name}"

    @staticmethod
    def _folder_alias_key(value: str) -> str:
        return re.sub(r"_+", "_", value).casefold()

    @staticmethod
    def _prefer(candidates: Iterable[Asset], source: Path | None = None) -> Asset | None:
        values = list(candidates)
        if source is not None:
            same_source = [value for value in values if value.source == source and virtual.exists(value.source)]
            if same_source:
                return same_source[0]
        existing = [value for value in values if virtual.exists(value.source)]
        if not existing:
            return None
        # Repeated historical maps can contain byte-identical assets. Prefer the
        # newest source, but selection remains pinned by the catalog container.
        return max(existing, key=lambda value: virtual.mtime(value.source))

    @staticmethod
    def _source_mtime(asset: Asset) -> int:
        try:
            return virtual.mtime(asset.source)
        except OSError:
            return -1


def write_report(report: ExtractionReport, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
