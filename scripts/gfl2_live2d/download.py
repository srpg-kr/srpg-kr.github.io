from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
import http.client
import json
from pathlib import Path
import socket
import time
import urllib.error
import urllib.request

from .config import CDN


@dataclass(frozen=True)
class VersionFile:
    name: str
    digest: str
    size: int
    version: str


@dataclass(frozen=True)
class DownloadResult:
    cdn_url: str
    latest_version: str
    files: tuple[VersionFile, ...]


def fetch_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "gfl2-live2d-pipeline/0.1"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def fetch_bytes(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "gfl2-live2d-pipeline/0.1"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


class IncompleteDownloadError(RuntimeError):
    pass


def download_file(
    url: str,
    destination: Path,
    expected_size: int,
    *,
    retries: int = 8,
) -> None:
    if expected_size == 0:
        destination.write_bytes(b"")
        return
    temporary = destination.with_name(destination.name + ".part")
    for attempt in range(retries + 1):
        try:
            _download_attempt(url, temporary, expected_size)
            temporary.replace(destination)
            return
        except Exception as error:
            if attempt >= retries or not _retryable(error):
                raise
            delay = min(2**attempt, 30)
            partial = temporary.stat().st_size if temporary.exists() else 0
            print(
                f"  retry {attempt + 1}/{retries} for {destination.name} "
                f"from {partial}/{expected_size} bytes in {delay}s: "
                f"{type(error).__name__}: {error}"
            )
            time.sleep(delay)
    raise AssertionError("unreachable")


def _download_attempt(url: str, temporary: Path, expected_size: int) -> None:
    offset = temporary.stat().st_size if temporary.exists() else 0
    if offset == expected_size:
        return
    if offset > expected_size:
        offset = 0

    headers = {"User-Agent": "gfl2-live2d-pipeline/0.1"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=120) as response:
        resumed = offset > 0 and getattr(response, "status", None) == 206
        written = offset if resumed else 0
        mode = "ab" if resumed else "wb"
        with temporary.open(mode) as stream:
            while chunk := response.read(1024 * 1024):
                stream.write(chunk)
                written += len(chunk)
    if written != expected_size:
        raise IncompleteDownloadError(
            f"size mismatch: expected {expected_size}, downloaded {written}"
        )


def _retryable(error: Exception) -> bool:
    if isinstance(error, urllib.error.HTTPError):
        return error.code in {408, 425, 429, 500, 502, 503, 504}
    return isinstance(
        error,
        (
            IncompleteDownloadError,
            urllib.error.URLError,
            http.client.HTTPException,
            socket.timeout,
            TimeoutError,
            ConnectionError,
        ),
    )


def parse_version_text(text: str) -> dict[str, VersionFile]:
    result: dict[str, VersionFile] = {}
    for line in text.splitlines():
        parts = line.split("#")
        if len(parts) < 4:
            continue
        name = parts[0].strip().removeprefix("{0}/")
        try:
            size = int(parts[2].strip())
        except ValueError:
            continue
        result[name] = VersionFile(
            name=name,
            digest=parts[1].strip(),
            size=size,
            version=parts[3].strip(),
        )
    return result


def download_diff(cdn: CDN, from_version: str, run_dir: Path) -> DownloadResult:
    zone = fetch_json(cdn.zone_api)["data"]
    cdn_url = zone["ResUrlCdn"].rstrip("/") + "/"
    latest = str(zone["ResVersion"]).split(".")[-1]
    prefix = f"{cdn_url}{cdn.platform_folder}"
    old_text = fetch_bytes(f"{prefix}/{from_version}/Version.txt").decode("utf-8-sig")
    new_text = fetch_bytes(f"{prefix}/{latest}/Version.txt").decode("utf-8-sig")
    old = parse_version_text(old_text)
    new = parse_version_text(new_text)
    changed = tuple(
        item
        for name, item in new.items()
        if name not in old
        or old[name].size != item.size
        or (
            latest != str(from_version)
            and Path(name).stem.casefold() == cdn.vfs_name.casefold()
        )
        or (
            cdn.compare_digest
            and old[name].digest
            and item.digest
            and old[name].digest != item.digest
        )
    )
    download_dir = run_dir / "downloaded"
    download_dir.mkdir(parents=True, exist_ok=True)
    total_bytes = sum(item.size for item in changed)
    print(f"CDN diff: {len(changed)} files ({total_bytes / (1024 ** 3):.2f} GiB)")

    (run_dir / "Version.old.txt").write_text(old_text, encoding="utf-8")
    (run_dir / "Version.txt").write_text(new_text, encoding="utf-8")
    manifest = {
        "from_version": from_version,
        "latest_version": latest,
        "cdn_url": cdn_url,
        "changed": [asdict(item) for item in changed],
    }
    (run_dir / "diff.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    def get(item: VersionFile) -> None:
        destination = download_dir / item.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists() and destination.stat().st_size == item.size:
            return
        url = f"{prefix}/{item.version}/{item.name}"
        download_file(url, destination, item.size, retries=cdn.retries)

    with ThreadPoolExecutor(max_workers=cdn.concurrency) as executor:
        futures = {executor.submit(get, item): item for item in changed}
        for index, future in enumerate(as_completed(futures), start=1):
            future.result()
            print(f"  [{index}/{len(changed)}] {futures[future].name}")

    return DownloadResult(cdn_url=cdn_url, latest_version=latest, files=changed)
