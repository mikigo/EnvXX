from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from . import store
from .errors import ChecksumError, NetworkError

# A week, not a day: the caches are revalidated with a conditional request,
# so a stale entry costs one 304 rather than a re-download of a 20 MB index.
DEFAULT_TTL = 7 * 24 * 60 * 60
_RETRIES = 3
_TIMEOUT = httpx.Timeout(30.0, read=120.0)
# Long transfers break more often than metadata calls. A shorter idle timeout
# plus a resume-from-offset retry recovers faster than waiting two minutes on
# a dead socket, and a dropped body no longer fails the whole install.
_DOWNLOAD_TIMEOUT = httpx.Timeout(30.0, read=45.0)
# A mirror that answers DNS but never sends bytes is the common failure mode
# behind a proxy. One short attempt per mirror beats three full retries: the
# next candidate is often a working mirror, not the same dead one.
_MIRROR_TIMEOUT = httpx.Timeout(10.0, read=15.0)
_CHUNK = 1024 * 256

# Defaults point at mirrors that carry the upstream files in mainland China.
# They are only used when the matching environment variable is unset; setting
# the variable to an empty string turns that one mirror off, and
# ENVXX_NO_MIRROR=1 turns all the defaults off at once (explicit values win).
#
# Each value was picked by measuring the host with httpx, not curl. Two
# popular mirrors failed that test and are deliberately absent:
#   - mirrors.cloud.tencent.com answers Python's TLS fingerprint (httpx) with
#     a 567 WAF challenge page, so every "download" is a 988-byte script;
#   - USTC's python-build-standalone directory is a 302 to github.com and
#     carries no bytes of its own.
# USTC is still the right mirror for Temurin, git-for-windows and dbeaver,
# which it really does cache, and npmmirror is the only one serving
# python-build-standalone.
DEFAULT_GITHUB_MIRROR = "https://mirrors.ustc.edu.cn/github-release"
DEFAULT_NODE_DIST = "https://mirrors.ustc.edu.cn/node"
DEFAULT_RUST_DIST = "https://mirrors.ustc.edu.cn/rust-static/dist"
DEFAULT_PYTHON_DIST = "https://cdn.npmmirror.com/binaries/python-build-standalone"
NO_MIRROR_ENV = "ENVXX_NO_MIRROR"

# prefix -> (env var, default replacement prefix)
_PREFIX_MIRRORS = (
    ("https://nodejs.org/dist/", "ENVXX_NODE_DIST", DEFAULT_NODE_DIST),
    ("https://static.rust-lang.org/dist/", "ENVXX_RUST_DIST", DEFAULT_RUST_DIST),
)
# python-build-standalone publishes its artifacts under a dated release tag
# on github.com, so the mirror path is .../<build date>/<file>, not the
# .../<repo>/<tag>/<file> shape the generic release rewrite produces.
_PBS_RE = re.compile(
    r"^https://github\.com/astral-sh/python-build-standalone/releases/download/"
    r"(?P<build>[^/]+)/(?P<file>[^/?#]+)$"
)
# Explicit-only prefix swaps: these have no sensible default mirror.
_EXPLICIT_MIRRORS = (
    ("https://api.github.com/", "ENVXX_GITHUB_API"),
    ("https://raw.githubusercontent.com/", "ENVXX_GITHUB_RAW"),
)

# Release assets some projects republish under their own CDN. The CDN keeps
# the 'v{tag}/{filename}' tail, so a plain prefix swap is not enough and the
# env var (default value below) is the only override. An empty value turns it
# off and uses github.com directly.
_RELEASE_MIRRORS: dict[str, tuple[str, str]] = {
    "farion1231/cc-switch": ("ENVXX_CCSWITCH_MIRROR", "https://dl.ccswitch.io"),
}
_RELEASE_RE = re.compile(
    r"^https://github\.com/(?P<repo>[^/]+/[^/]+)/releases/download/"
    r"(?P<tag>[^/]+)/(?P<file>[^/?#]+)$"
)

# Below this size a parallel transfer costs more in round trips than it saves.
_PARALLEL_MIN_BYTES = 8 * 1024 * 1024
_DEFAULT_CONNECTIONS = 4


def _setting(name: str, default: str = "") -> str:
    """The value for `name`: explicit env wins, then the default, then none.

    An explicit empty string is a deliberate "off" and must not fall through
    to the default. ENVXX_NO_MIRROR suppresses defaults only.
    """
    raw = os.environ.get(name)
    if raw is not None:
        return raw.strip().rstrip("/")
    if os.environ.get(NO_MIRROR_ENV):
        return ""
    return default.rstrip("/")


def sources_for(url: str, ref: str | None = None) -> list[str]:
    """URLs to try for `url`, in order, ending with the official one.

    'ref' overrides the path segment a rewrite-style mirror uses in place of
    the git tag; git-for-windows names its release 'Git for Windows v2.56.1'
    while the tag is 'v2.56.1', and the mirror indexes by the release name.
    """
    candidates: list[str] = []

    match = _RELEASE_RE.match(url)
    if match:
        repo = match.group("repo")
        tag = match.group("tag")
        file = match.group("file")

        release_mirror = _RELEASE_MIRRORS.get(repo)
        if release_mirror:
            env_var, default = release_mirror
            base = _setting(env_var, default)
            if base:
                candidates.append(f"{base}/{tag}/{file}")

        # python-build-standalone goes to the one mirror that actually caches
        # it; the generic github mirror has no bytes for those paths
        pbs = _PBS_RE.match(url)
        if pbs:
            base = _setting("ENVXX_PBS_DIST", DEFAULT_PYTHON_DIST)
            if base:
                candidates.append(f"{base}/{pbs.group('build')}/{pbs.group('file')}")

        base = _setting("ENVXX_GITHUB_MIRROR", DEFAULT_GITHUB_MIRROR)
        if base:
            # rewrite form: <base>/<owner>/<repo>/<ref>/<file>
            candidates.append(f"{base}/{repo}/{ref or tag}/{file}")
            # prefix form: <base>/<owner>/<repo>/releases/download/<tag>/<file>
            candidates.append(f"{base}/{repo}/releases/download/{tag}/{file}")

    elif url.startswith("https://github.com/"):
        # Pages such as releases.atom: only a prefix-style proxy can serve
        # them, and the mirror simply 404s when it cannot.
        base = _setting("ENVXX_GITHUB_MIRROR", DEFAULT_GITHUB_MIRROR)
        if base:
            candidates.append(base + "/" + url[len("https://github.com/") :])

    for prefix, env_var, default in _PREFIX_MIRRORS:
        if url.startswith(prefix):
            base = _setting(env_var, default)
            if base:
                candidates.append(base + "/" + url[len(prefix) :])
            break

    for prefix, env_var in _EXPLICIT_MIRRORS:
        if url.startswith(prefix):
            replacement = os.environ.get(env_var, "").strip().rstrip("/")
            if replacement:
                candidates.append(replacement + "/" + url[len(prefix) :])
            break

    candidates.append(url)

    seen: set[str] = set()
    ordered: list[str] = []
    for candidate in candidates:
        if candidate not in seen:
            seen.add(candidate)
            ordered.append(candidate)
    return ordered


def apply_mirror(url: str, ref: str | None = None) -> str:
    """The first source to try for `url`; official when no mirror is set."""
    return sources_for(url, ref=ref)[0]


def _auth_headers(url: str) -> dict[str, str]:
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith(("https://api.github.com/", "https://github.com/")):
        return {"Authorization": f"Bearer {token}"}
    return {}


def client(timeout: httpx.Timeout | None = None) -> httpx.Client:
    return httpx.Client(
        timeout=timeout or _TIMEOUT,
        follow_redirects=True,
        headers={"User-Agent": "envxx"},
    )


def _get(
    client_: httpx.Client,
    url: str,
    method: str = "GET",
    *,
    timeout: httpx.Timeout | None = None,
    retries: int = _RETRIES,
    **kwargs: Any,
) -> httpx.Response:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            response = client_.request(
                method,
                url,
                headers={**_auth_headers(url), **(kwargs.pop("headers", None) or {})},
                timeout=timeout,
                **kwargs,
            )
            if response.status_code >= 500:
                raise httpx.HTTPStatusError(
                    f"server error {response.status_code}",
                    request=response.request,
                    response=response,
                )
            return response
        except httpx.HTTPError as exc:
            last = exc
            if attempt < retries - 1:
                time.sleep(1.0 + attempt)
    raise NetworkError(f"failed to fetch {url}: {last}")


# ---------------------------------------------------------------------------
# metadata: caches revalidate instead of re-downloading
# ---------------------------------------------------------------------------
def _cache_path(cache_key: str, suffix: str) -> Path:
    return store.cache_dir() / f"{cache_key}{suffix}"


def _read_cache(cache_key: str, suffix: str, ttl: int) -> Any | None:
    """The cached value, or None when it is missing, broken or stale."""
    path = _cache_path(cache_key, suffix)
    if not path.is_file():
        return None
    # Some filesystems stamp mtime with two-second granularity, so a file
    # written moments ago can read as newer than the clock. Clamping keeps
    # ttl=0 meaning 'always revalidate' instead of depending on timing.
    age = max(0.0, time.time() - path.stat().st_mtime)
    if age >= ttl:
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if suffix != ".json":
        return text
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _read_validators(cache_key: str) -> dict[str, str]:
    try:
        data = json.loads(_cache_path(cache_key, ".meta").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_validators(cache_key: str, headers: httpx.Headers) -> None:
    etag = headers.get("etag") or ""
    modified = headers.get("last-modified") or ""
    if not etag and not modified:
        return
    try:
        _cache_path(cache_key, ".meta").write_text(
            json.dumps({"etag": etag, "last_modified": modified}), encoding="utf-8"
        )
    except OSError:
        pass


def _write_cache(cache_key: str, suffix: str, payload: Any) -> None:
    path = _cache_path(cache_key, suffix)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    text = json.dumps(payload) if suffix == ".json" else str(payload)
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _conditional_headers(cache_key: str) -> dict[str, str]:
    validators = _read_validators(cache_key)
    headers: dict[str, str] = {}
    if validators.get("etag"):
        headers["If-None-Match"] = validators["etag"]
    if validators.get("last_modified"):
        headers["If-Modified-Since"] = validators["last_modified"]
    return headers


def _rate_limit_hint(response: httpx.Response) -> str:
    """Tell the user when the quota comes back instead of just 'rate limited'."""
    reset = response.headers.get("x-ratelimit-reset")
    if not reset or not reset.isdigit():
        return ""
    remaining = max(0, int(reset) - int(time.time()))
    minutes = (remaining + 59) // 60
    return f"; quota resets in about {minutes} min"


def _fetch_metadata(
    url: str,
    *,
    official_only: bool = False,
    missing_ok: bool = False,
    cache_key: str | None = None,
    as_json: bool = True,
) -> Any:
    """One metadata request, walking the mirror chain until one answers.

    A mirror that 404s, returns HTML where JSON was expected or never responds
    is skipped rather than retried; the official URL is always the last
    candidate, so a broken mirror cannot take a command down.
    """
    candidates = [url] if official_only else sources_for(url)
    suffix = ".json" if as_json else ".txt"
    extra = _conditional_headers(cache_key) if cache_key else {}
    cached = (
        _read_cache(cache_key, suffix, ttl=10**12) if extra and cache_key else None
    )

    last_error: Exception | None = None
    not_found = False

    with client() as http:
        for source in candidates:
            is_official = source == url
            try:
                response = _get(
                    http,
                    source,
                    timeout=None if is_official else _MIRROR_TIMEOUT,
                    retries=_RETRIES if is_official else 1,
                    headers=extra or None,
                )
            except NetworkError as exc:
                last_error = exc
                continue

            if response.status_code == 304 and cached is not None and cache_key:
                try:
                    os.utime(_cache_path(cache_key, suffix), None)
                except OSError:
                    pass
                return cached
            if response.status_code == 404:
                not_found = True
                continue
            if response.status_code in (403, 429):
                if is_official:
                    raise NetworkError(
                        f"GitHub API rate limit reached for {url}"
                        f"{_rate_limit_hint(response)}"
                        f" (set GITHUB_TOKEN for 5000 requests/hour; "
                        f"installed versions keep working offline, "
                        f"see 'envxx <tool> list')"
                    )
                # a mirror refusing us says nothing about the official host
                continue
            if response.status_code >= 400:
                last_error = NetworkError(f"HTTP {response.status_code} from {source}")
                continue

            if as_json:
                try:
                    payload = response.json()
                except ValueError:
                    # an HTML error page served with 200: not this mirror
                    last_error = NetworkError(f"no JSON in response from {source}")
                    continue
            else:
                payload = response.text

            if cache_key:
                _write_cache(cache_key, suffix, payload)
                _write_validators(cache_key, response.headers)
            return payload

    if not_found and missing_ok:
        return None
    if not_found and last_error is None:
        raise NetworkError(f"not found: {url}")
    if last_error is not None:
        raise last_error
    raise NetworkError(f"failed to fetch {url}")


def get_json(
    url: str, cache_key: str, ttl: int = DEFAULT_TTL, missing_ok: bool = False
) -> Any:
    cached = _read_cache(cache_key, ".json", ttl)
    if cached is not None:
        return cached
    return _fetch_metadata(
        url, missing_ok=missing_ok, cache_key=cache_key, as_json=True
    )


def get_text(
    url: str,
    cache_key: str | None = None,
    ttl: int = DEFAULT_TTL,
    *,
    official_only: bool = False,
) -> str:
    if cache_key:
        cached = _read_cache(cache_key, ".txt", ttl)
        if cached is not None:
            return cached
    return _fetch_metadata(
        url, official_only=official_only, cache_key=cache_key, as_json=False
    )


def get_checksum_text(url: str) -> str:
    """A digest sidecar, preferring the publisher over any mirror.

    A mirror that serves both the file and its digest can hide a tampered or
    stale build, so the official host is asked first. It is only a small text
    file, and when github.com is unreachable the mirror chain is still better
    than failing an install that could otherwise verify nothing at all.
    """
    tries = [url] + [source for source in sources_for(url) if source != url]
    last_error: Exception | None = None
    with client() as http:
        for source in tries:
            is_official = source == url
            try:
                response = _get(
                    http,
                    source,
                    timeout=None if is_official else _MIRROR_TIMEOUT,
                    retries=_RETRIES if is_official else 1,
                )
            except NetworkError as exc:
                last_error = exc
                continue
            if response.status_code == 404:
                last_error = NetworkError(f"not found: {url}")
                continue
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError:
                last_error = NetworkError(f"HTTP {response.status_code} from {source}")
                continue
            return response.text
    raise last_error or NetworkError(f"failed to fetch {url}")


def redirect_target(url: str) -> str:
    """Follow redirects with a HEAD and return the final URL.

    Some publishers expose only a stable entry point and put the version in
    the file the redirect lands on. A HEAD keeps 800 MB of installer off the
    wire just to read a version number.
    """
    last_error: Exception | None = None
    for source in sources_for(url):
        try:
            with client() as http:
                response = _get(
                    http,
                    source,
                    method="HEAD",
                    timeout=None if source == url else _MIRROR_TIMEOUT,
                    retries=_RETRIES if source == url else 1,
                )
        except NetworkError as exc:
            last_error = exc
            continue
        if response.status_code >= 400:
            last_error = NetworkError(f"HTTP {response.status_code} from {source}")
            continue
        return str(response.url)
    raise NetworkError(f"failed to fetch {url}: {last_error}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_sha256_sum(text: str, filename: str) -> str | None:
    """Look up a digests file in the '<hex>  <name>' format."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == filename:
            return parts[0].lower()
    return None


class _SourceMissing(Exception):
    """A mirror does not carry the file (HTTP 404), so try the official URL."""


class _RangeUnsupported(Exception):
    """The server ignored a Range request; fall back to one connection."""


class _Challenge(Exception):
    """A host answered with an HTML page instead of the artifact.

    Some mirrors put a WAF in front of their files that answers Python's TLS
    fingerprint (httpx) with a 567/200 challenge page and lets curl through.
    The page is well under a kilobyte, so it can never be a real artifact, and
    treating it as one would hand a script to the extractor.
    """


class _Throttled(Exception):
    """The host answered a segmented request with 429.

    USTC allows one transfer per client and rejects the rest; for it, several
    connections are slower than one. The host is remembered for the rest of
    the process so the next file goes straight to a single stream.
    """


# Hosts that refused a segmented transfer with 429. One attempt per process is
# enough: within a run, the same mirror will refuse the next file too, and
# paying five seconds of probe on every download adds up over seven Rust
# component tarballs.
_no_parallel_hosts: set[str] = set()


def _host_of(url: str) -> str:
    """The host used to remember 'no parallel here', or the URL itself.

    httpx.URL raises several unrelated types on a malformed URL; the value is
    only a cache key, so the URL standing in for it is good enough.
    """
    try:
        return httpx.URL(url).host or ""
    except (TypeError, ValueError, httpx.InvalidURL):
        return url


def _looks_like_html(response: httpx.Response) -> bool:
    content_type = (response.headers.get("content-type") or "").lower()
    return "text/html" in content_type


def connections() -> int:
    raw = os.environ.get("ENVXX_DOWNLOAD_CONNECTIONS", "")
    if not raw.strip():
        return _DEFAULT_CONNECTIONS
    try:
        return max(1, int(raw.strip()))
    except ValueError:
        return _DEFAULT_CONNECTIONS


def _segments(total: int, count: int) -> list[tuple[int, int]]:
    """Split [0, total) into `count` inclusive (start, end) ranges."""
    size = total // count
    ranges: list[tuple[int, int]] = []
    start = 0
    for index in range(count):
        end = total - 1 if index == count - 1 else start + size - 1
        ranges.append((start, end))
        start = end + 1
    return ranges


# ---------------------------------------------------------------------------
# segmented transfers: several connections, one file
# ---------------------------------------------------------------------------
def _segment_path(part: Path, index: int) -> Path:
    return part.with_name(f"{part.name}.{index}")


def _state_path(part: Path) -> Path:
    return part.with_name(f"{part.name}.json")


def _clear_segments(part: Path) -> None:
    """Drop every per-segment file and the state that describes them.

    Iterating the directory instead of globbing: the artifact name may contain
    characters glob treats as wildcards ('node-stripped?.zip'), and a pattern
    match on those would delete unrelated files or miss these entirely.
    """
    prefix = part.name + "."
    try:
        entries = list(part.parent.iterdir())
    except OSError:
        return
    for path in entries:
        if not path.name.startswith(prefix):
            continue
        tail = path.name[len(prefix) :]
        if tail.isdigit() or tail == "json":
            path.unlink(missing_ok=True)


def _merge_segments(part: Path, count: int) -> None:
    with open(part, "wb") as out:
        for index in range(count):
            with open(_segment_path(part, index), "rb") as source:
                out.writelines(iter(lambda: source.read(1024 * 1024), b""))


def _fetch_segment(
    source: str,
    part: Path,
    index: int,
    start: int,
    end: int,
    tick,
) -> None:
    """Fetch one inclusive byte range into its own file, resuming if partial."""
    segment = _segment_path(part, index)
    want = end - start + 1
    have = segment.stat().st_size if segment.is_file() else 0
    if have > want:
        segment.unlink()
        have = 0
    if have == want:
        tick(have)
        return

    last: Exception | None = None
    for attempt in range(_RETRIES):
        headers = {
            **_auth_headers(source),
            "Accept-Encoding": "identity",
            "Range": f"bytes={start + have}-{end}",
        }
        try:
            with client() as http, http.stream(
                "GET", source, headers=headers, timeout=_DOWNLOAD_TIMEOUT
            ) as response:
                if response.status_code == 404:
                    raise _SourceMissing()
                if response.status_code == 429:
                    raise _Throttled()
                if response.status_code == 200:
                    raise _RangeUnsupported()
                if _looks_like_html(response):
                    raise _Challenge()
                response.raise_for_status()
                with open(segment, "ab" if have else "wb") as out:
                    for chunk in response.iter_bytes(_CHUNK):
                        out.write(chunk)
                        tick(len(chunk))
            size = segment.stat().st_size
            if size != want:
                raise httpx.ReadError(f"segment {index}: {size} of {want} bytes")
            return
        except (_SourceMissing, _RangeUnsupported):
            raise
        except _Throttled:
            raise
        except _Challenge:
            raise
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            last = exc
            # keep whatever arrived; the next attempt resumes from there
            have = segment.stat().st_size if segment.is_file() else 0
            if have >= want:
                return
            if attempt < _RETRIES - 1:
                time.sleep(1.0 + attempt)
    raise NetworkError(f"failed to fetch {source}: {last}")


def _download_segments(
    source: str,
    part: Path,
    total: int,
    count: int,
    label: str,
    show_progress: bool,
) -> None:
    ranges = _segments(total, count)
    done = 0
    for index, (start, end) in enumerate(ranges):
        segment = _segment_path(part, index)
        if segment.is_file():
            done += min(segment.stat().st_size, end - start + 1)

    lock = threading.Lock()

    with _progress(label, total, show_progress, initial=done) as tick:
        def safe_tick(n: int) -> None:
            with lock:
                tick(n)

        try:
            with ThreadPoolExecutor(max_workers=count) as pool:
                futures = [
                    pool.submit(
                        _fetch_segment, source, part, index, start, end, safe_tick
                    )
                    for index, (start, end) in enumerate(ranges)
                ]
                for future in futures:
                    future.result()
        except (_SourceMissing, _RangeUnsupported, _Challenge):
            _clear_segments(part)
            raise
        except _Throttled:
            # the host allows one transfer at a time: this attempt fired
            # `count` requests at once, and the one that got through is not
            # worth keeping because the other ranges are now stale
            _clear_segments(part)
            raise

    _merge_segments(part, count)
    _clear_segments(part)
    if part.stat().st_size != total:
        part.unlink(missing_ok=True)
        raise httpx.ReadError(f"incomplete body: {total} bytes expected after merge")


def _resume_state(part: Path, source: str) -> dict | None:
    try:
        state = json.loads(_state_path(part).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(state, dict) or state.get("source") != source:
        return None
    return state


def _download_source(
    http: httpx.Client,
    source: str,
    part: Path,
    label: str,
    show_progress: bool,
    resume: bool,
    is_mirror: bool,
) -> None:
    """Fetch one source, choosing between one connection and several.

    The first request doubles as the probe: a 200 with a large content-length
    and Range support is dropped and re-fetched as segments, so deciding costs
    nothing extra. Anything else streams down the same response.

    A host that throttles segmented requests (429) is retried as one stream
    immediately and remembered for the rest of the process, so a mirror with
    per-client limits pays for the probe once, not once per file.
    """
    count = connections()
    host = _host_of(source)
    if host in _no_parallel_hosts:
        count = 1
    if count > 1 and resume:
        state = _resume_state(part, source)
        if state and isinstance(state.get("total"), int) and state["total"] > 0:
            try:
                _download_segments(
                    source, part, state["total"], int(state.get("connections") or count),
                    label, show_progress,
                )
                return
            except _Throttled:
                _no_parallel_hosts.add(host)
                count = 1
        elif _state_path(part).is_file():
            _clear_segments(part)

    timeout = _MIRROR_TIMEOUT if is_mirror else _DOWNLOAD_TIMEOUT
    retries = 1 if is_mirror else _RETRIES
    offset = part.stat().st_size if part.is_file() else 0

    last: Exception | None = None
    for attempt in range(retries):
        headers = {**_auth_headers(source), "Accept-Encoding": "identity"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        try:
            with http.stream(
                "GET", source, headers=headers, timeout=timeout
            ) as response:
                if response.status_code == 404:
                    raise _SourceMissing()
                if offset and response.status_code == 200:
                    offset = 0
                    part.unlink(missing_ok=True)
                if _looks_like_html(response):
                    raise _Challenge()
                response.raise_for_status()
                total = int(response.headers.get("content-length") or 0)
                if response.status_code == 206:
                    total += offset
                accepts = "bytes" in (
                    response.headers.get("accept-ranges") or ""
                ).lower()
                parallel = (
                    count > 1
                    and offset == 0
                    and response.status_code == 200
                    and accepts
                    and total >= _PARALLEL_MIN_BYTES
                    and total >= count * 2
                )
                if not parallel:
                    mode = "ab" if offset and response.status_code == 206 else "wb"
                    with _progress(
                        label, total, show_progress, initial=offset
                    ) as tick, open(part, mode) as out:
                        for chunk in response.iter_bytes(_CHUNK):
                            out.write(chunk)
                            tick(len(chunk))
            if parallel:
                # the response body is abandoned unread on purpose: every
                # segment fetches its own range instead
                break
            size = part.stat().st_size
            if total and size != total:
                raise httpx.ReadError(f"incomplete body: {size} of {total} bytes")
            return
        except _SourceMissing:
            raise
        except _Challenge:
            raise
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:
                raise NetworkError(
                    f"HTTP {exc.response.status_code} from {source}"
                ) from exc
            last = exc
        except httpx.TransportError as exc:
            last = exc
            offset = part.stat().st_size if part.is_file() else 0
        if attempt < retries - 1:
            time.sleep(1.0 + attempt)
    else:
        raise NetworkError(f"failed to fetch {source}: {last}")

    # the probe said the server can serve ranges: do it with several connections
    _state_path(part).write_text(
        json.dumps({"source": source, "total": total, "connections": count}),
        encoding="utf-8",
    )
    try:
        _download_segments(source, part, total, count, label, show_progress)
    except _Throttled:
        # this host allows one connection: redo it as a single stream instead
        # of paying a probe on the next file too
        _no_parallel_hosts.add(host)
        _download_stream(part, source, label, show_progress, timeout, retries)


def _download_stream(
    part: Path,
    source: str,
    label: str,
    show_progress: bool,
    timeout: httpx.Timeout,
    retries: int,
) -> None:
    """One connection for the whole file, resuming across retries."""
    part.unlink(missing_ok=True)
    _clear_segments(part)
    last: Exception | None = None
    offset = 0
    for attempt in range(retries):
        headers = {**_auth_headers(source), "Accept-Encoding": "identity"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        try:
            with client() as http, http.stream(
                "GET", source, headers=headers, timeout=timeout
            ) as response:
                if response.status_code == 404:
                    raise _SourceMissing()
                if _looks_like_html(response):
                    raise _Challenge()
                if offset and response.status_code == 200:
                    offset = 0
                    part.unlink(missing_ok=True)
                response.raise_for_status()
                total = int(response.headers.get("content-length") or 0)
                if response.status_code == 206:
                    total += offset
                mode = "ab" if offset and response.status_code == 206 else "wb"
                with _progress(label, total, show_progress, initial=offset) as tick, \
                        open(part, mode) as out:
                    for chunk in response.iter_bytes(_CHUNK):
                        out.write(chunk)
                        tick(len(chunk))
            size = part.stat().st_size
            if total and size != total:
                raise httpx.ReadError(f"incomplete body: {size} of {total} bytes")
            return
        except (_SourceMissing, _Challenge):
            raise
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:
                raise NetworkError(
                    f"HTTP {exc.response.status_code} from {source}"
                ) from exc
            last = exc
        except httpx.TransportError as exc:
            last = exc
            offset = part.stat().st_size if part.is_file() else 0
        if attempt < retries - 1:
            time.sleep(1.0 + attempt)
    raise NetworkError(f"failed to fetch {source}: {last}")


def download(
    url: str,
    dest: Path,
    expected: str | None = None,
    show_progress: bool = True,
    resume: bool = True,
    ref: str | None = None,
) -> Path:
    """Fetch url into dest, resuming a previous partial download when possible."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    label = dest.name
    part = dest.with_name(dest.name + ".part")
    if not resume:
        part.unlink(missing_ok=True)
        _clear_segments(part)

    sources = sources_for(url, ref=ref)
    received_here = False
    last_error: Exception | None = None

    with client() as http:
        for index, source in enumerate(sources):
            is_last = index == len(sources) - 1
            if received_here:
                # bytes from a different mirror must not be stitched onto this
                # one: the two files may be different builds of the same name
                part.unlink(missing_ok=True)
                _clear_segments(part)
            before = part.stat().st_size if part.is_file() else 0
            try:
                _download_source(
                    http, source, part, label, show_progress,
                    resume, is_mirror=source != url,
                )
            except _SourceMissing:
                if is_last:
                    raise NetworkError(f"not found: {url}") from None
                continue
            except NetworkError as exc:
                last_error = exc
                after = part.stat().st_size if part.is_file() else 0
                received_here = received_here or after > before
                if is_last:
                    raise
                continue
            except _Challenge as exc:
                # a WAF page or a rewrite mirror pointed at a web page: the
                # next candidate may still serve real bytes
                last_error = NetworkError(f"{source} answered with an HTML page")
                part.unlink(missing_ok=True)
                _clear_segments(part)
                received_here = False
                if is_last:
                    raise last_error from exc
                continue

            if expected:
                actual = sha256_file(part)
                if actual != expected.lower():
                    # a mirror serving an HTML error page or a stale build
                    # fails here; the next candidate is worth trying
                    part.unlink(missing_ok=True)
                    _clear_segments(part)
                    received_here = False
                    last_error = ChecksumError(
                        f"checksum mismatch for {dest.name}: "
                        f"expected {expected}, got {actual}"
                    )
                    if is_last:
                        raise last_error
                    continue
            part.replace(dest)
            return dest

    raise last_error or NetworkError(f"failed to fetch {url}")


class _noop_progress:
    def __enter__(self):
        return lambda _n: None

    def __exit__(self, *exc):
        return False


def _progress(label: str, total: int, enabled: bool, initial: int = 0):
    if not enabled or not os.isatty(2):
        return _noop_progress()

    from rich.console import Console
    from rich.progress import (
        BarColumn,
        DownloadColumn,
        Progress,
        TextColumn,
        TimeRemainingColumn,
        TransferSpeedColumn,
    )

    progress = Progress(
        TextColumn("[dim]{task.description}"),
        BarColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeRemainingColumn(),
        transient=True,
        console=Console(stderr=True),
    )
    progress.start()
    task = progress.add_task(label, total=total or None, completed=initial)

    class _Ticker:
        def __enter__(self_inner):
            return lambda n: progress.advance(task, n)

        def __exit__(self_inner, *exc):
            progress.stop()
            return False

    return _Ticker()
