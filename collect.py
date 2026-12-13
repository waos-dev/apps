#!/usr/bin/env python3
"""Collects the latest WaOS 4 package of each entry in catalog.toml into R2 and writes index.json.

For each package, its source's `index.json` (`{"packages": [...]}`) declares its latest version,
metadata, SHA-256 digest, and optional icon. When a version is newer than what the catalog lists
(or its metadata / icon changed), this script downloads the `.wapk`, verifies its SHA-256 and
internal `manifest.toml` (`id`, `version`, and component entries), copies the immutable `.wapk`
and icon into `.well-known/waos/<id>/<version>/`, and writes `.well-known/waos/index.json` last.

    collect.py --check        say whether anything is new (for GitHub Actions), change nothing
    collect.py                collect what is new into Cloudflare R2 (`waos-list`)
    collect.py --out DIR      dry run into a local folder instead of R2

Uses Python 3.11+ standard library only (plus `npx wrangler@4` when writing to R2).
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urljoin, urlparse
from urllib.request import Request, urlopen

BUCKET = "waos-list"
SERVED_AT = "https://list.waos.app/"
SITE_FOLDER = ".well-known/waos/"
INDEX = "index.json"
INDEX_CACHE = "public, max-age=300"
IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

OPTIONAL_STR_FIELDS = ("slug", "description", "homepage", "repository", "license")
HEX_SHA256 = re.compile(r"[0-9a-f]{64}")
SEMVER = re.compile(
    r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?"
)
FILE_NAME = re.compile(r"[0-9A-Za-z_+-][0-9A-Za-z._+-]*")


class Skipped(Exception):
    """A package skipped this run because its source could not be read or does not list it."""


class Refused(Exception):
    """A package that failed SHA-256 or manifest verification and was not collected."""


class LeftOut(Exception):
    """An icon that could not be fetched as a PNG and was omitted from the listing."""


@dataclass(frozen=True)
class CatalogEntry:
    id: str
    source: str


@dataclass(frozen=True)
class Offered:
    id: str
    name: str
    version: str
    presentation: str
    commands: tuple[str, ...]
    dependencies: tuple[str, ...]
    sha256: str
    size: int | None
    url: str
    icon_url: str | None
    metadata: dict[str, str]

    @property
    def file_name(self) -> str:
        return file_name_of(self.url)


def main() -> int:
    args = parse_arguments()
    store = Folder(args.out / SITE_FOLDER) if args.out else R2(BUCKET, SERVED_AT, SITE_FOLDER)
    entries = read_catalog(args.catalog)
    listed = {pkg["id"]: pkg for pkg in read_index(store)}
    source_cache: dict[str, dict | None] = {}

    new = find_new(entries, listed, source_cache)
    kept = [listed[entry.id] for entry in entries if entry.id in listed]
    changed = bool(new) or kept != list(listed.values())
    if args.check:
        tell_the_workflow(changed)
        return 0
    if not changed:
        print("Nothing new.")
        return 0

    collected, refused = collect_all(entries, new, listed, store)
    listings = [collected.get(entry.id) or listed.get(entry.id) for entry in entries]
    listings = [item for item in listings if item]
    if listings != list(listed.values()):
        write_index(store, listings)
    return 1 if refused else 0


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--catalog", type=Path, default=Path(__file__).with_name("catalog.toml"))
    parser.add_argument("--check", action="store_true", help="check whether anything is new only")
    parser.add_argument("--out", type=Path, help="dry run: collect into this folder instead of R2")
    return parser.parse_args()


def read_catalog(path: Path) -> list[CatalogEntry]:
    with open(path, "rb") as file:
        raw = tomllib.load(file)
    entries = [CatalogEntry(id=item["id"], source=item["source"]) for item in raw.get("package", [])]
    ids = [entry.id for entry in entries]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{path} lists a package id twice")
    return entries


def read_index(store) -> list[dict]:
    """Current WaOS 4 catalog packages; ignores legacy `programs`-only indexes."""
    raw = store.read(INDEX)
    if not raw:
        return []
    data = json.loads(raw)
    packages = data.get("packages")
    return packages if isinstance(packages, list) else []


def write_index(store, listings: list[dict]) -> None:
    with tempfile.TemporaryDirectory() as folder:
        index = Path(folder) / INDEX
        index.write_text(json.dumps({"packages": listings}, indent=2) + "\n")
        store.put(INDEX, index, "application/json", INDEX_CACHE)
    summary = ", ".join(f"{item['id']} {item['version']}" for item in listings)
    print(f"Wrote {INDEX}: {summary or 'no packages'}.")


def tell_the_workflow(changed: bool) -> None:
    print("Something is new." if changed else "Nothing new.")
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            output.write(f"changed={str(changed).lower()}\n")


def find_new(
    entries: list[CatalogEntry],
    listed: dict[str, dict],
    source_cache: dict[str, dict | None],
) -> dict[str, Offered]:
    new: dict[str, Offered] = {}
    for entry in entries:
        listing = listed.get(entry.id, {})
        current = listing.get("version")
        try:
            offered = latest_offered(entry, source_cache)
        except Skipped as reason:
            print(f"{entry.id}: skipped, {reason}")
            continue

        if not current or precedence(offered.version) > precedence(current):
            print(f"{entry.id}: {offered.version} is new (listed: {current or 'none'})")
            new[entry.id] = offered
        elif offered.version == current and metadata_changed(listing, offered):
            print(f"{entry.id}: {current}, metadata changed")
            new[entry.id] = offered
        elif offered.version == current and missing_icon(entry, listing, offered):
            print(f"{entry.id}: {current}, source serves an icon not yet listed")
            new[entry.id] = offered
        else:
            print(f"{entry.id}: {current}, up to date")
    return new


def metadata_changed(listing: dict, offered: Offered) -> bool:
    current_meta = {k: listing[k] for k in OPTIONAL_STR_FIELDS if k in listing}
    if current_meta != offered.metadata:
        return True
    if listing.get("name") != offered.name:
        return True
    if listing.get("presentation") != offered.presentation:
        return True
    if tuple(listing.get("commands", ())) != offered.commands:
        return True
    if tuple(listing.get("dependencies", ())) != offered.dependencies:
        return True
    return False


def missing_icon(entry: CatalogEntry, listing: dict, offered: Offered) -> bool:
    if not offered.icon_url:
        return False
    listed_icon = listing.get("icon")
    if listed_icon and PurePosixPath(listed_icon).name == file_name_of(offered.icon_url):
        return False
    try:
        download_png(offered.icon_url)
    except LeftOut as reason:
        print(f"{entry.id}: {offered.icon_url} left out, {reason}", file=sys.stderr)
        return False
    return True


def fetch_source_index(source: str, cache: dict[str, dict | None]) -> tuple[str, dict]:
    index_url = index_url_of(source)
    if index_url not in cache:
        try:
            raw = fetch(index_url)
        except (URLError, OSError) as error:
            raise Skipped(f"{index_url} could not be read: {error}")
        cache[index_url] = json.loads(raw) if raw is not None else None
    parsed = cache[index_url]
    if parsed is None:
        raise Skipped(f"{source} has no index yet ({index_url} is not found)")
    return index_url, parsed


def latest_offered(entry: CatalogEntry, cache: dict[str, dict | None]) -> Offered:
    try:
        index_url, parsed = fetch_source_index(entry.source, cache)
        packages = parsed["packages"]
        matches = [pkg for pkg in packages if pkg.get("id") == entry.id]
        if not matches:
            raise Skipped(f"{entry.source} does not list {entry.id}")
        latest = max(matches, key=lambda item: precedence(item["version"]))
        presentation = latest.get("presentation", "terminal")
        if presentation not in ("window", "terminal"):
            raise ValueError(f"invalid presentation {presentation!r}")
        commands = tuple(c for c in latest.get("commands", []) if isinstance(c, str))
        dependencies = tuple(d for d in latest.get("dependencies", []) if isinstance(d, str))
        metadata = {
            k: v
            for k in OPTIONAL_STR_FIELDS
            if isinstance((v := latest.get(k)), str) and v
        }
        icon = latest.get("icon")
        icon_url = picture_url(entry, index_url, icon) if isinstance(icon, str) and icon else None
        size = latest.get("size")
        offered = Offered(
            id=entry.id,
            name=latest["name"],
            version=latest["version"],
            presentation=presentation,
            commands=commands,
            dependencies=dependencies,
            sha256=latest["sha256"].lower(),
            size=size if isinstance(size, int) and size >= 0 else None,
            url=urljoin(index_url, latest["package"]),
            icon_url=icon_url,
            metadata=metadata,
        )
    except Skipped:
        raise
    except (ValueError, KeyError, TypeError, AttributeError, json.JSONDecodeError) as error:
        raise Skipped(f"{entry.source} index is invalid: {error!r}")

    if not HEX_SHA256.fullmatch(offered.sha256) or not FILE_NAME.fullmatch(offered.file_name):
        raise Skipped(f"{entry.source} lists an invalid sha256 or filename for {entry.id}")
    return offered


def picture_url(entry: CatalogEntry, index_url: str, picture: str) -> str | None:
    url = urljoin(index_url, picture)
    if origin(url) != origin(index_url):
        print(f"{entry.id}: {url} left out, off source origin", file=sys.stderr)
        return None
    name = file_name_of(url)
    if not FILE_NAME.fullmatch(name) or not name.lower().endswith(".png"):
        print(f"{entry.id}: {url} left out, not a PNG filename", file=sys.stderr)
        return None
    return url


def origin(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    return parsed.scheme, parsed.netloc


def index_url_of(source: str) -> str:
    if source.startswith("github.com/"):
        return f"https://{source}/releases/latest/download/{INDEX}"
    url = urlparse(source if "://" in source else f"https://{source}")
    local = url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1")
    if not url.hostname or not (url.scheme == "https" or local):
        raise ValueError(f"{source} is neither github.com/<owner>/<repo> nor an https source")
    path = url.path.strip("/")
    folder = f"{path}/" if path else SITE_FOLDER
    return f"{url.scheme}://{url.netloc}/{folder}{INDEX}"


def precedence(version: str):
    match = SEMVER.fullmatch(version)
    if not match:
        raise ValueError(f"not semver: {version!r}")
    major, minor, patch, pre_release = match.groups()
    release = (int(major), int(minor), int(patch))
    if pre_release is None:
        return release, (1,)
    identifiers = [
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in pre_release.split(".")
    ]
    return release, (0, *identifiers)


def collect_all(
    entries: list[CatalogEntry],
    new: dict[str, Offered],
    listed: dict[str, dict],
    store,
) -> tuple[dict[str, dict], list[str]]:
    collected: dict[str, dict] = {}
    refused: list[str] = []
    for entry in entries:
        if entry.id not in new:
            continue
        offered = new[entry.id]
        try:
            collected[entry.id] = collect_one(entry, offered, listed.get(entry.id), store)
            print(f"{entry.id}: {offered.version} collected")
        except Refused as reason:
            print(f"{entry.id}: {offered.version} refused, {reason}", file=sys.stderr)
            refused.append(entry.id)
    return collected, refused


def collect_one(entry: CatalogEntry, offered: Offered, listing: dict | None, store) -> dict:
    if listing and listing.get("version") == offered.version and listing.get("sha256") == offered.sha256:
        pkg_key = listing["package"]
        pkg_size = listing.get("size") or offered.size
    else:
        pkg_key, pkg_size = collect_package(entry, offered, store)

    icon_key = copy_icon(entry, offered, store) if offered.icon_url else None
    result: dict = {"id": entry.id}
    if "slug" in offered.metadata:
        result["slug"] = offered.metadata["slug"]
    result["name"] = offered.name
    result["version"] = offered.version
    for field in ("description", "homepage", "repository", "license"):
        if field in offered.metadata:
            result[field] = offered.metadata[field]
    result["presentation"] = offered.presentation
    if offered.commands:
        result["commands"] = list(offered.commands)
    if offered.dependencies:
        result["dependencies"] = list(offered.dependencies)
    if icon_key:
        result["icon"] = icon_key
    result["package"] = pkg_key
    if pkg_size is not None:
        result["size"] = pkg_size
    result["sha256"] = offered.sha256
    return result


def collect_package(entry: CatalogEntry, offered: Offered, store) -> tuple[str, int]:
    key = f"{entry.id}/{offered.version}/{offered.file_name}"
    with tempfile.TemporaryDirectory() as folder:
        pkg_path = Path(folder) / offered.file_name
        download(offered.url, pkg_path)
        data = pkg_path.read_bytes()
        check_sha256(data, offered.sha256)
        check_wapk_manifest(pkg_path, entry.id, offered.version)
        copy_once(store, key, pkg_path, offered.sha256)
    return key, len(data)


def copy_icon(entry: CatalogEntry, offered: Offered, store) -> str | None:
    assert offered.icon_url is not None
    key = f"{entry.id}/{offered.version}/{file_name_of(offered.icon_url)}"
    if store.read(key) is not None:
        return key
    try:
        png = download_png(offered.icon_url)
    except LeftOut as reason:
        print(f"{entry.id}: {offered.icon_url} left out, {reason}", file=sys.stderr)
        return None
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / file_name_of(offered.icon_url)
        file.write_bytes(png)
        store.put(key, file, "image/png", IMMUTABLE_CACHE)
    return key


def download_png(url: str) -> bytes:
    try:
        data = fetch(url)
    except (URLError, OSError) as error:
        raise LeftOut(f"could not be downloaded: {error}")
    if data is None:
        raise LeftOut("not found")
    if not data.startswith(PNG_SIGNATURE):
        raise LeftOut("not a PNG")
    return data


def download(url: str, file: Path) -> None:
    try:
        data = fetch(url)
    except (URLError, OSError) as error:
        raise Refused(f"{url} could not be downloaded: {error}")
    if data is None:
        raise Refused(f"{url} is not found")
    file.write_bytes(data)


def check_sha256(data: bytes, expected: str) -> None:
    actual = sha256_of(data)
    if actual != expected:
        raise Refused(f"SHA-256 is {actual}, source lists {expected}")


def check_wapk_manifest(file: Path, expected_id: str, expected_version: str) -> None:
    """Verifies the .wapk ZIP contains a valid WaOS 4 manifest.toml matching id/version and entries."""
    try:
        with zipfile.ZipFile(file, "r") as archive:
            names = set(archive.namelist())
            if "manifest.toml" not in names:
                raise Refused("missing manifest.toml")
            manifest = tomllib.loads(archive.read("manifest.toml").decode("utf-8"))
    except (zipfile.BadZipFile, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise Refused(f"invalid .wapk archive: {error}")

    actual_id = manifest.get("id")
    actual_version = manifest.get("version")
    if (actual_id, actual_version) != (expected_id, expected_version):
        raise Refused(
            f"manifest declares {actual_id!r} {actual_version!r}, expected {expected_id!r} {expected_version!r}"
        )
    components = manifest.get("components")
    if not isinstance(components, dict) or not components:
        raise Refused("manifest declares no components")
    for comp_name, spec in components.items():
        entry = spec.get("entry") if isinstance(spec, dict) else None
        if not isinstance(entry, str) or entry not in names:
            raise Refused(f"component {comp_name!r} entry {entry!r} missing from .wapk")


def copy_once(store, key: str, package: Path, sha256: str) -> None:
    existing = store.read(key)
    if existing is None:
        store.put(key, package, "application/octet-stream", IMMUTABLE_CACHE)
    elif sha256_of(existing) != sha256:
        raise Refused(f"{key} already exists in bucket with different bytes")


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_name_of(url: str) -> str:
    return unquote(PurePosixPath(urlparse(url).path).name)


def fetch(url: str) -> bytes | None:
    request = Request(url, headers={"User-Agent": "waos-apps-catalog"})
    try:
        with urlopen(request, timeout=120) as response:
            return response.read()
    except HTTPError as error:
        if error.code == 404:
            return None
        raise


class R2:
    def __init__(self, bucket: str, served_at: str, folder: str):
        self.bucket, self.served_at, self.folder = bucket, served_at, folder

    def read(self, key: str) -> bytes | None:
        return fetch(urljoin(self.served_at, self.folder + key))

    def put(self, key: str, file: Path, content_type: str, cache_control: str) -> None:
        subprocess.run(
            [
                "npx",
                "--yes",
                "wrangler@4",
                "r2",
                "object",
                "put",
                f"{self.bucket}/{self.folder}{key}",
                "--file",
                str(file),
                "--content-type",
                content_type,
                "--cache-control",
                cache_control,
                "--remote",
            ],
            check=True,
        )


class Folder:
    def __init__(self, root: Path):
        self.root = root

    def read(self, key: str) -> bytes | None:
        path = self.root / key
        return path.read_bytes() if path.exists() else None

    def put(self, key: str, file: Path, content_type: str, cache_control: str) -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, path)


if __name__ == "__main__":
    sys.exit(main())
