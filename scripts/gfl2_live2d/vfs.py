from __future__ import annotations

from dataclasses import dataclass
from itertools import cycle
import os
from pathlib import Path
import struct
import zipfile


@dataclass(frozen=True)
class VFSFile:
    name: str
    pool_hash: str
    offset: int
    length: int


class VFSDefinition:
    def __init__(self, path: Path):
        self.path = path
        if _has_zip_header(path):
            with zipfile.ZipFile(path) as archive:
                self.data = archive.read(_single_payload(archive, path))
        else:
            self.data = path.read_bytes()
        magic, _version, key, max_files, max_blocks, block_count = struct.unpack_from(
            "<3sB4sIII", self.data, 0
        )
        if magic != b"GFF":
            raise RuntimeError(f"not a GFL2 VFS definition: {path}")
        block_offset = struct.calcsize("<3sB4sIII")
        string_offset = block_offset + max_blocks * 12
        strings: list[str] = []
        position = string_offset
        for _ in range(max_files):
            length = self.data[position]
            encrypted = self.data[position + 1 : position + 1 + length]
            decrypted = bytes(value ^ key[index % len(key)] for index, value in enumerate(encrypted))
            strings.append(decrypted.decode("utf-8"))
            position += 256
        self.files: list[VFSFile] = []
        for index in range(block_count):
            string_index, cluster_index, _length = struct.unpack_from(
                "<III", self.data, block_offset + index * 12
            )
            entry_offset = cluster_index * 0x1000
            pool, offset, length, _encryption_hash = struct.unpack_from(
                "<16sII16s", self.data, entry_offset
            )
            self.files.append(
                VFSFile(strings[string_index], pool.hex(), offset, length)
            )


def find_and_unpack_definition(download_dir: Path, vfs_name: str, destination: Path) -> Path:
    candidates = [path for path in download_dir.rglob("*") if path.is_file() and path.stem == vfs_name]
    if not candidates:
        raise FileNotFoundError(f"downloaded VFS definition {vfs_name} was not found")
    source = candidates[0]
    destination.mkdir(parents=True, exist_ok=True)
    if _has_zip_header(source):
        with zipfile.ZipFile(source) as archive:
            member = _single_payload(archive, source)
            target = destination / Path(member.filename).name
            _extract_payload(archive, member, target)
            return target
    target = destination / f"{vfs_name}.bundle"
    target.write_bytes(source.read_bytes())
    return target


def extract_changed_bundles(
    definition_path: Path,
    download_dir: Path,
    bundle_store: Path,
    run_dir: Path,
) -> list[Path]:
    definition = VFSDefinition(definition_path)
    bundle_store.mkdir(parents=True, exist_ok=True)
    pool_cache = run_dir / "pools"
    pool_cache.mkdir(parents=True, exist_ok=True)
    sources = _by_stem(download_dir)
    written: list[Path] = []
    for item in definition.files:
        source = sources.get(item.pool_hash)
        if source is None:
            continue
        pool = _materialize(source, pool_cache)
        destination = bundle_store / item.name
        if Path(item.name).stem.casefold() == item.pool_hash.casefold():
            encrypted = pool.read_bytes()
        else:
            with pool.open("rb") as stream:
                stream.seek(item.offset)
                encrypted = stream.read(item.length)
        decrypted = decrypt_unityfs(encrypted)
        temporary = destination.with_name(destination.name + ".part")
        temporary.write_bytes(decrypted)
        os.replace(temporary, destination)
        written.append(destination)
    return written


def decrypt_unityfs(data: bytes) -> bytes:
    expected = b"UnityFS\0"
    if data.startswith(expected):
        return data
    if len(data) < 8:
        raise RuntimeError("asset bundle is too short")
    key = bytearray((left ^ right) for left, right in zip(data[:8], expected))
    key.extend(key)
    key[8] ^= 0x02
    length = min(len(data), 0x8000)
    output = bytes(value ^ mask for value, mask in zip(data[:length], cycle(key))) + data[length:]
    if not output.startswith(expected):
        raise RuntimeError("bundle decryption did not produce a UnityFS header")
    return output


def _by_stem(directory: Path) -> dict[str, Path]:
    return {
        path.stem.casefold(): path
        for path in directory.rglob("*")
        if path.is_file() and path.suffix != ".part"
    }


def _materialize(source: Path, cache: Path) -> Path:
    if not _has_zip_header(source):
        return source
    target = cache / f"{source.stem}.payload"
    with zipfile.ZipFile(source) as archive:
        member = _single_payload(archive, source)
        if target.is_file() and target.stat().st_size == member.file_size:
            return target
        _extract_payload(archive, member, target)
    return target


def _has_zip_header(source: Path) -> bool:
    # is_zipfile() searches the final 64 KiB for an EOCD signature. Compressed
    # UnityFS data can contain that byte sequence by chance (28495 does).
    # CDN ZIPs begin with a local file header; raw/encrypted pools do not.
    with source.open("rb") as stream:
        return stream.read(4) in (b"PK\x03\x04", b"PK\x05\x06")


def _single_payload(archive: zipfile.ZipFile, source: Path) -> zipfile.ZipInfo:
    members = [item for item in archive.infolist() if not item.is_dir()]
    if len(members) != 1:
        raise RuntimeError(f"expected one payload in {source}, found {len(members)}")
    return members[0]


def _extract_payload(
    archive: zipfile.ZipFile, member: zipfile.ZipInfo, target: Path
) -> None:
    temporary = target.with_name(target.name + ".part")
    try:
        with archive.open(member) as src, temporary.open("wb") as dst:
            while chunk := src.read(1024 * 1024):
                dst.write(chunk)
        if temporary.stat().st_size != member.file_size:
            raise RuntimeError(f"incomplete ZIP payload: {member.filename}")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
