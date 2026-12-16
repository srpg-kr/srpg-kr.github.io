"""Logical Unity bundles backed by a read-only CDN snapshot, shared with AssetStudio."""
from __future__ import annotations

from functools import lru_cache
import io
import hashlib
from contextlib import ExitStack
from pathlib import Path
import re

INDEX = "gfl2-vfs.tsv"


def build_index(root: Path, definition_name: str) -> Path:
    from .vfs import VFSDefinition
    definition = VFSDefinition(root / (definition_name + ".gf"))
    folder = root / "virtual"
    folder.mkdir(exist_ok=True)
    sizes = {p.name: p.stat().st_size for p in root.glob("*.bundle")}
    seen = set()
    rows = []
    for item in definition.files:
        pool = item.pool_hash + ".bundle"
        if item.name in seen or not re.fullmatch(r"[0-9a-f]{32}\.bundle", item.name):
            raise ValueError(f"Invalid or duplicate logical bundle: {item.name}")
        seen.add(item.name)
        size = sizes[pool]
        offset, length = (0, size) if item.name == pool else (item.offset, item.length)
        if length < 16 or offset + length > size:
            raise ValueError(f"Invalid pool bounds for {item.name}: {offset}+{length}/{size}")
        rows.append(f"{item.name}\t{pool}\t{offset}\t{length}\n")
    tmp = folder / (INDEX + ".tmp")
    tmp.write_text("".join(rows), encoding="ascii")
    tmp.replace(folder / INDEX)
    # Pool repacking changes offsets without necessarily changing the logical payload.
    from .download import parse_version_text
    manifest = parse_version_text((root / "Version.txt").read_text("utf8"))
    entries.cache_clear()
    with ExitStack() as stack, (folder / "hashes.tmp").open("w", encoding="ascii") as out:
        handles = {}
        for name, (pool, offset, length) in entries(folder).items():
            if pool.name == name:
                digest = manifest[name].digest.lower()
            else:
                if pool not in handles:
                    handles[pool] = stack.enter_context(pool.open("rb"))
                stream = handles[pool]
                stream.seek(offset)
                data = stream.read(length)
                if len(data) != length:
                    raise EOFError(pool)
                digest = hashlib.md5(data).hexdigest()
            out.write(f"{name}\t{digest}\n")
    (folder / "hashes.tmp").replace(folder / "hashes.tsv")
    print(f"Mounted {len(rows)} logical bundles from {len(sizes)} CDN files")
    return folder


@lru_cache(maxsize=3)
def entries(folder: Path):
    result = {}
    for row in (folder / INDEX).read_text("ascii").splitlines():
        name, pool, offset, length = row.split("\t")
        if not re.fullmatch(r"[0-9a-f]{32}\.bundle", pool):
            raise ValueError(pool)
        result[name] = (folder.parent / pool, int(offset), int(length))
    return result


def is_virtual(source: Path):
    return source.parent.name == "virtual" and source.suffix == ".bundle"


def exists(source: Path):
    return source.name in entries(source.parent) if is_virtual(source) else source.is_file()


def size(source: Path):
    return entries(source.parent)[source.name][2] if is_virtual(source) else source.stat().st_size


def mtime(source: Path):
    if is_virtual(source):
        source = entries(source.parent)[source.name][0]
    return source.stat().st_mtime_ns


class BundleStream(io.RawIOBase):
    def __init__(self, source: Path):
        pool, self.start, self.length = entries(source.parent)[source.name]
        self.file = pool.open("rb", buffering=0)
        self.pos = 0
        self.file.seek(self.start)
        header = self.file.read(8)
        if len(header) != 8:
            self.close()
            raise EOFError(source)
        key = bytearray(a ^ b for a, b in zip(header, b"UnityFS\0")) * 2
        if any(key):
            key[8] ^= 2
        self.key = bytes(key) * 2048
        self.file.seek(self.start)

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        if whence not in (0, 1, 2):
            raise ValueError(whence)
        pos = (0, self.pos, self.length)[whence] + offset
        if pos < 0:
            raise ValueError(pos)
        self.file.seek(self.start + pos)
        self.pos = pos
        return pos

    def readinto(self, buf):
        if self.pos >= self.length:
            return 0
        view = memoryview(buf)[:self.length - self.pos]
        n = self.file.readinto(view)
        end = min(n, len(self.key) - self.pos)
        if end > 0:
            mask = self.key[self.pos:self.pos + end]
            view[:end] = (int.from_bytes(view[:end], "little") ^ int.from_bytes(mask, "little")).to_bytes(end, "little")
        self.pos += n
        return n

    def close(self):
        if hasattr(self, "file"):
            self.file.close()
        super().close()
