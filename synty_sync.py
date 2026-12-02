#!/usr/bin/env python3
from __future__ import annotations
import argparse
import functools
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import textwrap
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from http.cookiejar import MozillaCookieJar, LoadError
from pathlib import Path
from queue import Queue
from typing import Optional
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from send2trash import send2trash
from tqdm import tqdm

LIBRARY_URL_TEMPLATE = "https://syntystore.com/apps/downloads/orders/{customer_id}"
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
WINDOWS_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RETRY_STATUSES = {429, 500, 502, 503, 504}
_REQUEST_ATTEMPTS = 4

_USE_COLOR = sys.stdout.isatty()

def _color(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _USE_COLOR else text

TAG_INFO = _color("93", "[•]")   # yellow
TAG_OK   = _color("92", "[✓]")   # green
TAG_ERR  = _color("91", "[✗]")   # red


def _fit_table_widths(widths: list[int]) -> list[int]:
    """Reserve borders/padding and one spare terminal column to avoid auto-wrap."""
    available = max(len(widths), shutil.get_terminal_size((120, 24)).columns - 1
                    - (3 * len(widths) + 1))
    widths = list(widths)
    while sum(widths) > available:
        widest = max(range(len(widths)), key=widths.__getitem__)
        widths[widest] -= 1
    return widths


def _wrapped_table_row(cells, widths) -> str:
    # Break long filenames as well as prose; never truncate identifying text.
    columns = [
        [line for paragraph in str(cell).split("\n")
         for line in (textwrap.wrap(paragraph, width=width,
                                    break_long_words=True, break_on_hyphens=False) or [""])]
        for cell, width in zip(cells, widths)
    ]
    return "\n".join(
        "│ " + " │ ".join(
            (column[line] if line < len(column) else "").ljust(width)
            for column, width in zip(columns, widths)
        ) + " │"
        for line in range(max(map(len, columns)))
    )


def _print_table(headers: tuple[str, ...], blocks: list[list[tuple[str, ...]]]) -> None:
    """Rows inside one block are printed together, with separators only between blocks."""
    rows = [headers, *(row for block in blocks for row in block)]
    widths = _fit_table_widths([max(len(row[column]) for row in rows)
                                for column in range(len(headers))])

    def hline(left: str, mid: str, right: str) -> str:
        return left + mid.join("─" * (width + 2) for width in widths) + right

    print(hline("╭", "┬", "╮"))
    print(_wrapped_table_row(headers, widths))
    for block in blocks:
        print(hline("├", "┼", "┤"))
        for row in block:
            print(_wrapped_table_row(row, widths))
    print(hline("╰", "┴", "╯"))


def _write_json_atomic(path: Path, data: dict) -> None:
    """Leave the previous record intact if serialization or replacement fails."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _load_manifest(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"Cannot read manifest {path}: invalid JSON. "
                         "The existing file was left untouched; restore or repair it before retrying.") from exc
    if not isinstance(manifest, dict) or any(not isinstance(value, dict) for value in manifest.values()):
        raise ValueError(f"Invalid manifest structure in {path}. The existing file was left untouched.")
    return manifest


@dataclass
class RemoteFile:
    pack_title: str            # e.g. "POLYGON - Battle Royale Pack"
    base_name: str             # e.g. "POLYGON_BattleRoyale"
    variant: Optional[str]     # e.g. "Unity_2022_3" or None for icons / inline-version files
    version: Optional[str]     # e.g. "v1_9_0" or None
    size_str: str              # raw "(105 MB)"
    download_url: str
    is_icon: bool = False
    detected_family: Optional[str] = None  # set when the name alone does not state the engine

    @property
    def family(self) -> Optional[str]:
        return _family_from_name(self.variant) or self.detected_family

    @property
    def variant_slot(self) -> str:
        if self.is_icon:
            return f"{self.base_name}::ICON"
        if self.variant:
            return f"{self.base_name}::{self.variant}"
        return f"{self.base_name}::SOURCE"  # inline-version files like "..._Source_Files | v4"

    @property
    def version_tuple(self) -> tuple[int, ...]:
        if not self.version:
            return ()
        nums = re.findall(r"\d+", self.version)
        return tuple(int(num) for num in nums) if nums else ()


@dataclass
class LocalFile:
    path: Path
    base_name: str
    variant: Optional[str]
    version: Optional[str]

    @property
    def family(self) -> Optional[str]:
        return _family_from_name(self.variant) or _family_from_file(self.path)


def _format_bytes(n: float) -> str:
    if n < 1024:
        return f"{n:.0f}B"
    if n < 1024**2:
        return f"{n / 1024:.0f}KB"
    if n < 1024**3:
        return f"{n / 1024**2:.0f}MB"
    return f"{n / 1024**3:.1f}GB"


_SIZE_RE = re.compile(r"([\d.]+)\s*(KB|MB|GB|TB|B)?", re.I)
_SIZE_UNITS = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}


def _parse_size_str(size_str: str) -> int:
    if not size_str:
        return 0
    match = _SIZE_RE.search(size_str)
    if not match:
        return 0
    return int(float(match.group(1)) * _SIZE_UNITS.get((match.group(2) or "B").upper(), 1))


_BAR_FMT = ("{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} "
            "[RUN {elapsed}, ETA {remaining}, TOTAL @TOTAL@]")


_ENGINE_KEYWORDS = (("unity", "Unity"), ("unreal", "Unreal"), ("ue", "Unreal"), ("godot", "Godot"))


def _family_from_name(variant: Optional[str]) -> Optional[str]:
    """Engine family the name states outright, or None when the name does not say."""
    if not variant:
        return "SOURCE"
    variant_lower = variant.lower()
    if "source" in variant_lower:
        return "SOURCE"
    for keyword, family in _ENGINE_KEYWORDS:
        if variant_lower.startswith(keyword):
            return family
    return None


def _family_from_listing(names: list[str]) -> str:
    """Engine family of an archive, judged by the project files inside it."""
    lowered = [name.lower() for name in names]
    if any(name.endswith((".uproject", ".uasset")) for name in lowered):
        return "Unreal"
    if any(name.endswith(("project.godot", ".tscn")) for name in lowered):
        return "Godot"
    if any(name.endswith(".unitypackage") for name in lowered):
        return "Unity"
    return "SOURCE"


@functools.lru_cache(maxsize=None)
def _family_from_file(path: Path) -> Optional[str]:
    suffix = path.suffix.lower()
    if suffix == ".unitypackage":
        return "Unity"
    if suffix == ".zip":
        try:
            with zipfile.ZipFile(path) as archive:
                return _family_from_listing(archive.namelist())
        except (zipfile.BadZipFile, OSError):
            return None
    return None


def _detect_format(remote: "RemoteFile") -> str:
    if remote.is_icon:
        return "icon"
    formats = {"Unity": "unity", "Unreal": "unreal", "Godot": "godot"}
    return formats.get(remote.family, "source")


def _engine_version_tuple(variant: Optional[str]) -> tuple[int, ...]:
    if not variant:
        return ()
    return tuple(int(num) for num in re.findall(r"\d+", variant))


def _variant_key(variant: str) -> str:
    return re.sub(r"[._]", "", variant.lower())


def _variant_group(variant: Optional[str], family: Optional[str]) -> str:
    """Group engine releases together, but keep distinct source assets apart."""
    if variant and family in ("SOURCE", None):
        return _variant_key(variant)
    return (family or "").lower()


def filter_latest_only(remote_files: list["RemoteFile"]) -> list["RemoteFile"]:
    """Per (base_name, engine_family), keep only the file with the newest
    (engine_version, pack_version). Icons are always kept."""
    groups: dict[tuple[str, str], list[RemoteFile]] = {}
    for remote in remote_files:
        if remote.is_icon:
            groups.setdefault((remote.base_name, "ICON"), []).append(remote)
            continue
        groups.setdefault((remote.base_name, _variant_group(remote.variant, remote.family)), []).append(remote)

    kept: list[RemoteFile] = []
    for files in groups.values():
        if len(files) == 1:
            kept.append(files[0])
            continue
        best = max(files, key=lambda remote: (_engine_version_tuple(remote.variant), remote.version_tuple))
        kept.append(best)
    return kept


def expected_filename(remote: "RemoteFile", existing_paths: list[Path]) -> str:
    if remote.is_icon:
        return remote.base_name  # already has the .png/.jpg extension
    base = "_".join(filter(None, [remote.base_name, remote.variant, remote.version]))
    if existing_paths:
        return base + existing_paths[0].suffix
    if not remote.variant or not remote.family:
        return base
    return base + (".unitypackage" if remote.family == "Unity" else ".zip")


def make_session(cookies_path: Path) -> requests.Session:
    if not cookies_path.exists():
        sys.exit(f"{TAG_ERR} Cookies file not found: {cookies_path}\n"
                 f"    Export your syntystore.com cookies as Netscape format and save here.")
    jar = MozillaCookieJar(str(cookies_path))
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except (LoadError, OSError, UnicodeError):
        sys.exit(f"{TAG_ERR} Cannot read cookies file: {cookies_path}. "
                 "Export it in Netscape cookies.txt format.")
    session = requests.Session()
    session.cookies = jar
    session.headers.update(DEFAULT_HEADERS)
    return session


def _retryable(exc: requests.RequestException) -> bool:
    if isinstance(exc, requests.exceptions.SSLError):
        return False
    if isinstance(exc, requests.HTTPError):
        return exc.response is not None and exc.response.status_code in _RETRY_STATUSES
    return isinstance(exc, (requests.ConnectionError, requests.Timeout,
                            requests.exceptions.ChunkedEncodingError,
                            requests.exceptions.ContentDecodingError))


def _retry_delay(exc: requests.RequestException, attempt: int) -> float:
    delay = min(2 ** attempt, 60)
    if exc.response is not None:
        value = exc.response.headers.get("Retry-After", "")
        try:
            delay = float(value)
        except ValueError:
            try:
                delay = parsedate_to_datetime(value).timestamp() - time.time()
            except (TypeError, ValueError, OverflowError):
                pass
    return max(0, min(delay, 60))


def _get_with_retries(session: requests.Session, url: str, **kwargs) -> requests.Response:
    for attempt in range(_REQUEST_ATTEMPTS):
        response = None
        try:
            response = session.get(url, **kwargs)
            response.raise_for_status()
            return response
        except requests.RequestException as exc:
            if response is not None:
                response.close()
            if not _retryable(exc) or attempt == _REQUEST_ATTEMPTS - 1:
                raise
            time.sleep(_retry_delay(exc, attempt))
    raise AssertionError("unreachable")


def _describe_error(exc: Exception) -> str:
    """Explain request failures without exposing cookies or signed query strings."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        code = exc.response.status_code
        if code == 429:
            return "Rate limited (HTTP 429). Wait before retrying or reduce --workers."
        if code == 401:
            return "Authentication required (HTTP 401). Re-export cookies from your logged-in library."
        if code == 403:
            return "Access refused (HTTP 403). Check access in your browser; cookie expiry is not confirmed."
        if code >= 500:
            return f"Server error (HTTP {code}). Try again later."
        return f"Request failed (HTTP {code})."
    if isinstance(exc, requests.exceptions.SSLError):
        return "TLS certificate verification failed. Check your certificate/proxy configuration."
    if isinstance(exc, requests.Timeout):
        return "Network request timed out. Check connectivity and try again."
    if isinstance(exc, requests.ConnectionError):
        return "Network connection failed. Check your connection, DNS, and proxy settings."
    if isinstance(exc, requests.RequestException):
        return f"Network transfer failed ({type(exc).__name__})."
    return str(exc)


def _is_login_url(url: str) -> bool:
    return bool(re.search(r"/(?:login|sign-in|signin)(?:/|$)", urlparse(url).path, re.I))


def _is_login_page(response: requests.Response) -> bool:
    if _is_login_url(response.url):
        return True
    soup = BeautifulSoup(response.text, "html.parser")
    return bool(soup.select_one(
        'form[action*="/account/login"], form[action*="/authentication/login"]'))


def _require_authenticated_page(response: requests.Response) -> None:
    if _is_login_page(response):
        raise ValueError("Synty returned a sign-in page. Export cookies from your logged-in downloads library.")


_CUSTOMER_ID_PATTERNS = (
    re.compile(r"/apps/downloads/orders/(\d+)"),
    re.compile(r"/apps/downloads/customers/(\d+)"),
    re.compile(r"gid://shopify/Customer/(\d+)"),
    re.compile(r'"customer_id"\s*:\s*"?(\d+)'),
    re.compile(r'data-customer-id="(\d+)"'),
)


def _probe_for_customer_id(session: requests.Session, url: str) -> tuple[Optional[str], int, str]:
    """Returns (customer_id, status_code, debug). status_code is 0 on network error."""
    try:
        response = _get_with_retries(session, url, allow_redirects=True, timeout=30)
    except requests.RequestException as exc:
        status = exc.response.status_code if exc.response is not None else 0
        return None, status, _describe_error(exc)

    if _is_login_page(response):
        return None, response.status_code, "Synty returned a sign-in page."
    final_match = re.search(r"/apps/downloads/(?:orders|customers)/(\d+)", urlparse(response.url).path)
    if final_match:
        return final_match.group(1), response.status_code, f"HTTP {response.status_code}"

    for pattern in _CUSTOMER_ID_PATTERNS:
        body_match = pattern.search(response.text)
        if body_match:
            return body_match.group(1), response.status_code, f"HTTP {response.status_code}"

    destination = urlparse(response.url)
    return None, response.status_code, f"HTTP {response.status_code}, no customer ID at {destination.hostname}{destination.path}"


def detect_customer_id(session: requests.Session) -> str:
    probes = (
        "https://syntystore.com/apps/downloads/orders",
        "https://syntystore.com/apps/downloads",
        "https://syntystore.com/account.json",
        "https://syntystore.com/account/orders",
        "https://syntystore.com/account",
        "https://account.syntystore.com/",
        "https://account.syntystore.com/orders",
    )
    statuses: list[int] = []
    diagnostics: list[str] = []
    for url in probes:
        customer_id, status, debug = _probe_for_customer_id(session, url)
        statuses.append(status)
        diagnostics.append(f"    {url}: {debug}")
        if customer_id:
            return customer_id
    if 429 in statuses:
        reason = "Rate limited by Synty (HTTP 429). Wait a few minutes before retrying."
    elif any(code >= 500 for code in statuses):
        reason = "Synty returned server errors. Try again later."
    elif all(code == 0 for code in statuses):
        reason = "Could not reach Synty. Check the network, DNS, proxy, or TLS errors below."
    elif 401 in statuses or any("sign-in page" in line for line in diagnostics):
        reason = ("Synty requires sign-in. Export cookies from your logged-in downloads library, "
                  "including session/HttpOnly cookies and account.syntystore.com cookies when needed.")
    elif 403 in statuses:
        reason = "Synty refused access (HTTP 403). Check access in your browser; cookie expiry is not confirmed."
    else:
        reason = "Could not detect your customer ID. Synty's page layout or login flow may have changed."
    sys.exit(f"{TAG_ERR} {reason}\n" + "\n".join(diagnostics))


def fetch_library_packs(session: requests.Session, customer_id: str) -> list[dict]:
    packs = []
    page = 1
    base = LIBRARY_URL_TEMPLATE.format(customer_id=customer_id)
    while True:
        url = f"{base}?line_items_page={page}"
        response = _get_with_retries(session, url, timeout=30)
        _require_authenticated_page(response)
        soup = BeautifulSoup(response.text, "html.parser")
        items = soup.select("a.sky-pilot-list-item")
        if not items:
            raise ValueError("No library entries found. Cannot confirm the library is empty; "
                             "check your login or whether Synty's page layout changed.")
        for link in items:
            heading = link.select_one(".sky-pilot-file-heading")
            title = heading.get_text(strip=True) if heading else link.get_text(strip=True)
            href = urljoin(response.url, link["href"])
            packs.append({"title": title, "url": href})
        # next link?
        next_link = soup.find("a", string=re.compile(r"Next"))
        if not next_link:
            break
        page += 1
        if page > 100:  # safety
            raise ValueError("Library pagination exceeded 100 pages; scan is incomplete.")
    return packs


_VERSION_RE = re.compile(
    r"^(?P<variant>.+?)\s*\|\s*"
    r"(?P<version>v[\d_.]+(?:[A-Z][A-Z0-9_]*)?)\s*$",
    re.I,
)

# recognized variant suffix (trailing part of a heading that names a build, not the pack)
_VARIANT_SUFFIX_RE = re.compile(
    r"_(Source_?[A-Za-z][A-Za-z0-9_]*|Unity[A-Za-z0-9_.]*|Unreal[A-Za-z0-9_.]*|Godot[A-Za-z0-9_.]*|UE\d+|\d+[._]\d+(?:[._]\d+)*)$",
    re.IGNORECASE,
)

# trailing "(340 KB)" / "(1.2 MB)" sometimes baked into a Synty heading text
_SIZE_TAIL_RE = re.compile(r"\s*\(\s*[\d.]+\s*(?:B|KB|MB|GB|TB)\s*\)\s*$", re.IGNORECASE)


def parse_pack_page(session: requests.Session, pack_url: str, pack_title: str) -> list[RemoteFile]:
    response = _get_with_retries(session, pack_url, timeout=30)
    _require_authenticated_page(response)
    soup = BeautifulSoup(response.text, "html.parser")
    files: list[RemoteFile] = []

    for wrap in soup.select(".sky-pilot-file-wrapper"):
        heading = wrap.select_one(".sky-pilot-file-heading")
        if not heading:
            continue
        size_span = heading.select_one(".sky-pilot-file-size")
        size_str = size_span.get_text(strip=True) if size_span else ""

        # variant span is the one that's not the file-size span
        variant_span = None
        for span in heading.find_all("span"):
            if "sky-pilot-file-size" in span.get("class", []):
                continue
            variant_span = span
            break
        variant_text = variant_span.get_text(strip=True) if variant_span else None

        base_parts = []
        for child in heading.children:
            if getattr(child, "name", None) is None:  # NavigableString
                text = str(child).strip()
                if text:
                    base_parts.append(text)
        base_name = " ".join(base_parts).strip()

        # Synty occasionally inlines the file size into the heading text instead of
        # using a separate sky-pilot-file-size span, e.g. "...| v2(340 KB)"
        if variant_text:
            variant_text = _SIZE_TAIL_RE.sub("", variant_text).strip() or None
        base_name = _SIZE_TAIL_RE.sub("", base_name).strip()

        # source-files / engine entries embed the version inline,
        # e.g. "..._Source_Files | v4" or "..._2022_3 | v1_2_0"
        inline_match = _VERSION_RE.match(base_name)
        if inline_match and not variant_text:
            raw_base = inline_match.group("variant").strip()
            inline_version = inline_match.group("version")
            suffix_match = _VARIANT_SUFFIX_RE.search(raw_base)
            if suffix_match:
                base_name = raw_base[: suffix_match.start()]
                variant_text = f"{suffix_match.group(1)} | {inline_version}"
            else:
                base_name = raw_base
                variant_text = f"SOURCE | {inline_version}"

        variant, version = None, None
        if variant_text:
            match = _VERSION_RE.match(variant_text)
            if match:
                variant = match.group("variant").strip()
                version = match.group("version").strip()
            else:
                variant = variant_text

        # heading without a separator may still carry an implicit variant suffix
        # e.g. "SIMPLE_Port_Source_Files" -> base=SIMPLE_Port, variant=Source_Files
        if variant is None:
            suffix_match = _VARIANT_SUFFIX_RE.search(base_name)
            if suffix_match:
                variant = suffix_match.group(1)
                base_name = base_name[: suffix_match.start()]

        is_icon = "_ICON" in base_name.upper() and base_name.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))

        download_link = wrap.select_one(".sky-pilot-actions a.sky-pilot-button")
        if not download_link or not download_link.get("href"):
            continue
        download_url = urljoin(response.url, download_link["href"])

        files.append(RemoteFile(
            pack_title=pack_title,
            base_name=base_name,
            variant=variant,
            version=version,
            size_str=size_str,
            download_url=download_url,
            is_icon=is_icon,
        ))
    if not files:
        raise ValueError("No downloadable files found; the pack page may require login or its layout changed.")
    return files


def normalize_pack_title(title: str) -> str:
    # strip Windows-illegal characters
    normalized = title.replace("|", " ")
    normalized = WINDOWS_ILLEGAL.sub("", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized


def find_or_make_pack_dir(root: Path, pack_title: str, dry_run: bool) -> Path:
    target_norm = normalize_pack_title(pack_title)
    target_key = target_norm.lower()
    if root.exists():
        for sub in root.iterdir():
            if sub.is_dir() and normalize_pack_title(sub.name).lower() == target_key:
                return sub
    new_dir = root / target_norm
    if not dry_run:
        new_dir.mkdir(parents=True, exist_ok=True)
    return new_dir


_LOCAL_VERSION_RE = re.compile(r"_(?P<version>v[\d_.]+(?:[A-Z][A-Z0-9_]*)?)$")
_LOCAL_ICON_RE = re.compile(r"^(?P<base>.+)_ICON$", re.IGNORECASE)
_ICON_EXTS = (".png", ".jpg", ".jpeg", ".webp")


def parse_local_filename(path: Path) -> Optional[LocalFile]:
    if path.name.lower().endswith((".part", ".part.json")):
        return None
    stem = path.stem

    icon_match = _LOCAL_ICON_RE.match(stem)
    if icon_match and path.suffix.lower() in _ICON_EXTS:
        return LocalFile(
            path=path,
            base_name=icon_match.group("base"),
            variant="ICON",
            version=None,
        )

    version: Optional[str] = None
    rest = stem
    version_match = _LOCAL_VERSION_RE.search(stem)
    if version_match:
        version = version_match.group("version")
        rest = stem[: version_match.start()]

    suffix_match = _VARIANT_SUFFIX_RE.search(rest)
    if not suffix_match:
        return None
    return LocalFile(
        path=path,
        base_name=rest[: suffix_match.start()],
        variant=suffix_match.group(1),
        version=version,
    )


def version_tuple(version_str: Optional[str]) -> tuple[int, ...]:
    if not version_str:
        return ()
    return tuple(int(num) for num in re.findall(r"\d+", version_str))


_ARCHIVE_TAIL_BYTES = 64 * 1024


class _RemoteFileReader(io.RawIOBase):
    """Read-only, seekable view of a download, fetched in byte ranges on demand."""

    def __init__(self, session: requests.Session, link: str) -> None:
        # One request for the end of the file follows the link to the real file,
        # reports its size, and usually covers a whole zip directory.
        self._session = session
        response = self._fetch(link, f"bytes=-{_ARCHIVE_TAIL_BYTES}")
        self.url = response.url
        self._tail = response.content
        self._size = int(response.headers["Content-Range"].rsplit("/", 1)[1])
        self._tail_start = self._size - len(self._tail)
        self._position = 0

    def _fetch(self, url: str, byte_range: str) -> requests.Response:
        response = _get_with_retries(self._session, url, stream=True, timeout=60,
                                     headers={"Range": byte_range, "Accept-Encoding": "identity"})
        if _is_login_url(response.url):
            response.close()
            raise ValueError("Download redirected to sign-in. Re-export cookies from your logged-in library.")
        if response.status_code != 206 or "/" not in response.headers.get("Content-Range", ""):
            response.close()
            raise ValueError("The file host did not allow a partial read, so the file cannot be identified.")
        return response

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        start = {io.SEEK_SET: 0, io.SEEK_CUR: self._position, io.SEEK_END: self._size}[whence]
        self._position = max(0, start + offset)
        return self._position

    def readinto(self, buffer) -> int:
        end = min(self._position + len(buffer), self._size)
        if self._position >= end:
            return 0
        if self._position >= self._tail_start:
            data = self._tail[self._position - self._tail_start:end - self._tail_start]
        else:
            data = self._fetch(self.url, f"bytes={self._position}-{end - 1}").content
        buffer[:len(data)] = data
        self._position += len(data)
        return len(data)


def _probe_remote_family(session: requests.Session, remote: RemoteFile) -> str:
    """Identify a file from its download link without downloading it."""
    reader = _RemoteFileReader(session, remote.download_url)
    suffix = Path(urlparse(reader.url).path).suffix.lower()
    if suffix == ".unitypackage":
        return "Unity"
    if suffix != ".zip":
        return "SOURCE"
    try:
        with zipfile.ZipFile(reader) as archive:
            return _family_from_listing(archive.namelist())
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Cannot identify {remote.base_name}: its archive listing is unreadable.") from exc


def identify_families(session: requests.Session, remote_files: list[RemoteFile], pack_dir: Path) -> None:
    """When a name does not state the engine, look at the file itself: a local copy first, else the link."""
    local_files: Optional[list[LocalFile]] = None
    for remote in remote_files:
        if remote.is_icon or remote.family:
            continue
        if local_files is None:
            local_files = [local for child in (pack_dir.iterdir() if pack_dir.is_dir() else ())
                           if child.is_file() and (local := parse_local_filename(child))]
        for local in local_files:
            if (local.base_name.lower() == remote.base_name.lower()
                    and _variant_key(local.variant) == _variant_key(remote.variant)):
                remote.detected_family = _family_from_file(local.path)
                if remote.detected_family:
                    break
        if not remote.detected_family:
            remote.detected_family = _probe_remote_family(session, remote)


def decide_action(remote: RemoteFile, pack_dir: Path, force: bool) -> tuple[str, list[Path]]:
    if force:
        return ("first-download", [])
    if not pack_dir.exists():
        return ("first-download", [])

    same_slot = []  # (LocalFile, (engine_version_tuple, pack_version_tuple))
    for child in pack_dir.iterdir():
        if not child.is_file():
            continue
        # Icons and unversioned auxiliary files (e.g. Read_Me.txt) match
        # by full filename; they have no engine/version suffix to parse.
        if remote.is_icon or (remote.variant is None and remote.version is None
                              and Path(remote.base_name).suffix):
            if child.name.lower() == remote.base_name.lower():
                return ("skip", [child])
            continue
        local = parse_local_filename(child)
        if not local:
            continue
        if local.base_name.lower() != remote.base_name.lower():
            continue
        # e.g. remote Unity_2022_3_v1_1_0 is an upgrade of local Unity_2021_3_v1_0_4
        if remote.variant and local.variant:
            if _variant_group(local.variant, local.family) != _variant_group(remote.variant, remote.family):
                continue
        local_key = (_engine_version_tuple(local.variant), version_tuple(local.version))
        same_slot.append((local, local_key))

    if not same_slot:
        return ("first-download", [])

    remote_key = (_engine_version_tuple(remote.variant), remote.version_tuple)
    for local, local_key in same_slot:
        if local_key == remote_key:
            return ("skip", [local.path])
    # if local is ahead of remote, skip rather than downgrade
    newest_local = max(same_slot, key=lambda entry: entry[1])
    if newest_local[1] > remote_key:
        return ("skip", [newest_local[0].path])
    sorted_paths = [local.path for local, _ in sorted(same_slot, key=lambda entry: entry[1])]
    return ("new-version", sorted_paths)


def _collect_prune_candidates(plan: list) -> tuple[list[Path], set[Path]]:
    prune_set: set[Path] = set()
    new_version_paths: set[Path] = set()

    # files explicitly marked as backups are never auto-pruned
    def _is_protected(path: Path) -> bool:
        upper = path.name.upper()
        return "_ARCHIVED" in upper or "_BACKUP" in upper or "_KEEP" in upper

    for remote, _pack_dir, action, existing_paths in plan:
        if action != "new-version":
            continue
        new_ext = Path(expected_filename(remote, existing_paths)).suffix.lower()
        for old_path in existing_paths:
            if new_ext and old_path.suffix.lower() != new_ext:
                continue
            if _is_protected(old_path):
                continue
            prune_set.add(old_path)
            new_version_paths.add(old_path)

    seen_dirs: set[Path] = set()
    for _remote, pack_dir, _action, _existing_paths in plan:
        if pack_dir in seen_dirs or not pack_dir.exists():
            continue
        seen_dirs.add(pack_dir)

        groups: dict[tuple, list] = {}
        for child in pack_dir.iterdir():
            if not child.is_file() or child.name == "manifest.json":
                continue
            local = parse_local_filename(child)
            if not local or local.variant == "ICON":
                continue
            family = _variant_group(local.variant, local.family)
            slot_key = (local.base_name.lower(), family, child.suffix.lower())
            composite = (_engine_version_tuple(local.variant), version_tuple(local.version))
            groups.setdefault(slot_key, []).append((child, composite))

        for entries in groups.values():
            if len(entries) < 2:
                continue
            newest_key = max(key for _, key in entries)
            for path, key in entries:
                if key < newest_key and not _is_protected(path):
                    prune_set.add(path)

    return sorted(prune_set), new_version_paths


def _download_once(session: requests.Session, remote: RemoteFile, pack_dir: Path,
                   pbar_position: int, *, allow_resume: bool = True) -> tuple[str, Path, str]:
    # Identify the asset independently of expiring signed download URLs.
    identity = hashlib.sha256(json.dumps([
        remote.pack_title, remote.base_name, remote.variant, remote.version
    ]).encode("utf-8")).hexdigest()
    metadata_path = pack_dir / f".synty-{identity}.part.json"
    metadata = {}
    if allow_resume and metadata_path.exists():
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if not isinstance(metadata, dict):
                metadata = {}
        except (ValueError, OSError):
            metadata = {}

    offset = 0
    saved_filename = metadata.get("filename", "")
    validator = metadata.get("validator", "")
    if (isinstance(saved_filename, str) and saved_filename not in ("", ".", "..")
            and not WINDOWS_ILLEGAL.search(saved_filename)
            and isinstance(validator, str) and validator):
        partial = pack_dir / (saved_filename + ".part")
        if partial.is_file():
            offset = partial.stat().st_size
    headers = {"Accept-Encoding": "identity"}
    if offset:
        headers.update({"Range": f"bytes={offset}-", "If-Range": validator})

    with session.get(remote.download_url, stream=True, allow_redirects=True,
                     timeout=60, headers=headers) as response:
        if offset and response.status_code == 416:
            # A complete/stale partial is not proof of a valid download. Restart.
            response.close()
            return _download_once(session, remote, pack_dir, pbar_position, allow_resume=False)
        response.raise_for_status()
        if _is_login_url(response.url):
            raise ValueError("Download redirected to sign-in. Re-export cookies from your logged-in library.")
        content_type = response.headers.get("Content-Type", "").split(";")[0].lower()
        if content_type in ("text/html", "application/xhtml+xml") and not remote.base_name.lower().endswith((".html", ".htm")):
            raise ValueError("Received an HTML page instead of the asset. Check your login and browser access.")
        content_disposition = response.headers.get("Content-Disposition", "")
        match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', content_disposition)
        filename = requests.utils.unquote(match.group(1)) if match else Path(urlparse(response.url).path).name
        filename = WINDOWS_ILLEGAL.sub("_", filename).rstrip(" .")
        if filename in ("", ".", ".."):
            raise ValueError("The download response did not provide a valid filename.")
        out_path = pack_dir / filename
        tmp_path = pack_dir / (filename + ".part")
        encoding = response.headers.get("Content-Encoding", "identity").lower()
        if encoding not in ("", "identity"):
            raise ValueError("Unexpected compressed response; cannot safely verify download bytes.")

        etag = response.headers.get("ETag", "")
        current_validator = etag if etag and not etag.startswith("W/") else response.headers.get("Last-Modified", "")
        if response.status_code == 206:
            content_range = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)",
                                         response.headers.get("Content-Range", ""))
            if not offset or not content_range or int(content_range[1]) != offset:
                raise ValueError("Invalid Content-Range; partial download was not appended.")
            if filename != saved_filename or (current_validator and current_validator != validator):
                response.close()
                return _download_once(session, remote, pack_dir, pbar_position, allow_resume=False)
            total = int(content_range[3])
            if int(content_range[2]) != total - 1 or offset >= total:
                raise ValueError("Incomplete Content-Range; partial download was not appended.")
        elif response.status_code == 200:
            # If Range is ignored or If-Range no longer matches, replace the partial.
            offset = 0
            length = response.headers.get("Content-Length")
            total = int(length) if length is not None else None
        else:
            raise ValueError(f"Unexpected download response (HTTP {response.status_code}).")

        hasher = hashlib.sha256()
        if offset:
            with tmp_path.open("rb") as previous:
                for chunk in iter(lambda: previous.read(1024 * 1024), b""):
                    hasher.update(chunk)
        downloaded = offset
        # Truncate a restarted partial before recording its new validator.
        with tmp_path.open("ab" if offset else "wb") as out_file:
            _write_json_atomic(metadata_path, {"filename": filename, "validator": current_validator})
            with tqdm(total=total, initial=offset, unit="B", unit_scale=True,
                      desc=f"Worker {pbar_position}: {filename[:40]}",
                      position=pbar_position, leave=False, ascii=" ░▒▓█",
                      dynamic_ncols=True, mininterval=0.2, disable=None) as bar:
                for chunk in response.iter_content(chunk_size=1024 * 256):
                    if not chunk:
                        continue
                    out_file.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    bar.update(len(chunk))
        if total is not None and downloaded != total:
            raise requests.exceptions.ChunkedEncodingError(
                f"Download size mismatch: received {downloaded} of {total} bytes.")
        tmp_path.replace(out_path)
        metadata_path.unlink(missing_ok=True)
        return ("ok", out_path, hasher.hexdigest())


def download_file(session: requests.Session, remote: RemoteFile, pack_dir: Path,
                  pbar_position: int = 0) -> tuple[str, Path, Optional[str]]:
    for attempt in range(_REQUEST_ATTEMPTS):
        try:
            return _download_once(session, remote, pack_dir, pbar_position)
        except requests.RequestException as exc:
            if not _retryable(exc) or attempt == _REQUEST_ATTEMPTS - 1:
                raise
            delay = _retry_delay(exc, attempt)
            tqdm.write(f"{TAG_INFO} Worker {pbar_position}: retrying {remote.base_name} "
                       f"in {delay:g}s ({attempt + 1}/{_REQUEST_ATTEMPTS - 1}).")
            time.sleep(delay)
    raise AssertionError("unreachable")


def _sha256_file(path: Path, progress: tqdm) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
            progress.update(len(chunk))
    return hasher.hexdigest()


def verify_library(root: Path, pack_filters: list[str]) -> int:
    """Re-hash files recorded in the manifest. Works offline and changes nothing on disk."""
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        print(f"{TAG_ERR} No manifest.json in {root}. Only files downloaded by this script can be verified.")
        return 1
    try:
        manifest = _load_manifest(manifest_path)
    except ValueError as exc:
        print(f"{TAG_ERR} Verify failed: {exc}")
        return 1
    wants = [wanted.lower() for wanted in pack_filters]
    selected = {key: entry for key, entry in manifest.items()
                if not wants or any(wanted in str(entry.get("pack", "")).lower() for wanted in wants)}
    if not selected:
        print(f"{TAG_INFO} Nothing to verify. No manifest records match the current filters.")
        return 0

    to_hash: list[tuple[Path, dict]] = []
    problems: list[tuple[str, str, str]] = []
    missing = unhashed = total_bytes = 0
    for key, entry in selected.items():
        path = root / key
        if not isinstance(entry.get("sha256"), str):
            unhashed += 1
        elif not path.is_file():
            missing += 1
            problems.append(("[missing]", str(entry.get("pack", "")), path.name))
        else:
            to_hash.append((path, entry))
            try:
                total_bytes += path.stat().st_size
            except OSError:
                pass

    print(f"{TAG_INFO} Verifying {len(to_hash)} files ({_format_bytes(total_bytes)}) against manifest.json...")
    matched = failed = 0
    with tqdm(total=total_bytes, unit="B", unit_scale=True, desc="Verifying", ascii=" ░▒▓█",
              dynamic_ncols=True, mininterval=0.2, disable=None) as bar:
        for path, entry in to_hash:
            try:
                digest = _sha256_file(path, bar)
            except OSError:
                digest = None
            if digest == entry["sha256"].lower():
                matched += 1
            else:
                failed += 1
                problems.append(("[unreadable]" if digest is None else "[corrupted]",
                                 str(entry.get("pack", "")), path.name))

    # Files that predate the manifest have no checksum to compare against.
    recorded = {os.path.normcase(key) for key in manifest}
    folders = ({root / Path(key).parts[0] for key in selected} if wants
               else set(root.iterdir()))
    unrecorded = 0
    for folder in folders:
        if not folder.is_dir():
            continue
        for child in folder.iterdir():
            if (child.is_file() and not child.name.lower().endswith((".part", ".part.json"))
                    and os.path.normcase(str(child.relative_to(root))) not in recorded):
                unrecorded += 1

    if problems:
        print()
        _print_table(("Status", "Pack", "File"), [[row] for row in sorted(problems)])
    if matched:
        print(f"{TAG_OK} {matched} file(s) match their recorded checksum.")
    if failed:
        print(f"{TAG_ERR} {failed} file(s) are corrupted or unreadable. "
              'Re-download them with --pack "<pack title>" --force.')
    if missing:
        print(f"{TAG_INFO} {missing} file(s) recorded in the manifest are no longer on disk.")
    if unhashed:
        print(f"{TAG_INFO} {unhashed} manifest record(s) have no checksum and were skipped.")
    if unrecorded:
        print(f"{TAG_INFO} {unrecorded} other file(s) in the checked folders are not in the manifest "
              "and were not verified.")
    return 1 if failed else 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    parser = argparse.ArgumentParser(description="Sync Synty Store library to a local folder.")
    parser.add_argument("--path", required=True, help="Local root folder where pack subfolders live")
    parser.add_argument("--cookies", default="cookies.txt", help="Path to cookies.txt (Netscape format)")
    parser.add_argument("--dry-run", action="store_true", help="Plan only, don't download")
    parser.add_argument("--force", action="store_true", help="Re-download everything")
    parser.add_argument("--pack", action="append", default=[], help="Only sync packs whose title contains this string (repeatable)")
    parser.add_argument("--no-icons", action="store_true", help="Skip ICON files")
    parser.add_argument("--formats", default="",
                        help="Comma-separated engine variants to include: unity,unreal,godot,source. Omit to include all. Icons are controlled by --no-icons.")
    parser.add_argument("--latest-only", action="store_true",
                        help="Per pack, keep only the newest version of EACH engine family")
    parser.add_argument("--prune-old", action="store_true",
                        help="After a new-version download, delete older same-slot files on disk. Use --dry-run to preview.")
    parser.add_argument("--verify", action="store_true",
                        help="Check downloaded files against the checksums in manifest.json, then exit. "
                             "Needs no cookies or network. Honors --pack.")
    parser.add_argument("--workers", type=int, default=4, help="Concurrent downloads (default 4)")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be at least 1")

    root = Path(args.path)
    if args.verify:
        if not root.is_dir():
            sys.exit(f"{TAG_ERR} Path not found: {root}")
        return verify_library(root, args.pack)
    try:
        if not args.dry_run:
            root.mkdir(parents=True, exist_ok=True)
    except FileNotFoundError:
        sys.exit(f"{TAG_ERR} Path not found: {root}")
    except OSError as exc:
        sys.exit(f"{TAG_ERR} Cannot create {root}: {exc}")
    cookies_path = Path(args.cookies)
    if not cookies_path.is_absolute():
        cookies_path = Path(__file__).parent / cookies_path

    session = make_session(cookies_path)
    customer_id = detect_customer_id(session)
    print(f"{TAG_INFO} Customer id: {customer_id}")

    print(f"{TAG_INFO} Parsing library...")
    packs = fetch_library_packs(session, customer_id)
    print(f"{TAG_OK} Found {len(packs)} packs in library")

    if args.pack:
        wants = [wanted.lower() for wanted in args.pack]
        packs = [pack for pack in packs if any(wanted in pack["title"].lower() for wanted in wants)]
        print(f"{TAG_OK} Filtered to {len(packs)} packs matching {args.pack}")

    fmt_filter: Optional[set[str]] = None
    if args.formats:
        fmt_filter = {name.strip().lower() for name in args.formats.split(",") if name.strip()}

    plan_by_pack: dict[int, list] = {}  # scans finish in any order, the plan keeps library order
    total_bytes = 0
    scan_failures = 0

    def _parse_one(pack):
        try:
            remote_files = parse_pack_page(session, pack["url"], pack["title"])
            identify_families(session, remote_files, find_or_make_pack_dir(root, pack["title"], dry_run=True))
            return pack, remote_files, None
        except Exception as exc:
            return pack, None, _describe_error(exc)

    status = tqdm(total=0, position=1, leave=False, bar_format="{desc}")
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {executor.submit(_parse_one, pack): index for index, pack in enumerate(packs)}
        pbar = tqdm(as_completed(futures), total=len(futures), desc="Gathering info",
                    ascii=" ░▒▓█", bar_format=_BAR_FMT.replace("@TOTAL@", "0B"))
        for future in pbar:
            pack, remote_files, err = future.result()
            status.set_description_str(f"Just parsed: {pack['title']}")
            if err:
                scan_failures += 1
                tqdm.write(f"  {TAG_ERR} Failed to parse {pack['title']}: {err}")
                continue
            if args.latest_only:
                remote_files = filter_latest_only(remote_files)
            pack_dir = find_or_make_pack_dir(root, pack["title"], dry_run=True)
            entries = plan_by_pack.setdefault(futures[future], [])
            for remote in remote_files:
                if args.no_icons and remote.is_icon:
                    continue
                if fmt_filter is not None and not remote.is_icon and _detect_format(remote) not in fmt_filter:
                    continue
                total_bytes += _parse_size_str(remote.size_str)
                action, existing_paths = decide_action(remote, pack_dir, args.force)
                entries.append((remote, pack_dir, action, existing_paths))
            pbar.bar_format = _BAR_FMT.replace("@TOTAL@", _format_bytes(total_bytes))
    status.set_description_str("")
    status.refresh()
    status.close()
    # list of (remote, pack_dir, action, existing_paths)
    plan = [entry for index in sorted(plan_by_pack) for entry in plan_by_pack[index]]

    counts: dict[str, int] = {}
    sizes: dict[str, int] = {}
    for remote, _pack_dir, action, _existing_paths in plan:
        counts[action] = counts.get(action, 0) + 1
        sizes[action] = sizes.get(action, 0) + _parse_size_str(remote.size_str)
    to_download = [entry for entry in plan if entry[2] != "skip"]
    total_dl_bytes = sum(byte_count for action, byte_count in sizes.items() if action != "skip")

    prune_paths: list[Path] = []
    prune_new_version_paths: set[Path] = set()
    prune_bytes = 0
    if args.prune_old:
        prune_paths, prune_new_version_paths = _collect_prune_candidates(plan)
        for old_path in prune_paths:
            try:
                prune_bytes += old_path.stat().st_size
            except OSError:
                pass
    prune_count = len(prune_paths)

    print()
    plan_blocks = []
    for remote, pack_dir, action, existing_paths in plan:
        if action == "skip":
            continue
        new_name = expected_filename(remote, existing_paths)
        new_ext = Path(new_name).suffix.lower()
        shown_existing = [path for path in existing_paths if path.suffix.lower() == new_ext] if new_ext else list(existing_paths)
        label = "prune" if args.prune_old and action == "new-version" else "existing"
        plan_blocks.append([
            (f"[{action}]", remote.pack_title, new_name, str(pack_dir)),
            *(("", "", f"({label}: {path.name})", "") for path in shown_existing),
        ])
    if plan_blocks:
        _print_table(("Status", "Pack", "New file", "Destination"), plan_blocks)

    if args.prune_old:
        extras = [path for path in prune_paths if path not in prune_new_version_paths]
        if extras:
            extras_blocks = []
            for path in extras:
                try:
                    size_str = _format_bytes(path.stat().st_size)
                except OSError:
                    size_str = "?"
                extras_blocks.append([(path.parent.name, path.name, size_str)])
            print("\nPRUNE LIST:")
            _print_table(("Pack", "File", "Size"), extras_blocks)

    summary_blocks = [[(action, f"{count} ({_format_bytes(sizes.get(action, 0))})")]
                      for action, count in sorted(counts.items())]
    if args.prune_old and prune_count:
        summary_blocks.append([("prune", f"{prune_count} ({_format_bytes(prune_bytes)})")])
    summary_blocks.append([("TOTAL TO DOWNLOAD:", f"{len(to_download)} ({_format_bytes(total_dl_bytes)})")])
    print("\nSUMMARY:")
    _print_table(("Action", "Count"), summary_blocks)

    if args.dry_run:
        if scan_failures:
            print(f"{TAG_ERR} Preview incomplete: {scan_failures} pack scan(s) failed.")
        return 1 if scan_failures else 0

    manifest_path = root / "manifest.json"
    manifest = _load_manifest(manifest_path)
    failed_items: list = []
    downloaded_paths: set[Path] = set()

    if not to_download:
        if scan_failures:
            print(f"{TAG_INFO} No downloads planned from the successfully scanned packs.")
        elif plan:
            print(f"{TAG_OK} Nothing to download. Every file in your local library is already up to date.")
        else:
            print(f"{TAG_OK} Nothing to download. No files matched the current filters.")
    else:
        try:
            answer = input(
                f"\n{TAG_INFO} Download {len(to_download)} files ({_format_bytes(total_dl_bytes)})? [Y/n]: "
            ).strip().lower()
        except EOFError:
            answer = "n"
        if answer not in ("", "y", "yes"):
            print(f"{TAG_INFO} Aborted.")
            return 1 if scan_failures else 0

        progress_slots: Queue[int] = Queue()
        for position in range(1, args.workers + 1):
            progress_slots.put(position)

        def _do(item):
            remote, pack_dir, _action, _existing_paths = item
            position = progress_slots.get()
            try:
                pack_dir.mkdir(parents=True, exist_ok=True)
                _, path, sha = download_file(session, remote, pack_dir, pbar_position=position)
                return (item, path, sha, None)
            except Exception as exc:
                return (item, None, None, _describe_error(exc))
            finally:
                progress_slots.put(position)

        remaining = list(to_download)
        attempt = 0
        while remaining:
            attempt += 1
            label = "Downloading" if attempt == 1 else f"Retry {attempt - 1}: re-downloading"
            print(f"\n{TAG_INFO} {label} {len(remaining)} files with {args.workers} workers...")

            failed_items = []
            downloaded_bytes = 0
            with tqdm(total=len(remaining), desc="Files", position=0, ascii=" ░▒▓█",
                      dynamic_ncols=True, mininterval=0.2, disable=None,
                      bar_format=_BAR_FMT.replace("@TOTAL@", "0B")) as files_bar, \
                    ThreadPoolExecutor(max_workers=args.workers) as executor:
                futures = [executor.submit(_do, item) for item in remaining]
                for future in as_completed(futures):
                    item, path, sha, err = future.result()
                    files_bar.update(1)
                    remote = item[0]
                    action = item[2]
                    if err:
                        tqdm.write(f"  {TAG_ERR} {remote.base_name}: {err}")
                        failed_items.append(item)
                        continue
                    try:
                        downloaded_bytes += path.stat().st_size
                    except OSError:
                        pass
                    files_bar.bar_format = _BAR_FMT.replace("@TOTAL@", _format_bytes(downloaded_bytes))
                    key = str(path.relative_to(root))
                    downloaded_paths.add(path)
                    manifest[key] = {
                        "pack": remote.pack_title,
                        "base": remote.base_name,
                        "variant": remote.variant,
                        "version": remote.version,
                        "size": remote.size_str,
                        "sha256": sha,
                        "downloaded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "action": action,
                    }
                    _write_json_atomic(manifest_path, manifest)

            if not failed_items:
                break

            try:
                answer = input(f"\n{TAG_INFO} {len(failed_items)} download(s) failed. Retry? [Y/n]: ").strip().lower()
            except EOFError:
                answer = "n"
            if answer not in ("", "y", "yes"):
                break
            remaining = failed_items

        if failed_items:
            print(f"{TAG_ERR} {len(failed_items)} download(s) still failed after retries.")

    prune_failures = 0
    if args.prune_old and (scan_failures or failed_items):
        print(f"{TAG_INFO} Pruning skipped because the sync is incomplete. Existing files were kept.")
    elif args.prune_old:
        prune_paths_final, _ = _collect_prune_candidates(plan)
        prune_paths_final = [path for path in prune_paths_final if path not in downloaded_paths]
        if not prune_paths_final:
            print(f"{TAG_OK} No old versions to prune.")
        else:
            total = 0
            for path in prune_paths_final:
                try:
                    total += path.stat().st_size
                except OSError:
                    pass
            print(f"\n{TAG_INFO} Pruning {len(prune_paths_final)} files ({_format_bytes(total)})...")
            failures = 0
            for path in tqdm(prune_paths_final, desc="Pruning", ascii=" ░▒▓█",
                             bar_format=_BAR_FMT.replace("@TOTAL@", _format_bytes(total))):
                try:
                    send2trash(str(path))
                    manifest.pop(str(path.relative_to(root)), None)
                except OSError as exc:
                    tqdm.write(f"  {TAG_ERR} could not prune {path.name}: {exc}")
                    failures += 1
            _write_json_atomic(manifest_path, manifest)
            if failures:
                prune_failures = failures
                print(f"{TAG_ERR} {failures} prune(s) failed.")
            else:
                print(f"{TAG_OK} Pruned {len(prune_paths_final)} files.")

    if scan_failures or failed_items or prune_failures:
        print(f"{TAG_ERR} Sync incomplete: {scan_failures} pack scan(s), "
              f"{len(failed_items)} download(s), {prune_failures} prune(s) failed.")
        return 1
    print(f"{TAG_OK} Done.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (requests.RequestException, OSError, ValueError) as exc:
        print(f"{TAG_ERR} Sync failed: {_describe_error(exc)}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{TAG_INFO} Interrupted by user")
        sys.exit(130)
