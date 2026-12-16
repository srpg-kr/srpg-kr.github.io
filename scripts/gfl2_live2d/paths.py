from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from . import virtual
from pathlib import Path, PurePosixPath
from typing import Iterable

from .asset_map import AssetMap
from .catalog import Catalog
from .unity import UnityReader


@dataclass(frozen=True)
class MotionBundle:
    source: Path
    model_root: str
    motion_paths: frozenset[str]


class AssetPathIndex:
    """Recovers original Live2D roots from Cubism .fade MotionName fields."""

    def __init__(
        self,
        asset_map: AssetMap,
        catalog: Catalog,
        unity: UnityReader,
        overrides: dict[str, str] | None = None,
    ):
        self.asset_map = asset_map
        self.catalog = catalog
        self.unity = unity
        self.overrides = overrides or {}
        self.roots_by_model: dict[str, set[str]] = defaultdict(set)
        self.bundles_by_model: dict[str, list[MotionBundle]] = defaultdict(list)
        self.parent_roots: set[str] = set()
        self._scan_motions()

    def _scan_motions(self) -> None:
        sources = {
            asset.source
            for asset in self.asset_map.assets
            if asset.type == "TextAsset" and asset.name.casefold().endswith(".motion3")
        }
        for source in sorted(sources, key=str):
            paths: list[str] = []
            for tree in self.unity.iter_typetrees(source):
                motion_name = tree.get("MotionName")
                if not isinstance(motion_name, str) or "/motions/" not in motion_name.casefold():
                    continue
                paths.append(motion_name.replace("\\", "/"))
            grouped: dict[str, set[str]] = defaultdict(set)
            for path in paths:
                lower = path.casefold()
                # A few shipped MotionName values accidentally contain
                # `motions/motions`; the first segment still identifies the
                # actual model root.
                marker = lower.find("/motions/")
                root = path[:marker]
                grouped[root].add(path)
            for root, motion_paths in grouped.items():
                model = PurePosixPath(root).name
                key = model.casefold()
                self.roots_by_model[key].add(root)
                self.parent_roots.add(str(PurePosixPath(root).parent))
                self.bundles_by_model[key].append(
                    MotionBundle(
                        source=source,
                        model_root=root,
                        motion_paths=frozenset(motion_paths),
                    )
                )

    def resolve_model_root(
        self,
        model_asset_name: str,
        container: str,
        folder_names: Iterable[str] = (),
    ) -> str | None:
        base = model_asset_name[: -len(".model3")]
        for name in (base, *folder_names):
            override = self.overrides.get(name.casefold())
            if override and self.catalog.path_matches_container(
                f"{override}/{model_asset_name}.json", container
            ):
                return override
        direct = self.roots_by_model.get(base.casefold(), set())
        candidates = list(direct)
        if not candidates:
            folders = self._derived_folders({base, *folder_names})
            candidates = [f"{parent}/{folder}" for parent in self.parent_roots for folder in folders]
            candidates.extend(
                f"{parent}/{outer}/{inner}"
                for parent in self.parent_roots
                for outer in folders
                for inner in {base, *folder_names}
            )
            # NPC/special variants are sometimes stored in another variant's
            # model directory. Motion metadata from that sibling still leaks
            # the exact usable root.
            candidates.extend(
                root for roots in self.roots_by_model.values() for root in roots
            )
            candidates.extend(
                f"{root}/{folder}"
                for roots in self.roots_by_model.values()
                for root in roots
                for folder in folders
            )
        for root in candidates:
            path = f"{root}/{model_asset_name}.json"
            if self.catalog.path_matches_container(path, container):
                return root
        # Model folder case and TextAsset filename case are independent.
        for parent in self.parent_roots:
            for folder in self._known_folder_spellings(base) | set(folder_names):
                root = f"{parent}/{folder}"
                path = f"{root}/{model_asset_name}.json"
                if self.catalog.path_matches_container(path, container):
                    return root
        return None

    def motion_bundles(self, model_root: str) -> Iterable[MotionBundle]:
        key = PurePosixPath(model_root).name.casefold()
        bundles = sorted(
            self.bundles_by_model.get(key, []),
            key=lambda bundle: _mtime(bundle.source),
            reverse=True,
        )
        for bundle in bundles:
            if bundle.model_root == model_root:
                yield bundle

    def _known_folder_spellings(self, base: str) -> set[str]:
        spellings = {base}
        for value in self.roots_by_model.values():
            for root in value:
                folder = PurePosixPath(root).name
                if folder.casefold() == base.casefold():
                    spellings.add(folder)
        return spellings

    @staticmethod
    def _derived_folders(names: set[str]) -> set[str]:
        result = set(names)
        for name in names:
            parts = name.split("_")
            for end in range(2, len(parts)):
                result.add("_".join(parts[:end]))
            if name.casefold().startswith("cha_"):
                result.add(name[4:])
        return result


def _mtime(path: Path) -> int:
    try:
        return virtual.mtime(path)
    except OSError:
        return -1
