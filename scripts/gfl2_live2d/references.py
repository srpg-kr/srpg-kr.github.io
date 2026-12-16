from __future__ import annotations

from . import virtual
from pathlib import Path, PurePosixPath
from typing import Any

from .asset_map import Asset, AssetMap
from .catalog import Catalog
from .unity import UnityReader


def _pointers(value: Any):
    if isinstance(value, dict):
        if "m_FileID" in value and "m_PathID" in value:
            yield int(value["m_FileID"]), int(value["m_PathID"])
        else:
            for child in value.values():
                yield from _pointers(child)
    elif isinstance(value, list):
        for child in value:
            yield from _pointers(child)


class UnityReferenceResolver:
    """Resolve assets when no original path can be recovered from motion metadata."""

    def __init__(self, asset_map: AssetMap, catalog: Catalog, unity: UnityReader):
        self.asset_map = asset_map
        self.catalog = catalog
        self.unity = unity
        self._cab_by_source: dict[Path, str] = {}
        self._texture_assets: dict[str, list[tuple[str, Asset]]] = {}
        self._prefab_pointers: dict[tuple[Path, int], set[tuple[str, int]]] = {}

    def _cab(self, source: Path) -> str:
        if source not in self._cab_by_source:
            self._cab_by_source[source] = self.unity.cab_name(source)
        return self._cab_by_source[source]

    def _current(self, asset: Asset) -> bool:
        return virtual.exists(asset.source) and self.catalog.key_for_container(asset.container) is not None

    def expression_asset(self, model: Asset, canonical: str, relative: str) -> Asset | None:
        filename = PurePosixPath(relative.replace("\\", "/")).name
        asset_name = filename[:-5] if filename.casefold().endswith(".json") else filename
        lists = [
            tree for tree in self.unity.iter_typetrees(model.source)
            if str(tree.get("m_Name", "")).casefold()
            == f"{canonical}.expressionList".casefold()
        ]
        if len(lists) != 1:
            return None
        references = lists[0].get("CubismExpressionObjects", [])
        externals = self.unity.external_cabs(model.source)
        matches: list[Asset] = []
        for candidate in self.asset_map.named(asset_name, "TextAsset"):
            if not self._current(candidate):
                continue
            cab = self._cab(candidate.source)
            for reference in references:
                file_id = int(reference.get("m_FileID", 0))
                if not 1 <= file_id <= len(externals) or externals[file_id - 1] != cab:
                    continue
                try:
                    obj = self.unity.object(candidate.source, int(reference["m_PathID"]))
                    if (obj.type.name == "MonoBehaviour"
                            and str(obj.read_typetree().get("m_Name", "")).casefold()
                            == asset_name.casefold()):
                        matches.append(candidate)
                except (KeyError, ValueError):
                    continue
        return matches[0] if len(matches) == 1 else None

    def texture_asset(self, model: Asset, canonical: str, relative: str) -> Asset | None:
        filename = PurePosixPath(relative.replace("\\", "/")).name
        asset_name = filename[:-4] if filename.casefold().endswith(".png") else filename
        model_cab = self._cab(model.source)
        animators = [
            asset for asset in self.asset_map.named(canonical, "Animator")
            if self._current(asset)
            and model_cab in self.unity.external_cabs(asset.source)
        ]
        if len(animators) != 1:
            return None
        animator = animators[0]
        pointers = self._pointers_under_animator(animator)
        if asset_name.casefold() not in self._texture_assets:
            candidates = []
            for asset in self.asset_map.named(asset_name, "Texture2D"):
                if not self._current(asset):
                    continue
                try:
                    candidates.append((self._cab(asset.source), asset))
                except Exception:
                    continue
            self._texture_assets[asset_name.casefold()] = candidates
        matches = [
            asset for cab, asset in self._texture_assets[asset_name.casefold()]
            if (cab, asset.path_id) in pointers
        ]
        return matches[0] if len(matches) == 1 else None

    def _pointers_under_animator(self, animator: Asset) -> set[tuple[str, int]]:
        cache_key = (animator.source, animator.path_id)
        if cache_key in self._prefab_pointers:
            return self._prefab_pointers[cache_key]
        objects = self.unity.environment(animator.source).objects
        root = int(self.unity.object(animator.source, animator.path_id)
                   .read_typetree()["m_GameObject"]["m_PathID"])
        transform_to_go: dict[int, int] = {}
        transform_parents: dict[int, int] = {}
        for obj in objects:
            if obj.type.name != "Transform":
                continue
            tree = obj.read_typetree()
            transform_to_go[obj.path_id] = int(tree["m_GameObject"]["m_PathID"])
            transform_parents[obj.path_id] = int(tree["m_Father"]["m_PathID"])
        go_parents = {
            go: transform_to_go.get(transform_parents[transform], 0)
            for transform, go in transform_to_go.items()
        }

        def under_root(go: int) -> bool:
            seen = set()
            while go and go not in seen:
                if go == root:
                    return True
                seen.add(go)
                go = go_parents.get(go, 0)
            return False

        externals = self.unity.external_cabs(animator.source)
        found: set[tuple[str, int]] = set()
        for obj in objects:
            if obj.type.name != "MonoBehaviour":
                continue
            try:
                tree = obj.read_typetree()
            except Exception:
                continue
            go = int(tree.get("m_GameObject", {}).get("m_PathID", 0))
            if not under_root(go):
                continue
            for file_id, path_id in _pointers(tree):
                if 1 <= file_id <= len(externals) and path_id:
                    found.add((externals[file_id - 1], path_id))
        self._prefab_pointers[cache_key] = found
        return found
