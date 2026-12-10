from __future__ import annotations

import hashlib

import httpx
import pytest

from envxx import http
from envxx.errors import ChecksumError


def _no_defaults(monkeypatch):
    """Turn the built-in mirrors off for tests about the official URL."""
    monkeypatch.setenv(http.NO_MIRROR_ENV, "1")


def test_sources_use_the_builtin_mirrors(monkeypatch):
    monkeypatch.delenv(http.NO_MIRROR_ENV, raising=False)
    assert http.sources_for("https://nodejs.org/dist/index.json") == [
        http.DEFAULT_NODE_DIST + "/index.json",
        "https://nodejs.org/dist/index.json",
    ]
    url = "https://static.rust-lang.org/dist/rust-1.91.0-x86_64-unknown-linux-gnu.tar.xz"
    assert http.sources_for(url) == [
        http.DEFAULT_RUST_DIST + "/rust-1.91.0-x86_64-unknown-linux-gnu.tar.xz",
        url,
    ]


def test_sources_try_both_mirror_shapes_then_official(monkeypatch):
    monkeypatch.setenv("ENVXX_GITHUB_MIRROR", "https://m.example")
    monkeypatch.setenv("ENVXX_PBS_DIST", "")
    url = (
        "https://github.com/astral-sh/python-build-standalone/releases/download/"
        "20261201/cpython-3.11.18%2B20261201-x86_64-pc-windows-msvc-install_only.tar.gz"
    )
    assert http.sources_for(url) == [
        # rewrite form: <mirror>/<owner>/<repo>/<ref>/<file>
        (
            "https://m.example/astral-sh/python-build-standalone/20261201/"
            "cpython-3.11.18%2B20261201-x86_64-pc-windows-msvc-install_only.tar.gz"
        ),
        # prefix form: <mirror>/<owner>/<repo>/releases/download/<tag>/<file>
        (
            "https://m.example/astral-sh/python-build-standalone/releases/download/"
            "20261201/cpython-3.11.18%2B20261201-x86_64-pc-windows-msvc-install_only.tar.gz"
        ),
        url,
    ]


def test_python_build_standalone_prefers_the_mirror_that_caches_it(monkeypatch):
    url = (
        "https://github.com/astral-sh/python-build-standalone/releases/download/"
        "20261201/cpython-3.11.18%2B20261201-x86_64-pc-windows-msvc-install_only.tar.gz"
    )
    monkeypatch.delenv("ENVXX_PBS_DIST", raising=False)
    monkeypatch.delenv(http.NO_MIRROR_ENV, raising=False)
    assert http.sources_for(url)[0] == (
        http.DEFAULT_PYTHON_DIST + "/20261201/"
        "cpython-3.11.18%2B20261201-x86_64-pc-windows-msvc-install_only.tar.gz"
    )


def test_sources_accept_a_ref_override_for_the_release_name(monkeypatch):
    # git-for-windows indexes its mirror by release name, not by tag
    monkeypatch.setenv("ENVXX_GITHUB_MIRROR", "https://m.example")
    url = (
        "https://github.com/git-for-windows/git/releases/download/"
        "v2.56.1.windows.2/Git-2.56.1.2-64-bit.exe"
    )
    sources = http.sources_for(url, ref="Git for Windows v2.56.1.windows.2")
    assert sources[0] == (
        "https://m.example/git-for-windows/git/"
        "Git for Windows v2.56.1.windows.2/Git-2.56.1.2-64-bit.exe"
    )
    assert sources[-1] == url


def test_sources_can_be_turned_off_globally(monkeypatch):
    _no_defaults(monkeypatch)
    assert http.sources_for("https://nodejs.org/dist/index.json") == [
        "https://nodejs.org/dist/index.json"
    ]


def test_sources_explicit_setting_beats_the_global_off_switch(monkeypatch):
    _no_defaults(monkeypatch)
    monkeypatch.setenv("ENVXX_NODE_DIST", "https://my.example/node")
    assert http.sources_for("https://nodejs.org/dist/index.json") == [
        "https://my.example/node/index.json",
        "https://nodejs.org/dist/index.json",
    ]


def test_sources_an_empty_setting_turns_one_mirror_off(monkeypatch):
    monkeypatch.setenv("ENVXX_NODE_DIST", "")
    assert http.sources_for("https://nodejs.org/dist/index.json") == [
        "https://nodejs.org/dist/index.json"
    ]


def test_apply_mirror_returns_the_first_source(monkeypatch):
    monkeypatch.setenv("ENVXX_NODE_DIST", "https://mirror.example/node/")
    assert http.apply_mirror("https://nodejs.org/dist/index.json") == (
        "https://mirror.example/node/index.json"
    )


def test_apply_mirror_github_api(monkeypatch):
    monkeypatch.setenv("ENVXX_GITHUB_API", "https://gh-proxy.example/api.github.com")
    url = "https://api.github.com/repos/a/b/releases/latest"
    assert http.apply_mirror(url) == (
        "https://gh-proxy.example/api.github.com/repos/a/b/releases/latest"
    )


def test_apply_mirror_cc_switch_release_asset(monkeypatch):
    monkeypatch.delenv("ENVXX_CCSWITCH_MIRROR", raising=False)
    url = (
        "https://github.com/farion1231/cc-switch/releases/download/"
        "v4.0.31/CC-Switch-v4.0.31-Windows-Portable.zip"
    )
    assert http.apply_mirror(url) == (
        "https://dl.ccswitch.io/v4.0.31/CC-Switch-v4.0.31-Windows-Portable.zip"
    )


def test_cc_switch_mirror_can_be_disabled(monkeypatch):
    # an empty value drops only the CDN; the generic mirror stays in play
    monkeypatch.setenv("ENVXX_CCSWITCH_MIRROR", "")
    monkeypatch.setenv("ENVXX_GITHUB_MIRROR", "https://m.example")
    url = (
        "https://github.com/farion1231/cc-switch/releases/download/"
        "v4.0.31/CC-Switch-v4.0.31-Windows-Portable.zip"
    )
    sources = http.sources_for(url)
    assert all("dl.ccswitch.io" not in source for source in sources)
    assert sources[-1] == url


def test_apply_mirror_rust_dist(monkeypatch):
    monkeypatch.setenv("ENVXX_RUST_DIST", "https://mirror.example/rust/")
    url = "https://static.rust-lang.org/dist/rust-1.91.0-x86_64-unknown-linux-gnu.tar.xz"
    assert http.apply_mirror(url) == (
        "https://mirror.example/rust/rust-1.91.0-x86_64-unknown-linux-gnu.tar.xz"
    )



def test_sha256_file(tmp_path):
    target = tmp_path / "blob.bin"
    target.write_bytes(b"hello")
    assert http.sha256_file(target) == hashlib.sha256(b"hello").hexdigest()


def test_parse_sha256_sum():
    text = (
        "abc123  node-v22.14.0-win-x64.zip\n"
        "def456 *node-v22.14.0-linux-x64.tar.gz\n"
        "deadbeef  other.zip\n"
    )
    assert http.parse_sha256_sum(text, "node-v22.14.0-win-x64.zip") == "abc123"
    assert http.parse_sha256_sum(text, "node-v22.14.0-linux-x64.tar.gz") == "def456"
    assert http.parse_sha256_sum(text, "missing.zip") is None


def _mock_client(monkeypatch, handler):
    real_client = httpx.Client

    def factory():
        return real_client(transport=httpx.MockTransport(handler), follow_redirects=True)

    monkeypatch.setattr(http, "client", factory)


def test_download_verifies_checksum(tmp_path, monkeypatch):
    payload = b"artifact-bytes"
    digest = hashlib.sha256(payload).hexdigest()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload, headers={"content-length": str(len(payload))})

    _mock_client(monkeypatch, handler)

    dest = tmp_path / "out.bin"
    http.download("https://example.test/a", dest, expected=digest, show_progress=False)
    assert dest.read_bytes() == payload
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_rejects_bad_checksum(tmp_path, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"tampered")

    _mock_client(monkeypatch, handler)

    dest = tmp_path / "out.bin"
    with pytest.raises(ChecksumError):
        http.download("https://example.test/a", dest, expected="00", show_progress=False)
    assert not dest.exists()


def test_download_resumes_partial_file(tmp_path, monkeypatch):
    payload = b"0123456789"
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["range"] = request.headers.get("range")
        start = int(seen["range"].split("=")[1].rstrip("-")) if seen["range"] else 0
        return httpx.Response(
            206 if start else 200,
            content=payload[start:],
            headers={"content-length": str(len(payload) - start)},
        )

    _mock_client(monkeypatch, handler)

    dest = tmp_path / "out.bin"
    dest.with_name(dest.name + ".part").write_bytes(payload[:4])
    http.download("https://example.test/a", dest, show_progress=False)
    assert seen["range"] == "bytes=4-"
    assert dest.read_bytes() == payload
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_restarts_when_server_ignores_range(tmp_path, monkeypatch):
    payload = b"0123456789"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload)

    _mock_client(monkeypatch, handler)

    dest = tmp_path / "out.bin"
    dest.with_name(dest.name + ".part").write_bytes(b"stale")
    http.download("https://example.test/a", dest, show_progress=False)
    assert dest.read_bytes() == payload


def test_download_resume_disabled_drops_part(tmp_path, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert "range" not in request.headers
        return httpx.Response(200, content=b"fresh")

    _mock_client(monkeypatch, handler)

    dest = tmp_path / "out.bin"
    dest.with_name(dest.name + ".part").write_bytes(b"stale")
    http.download("https://example.test/a", dest, show_progress=False, resume=False)
    assert dest.read_bytes() == b"fresh"


def test_download_falls_back_when_mirror_lacks_the_file(tmp_path, monkeypatch):
    payload = b"from-github"
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "dl.ccswitch.io" in str(request.url):
            return httpx.Response(404)
        return httpx.Response(200, content=payload)

    _mock_client(monkeypatch, handler)
    monkeypatch.delenv("ENVXX_CCSWITCH_MIRROR", raising=False)
    # keep the chain limited to the project CDN and the official host
    monkeypatch.setenv("ENVXX_GITHUB_MIRROR", "")

    url = (
        "https://github.com/farion1231/cc-switch/releases/download/"
        "v4.0.31/CC-Switch-v4.0.31-Windows-Portable.zip"
    )
    dest = tmp_path / "cc.zip"
    http.download(url, dest, show_progress=False)
    assert dest.read_bytes() == payload
    assert seen[0].startswith("https://dl.ccswitch.io/v4.0.31/")
    assert seen[-1].startswith("https://github.com/")


class _DroppingBody(httpx.SyncByteStream):
    """Hand over one chunk, then lose the peer mid-transfer."""

    def __init__(self, first: bytes) -> None:
        self.first = first

    def __iter__(self):
        yield self.first
        raise httpx.ReadError("connection dropped")


def test_download_resumes_after_midstream_drop(tmp_path, monkeypatch):
    payload = b"0123456789"
    ranges: list[str | None] = []
    encodings: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        ranges.append(request.headers.get("range"))
        encodings.append(request.headers.get("accept-encoding"))
        start = int(ranges[-1].split("=")[1].rstrip("-")) if ranges[-1] else 0
        if start:
            return httpx.Response(
                206,
                content=payload[start:],
                headers={"content-length": str(len(payload) - start)},
            )
        return httpx.Response(
            200,
            stream=_DroppingBody(payload[:4]),
            headers={"content-length": str(len(payload))},
        )

    monkeypatch.setattr(http.time, "sleep", lambda _seconds: None)
    # small chunks so the first body's bytes reach the file before it drops:
    # iter_bytes buffers anything shorter than one chunk
    monkeypatch.setattr(http, "_CHUNK", 4)
    _mock_client(monkeypatch, handler)

    dest = tmp_path / "out.bin"
    http.download(
        "https://example.test/a",
        dest,
        expected=hashlib.sha256(payload).hexdigest(),
        show_progress=False,
    )
    assert ranges == [None, "bytes=4-"]
    assert encodings == ["identity", "identity"]
    assert dest.read_bytes() == payload
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_detects_body_shorter_than_content_length(tmp_path, monkeypatch):
    payload = b"0123456789"
    ranges: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        ranges.append(request.headers.get("range"))
        if ranges[-1]:
            start = int(ranges[-1].split("=")[1].rstrip("-"))
            return httpx.Response(
                206,
                content=payload[start:],
                headers={"content-length": str(len(payload) - start)},
            )
        # the peer closed cleanly after 4 of the 10 promised bytes
        return httpx.Response(
            200, content=payload[:4], headers={"content-length": str(len(payload))}
        )

    monkeypatch.setattr(http.time, "sleep", lambda _seconds: None)
    _mock_client(monkeypatch, handler)

    dest = tmp_path / "out.bin"
    http.download("https://example.test/a", dest, show_progress=False)
    assert ranges == [None, "bytes=4-"]
    assert dest.read_bytes() == payload


def test_download_keeps_partial_file_when_retries_run_out(tmp_path, monkeypatch):
    from envxx.errors import NetworkError

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            200,
            stream=_DroppingBody(b"1234"),
            headers={"content-length": "10"},
        )

    monkeypatch.setattr(http.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(http, "_CHUNK", 4)
    _mock_client(monkeypatch, handler)

    dest = tmp_path / "out.bin"
    with pytest.raises(NetworkError):
        http.download("https://example.test/a", dest, show_progress=False)
    assert calls["n"] == http._RETRIES
    assert not dest.exists()
    # the next run picks up from here instead of starting over
    assert dest.with_name(dest.name + ".part").read_bytes() == b"1234"


def test_download_falls_back_when_mirror_is_unreachable(tmp_path, monkeypatch):
    payload = b"from-github"
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "dl.ccswitch.io" in str(request.url):
            raise httpx.ConnectError("mirror down")
        return httpx.Response(200, content=payload)

    monkeypatch.setattr(http.time, "sleep", lambda _seconds: None)
    monkeypatch.delenv("ENVXX_CCSWITCH_MIRROR", raising=False)
    monkeypatch.setenv("ENVXX_GITHUB_MIRROR", "")
    _mock_client(monkeypatch, handler)

    url = (
        "https://github.com/farion1231/cc-switch/releases/download/"
        "v4.0.31/CC-Switch-v4.0.31-Windows-Portable.zip"
    )
    dest = tmp_path / "cc.zip"
    http.download(url, dest, show_progress=False)
    assert dest.read_bytes() == payload
    assert seen[0].startswith("https://dl.ccswitch.io/")
    assert seen[-1].startswith("https://github.com/")
    # a dead mirror costs one short attempt, not three full ones
    assert sum("dl.ccswitch.io" in seen_url for seen_url in seen) == 1


def test_get_json_missing_ok_returns_none(tmp_path, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    _mock_client(monkeypatch, handler)
    assert http.get_json("https://example.test/x", "missing", ttl=0, missing_ok=True) is None


def test_get_json_404_still_raises_by_default(tmp_path, monkeypatch):
    from envxx.errors import NetworkError

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    _mock_client(monkeypatch, handler)
    with pytest.raises(NetworkError):
        http.get_json("https://example.test/x", "missing2", ttl=0)


def test_rate_limit_error_mentions_reset_and_token(tmp_path, monkeypatch):
    import time

    from envxx.errors import NetworkError

    reset = int(time.time()) + 600

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"message": "API rate limit exceeded"},
            headers={"x-ratelimit-reset": str(reset)},
        )

    _mock_client(monkeypatch, handler)
    with pytest.raises(NetworkError) as exc:
        http.get_json("https://api.github.com/x", "rl", ttl=0)
    message = str(exc.value)
    assert "rate limit" in message
    assert "GITHUB_TOKEN" in message
    assert "min" in message


def test_get_json_uses_cache(tmp_path, monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"tag_name": "20261110"})

    _mock_client(monkeypatch, handler)
    first = http.get_json("https://example.test/index.json", "test-index")
    second = http.get_json("https://example.test/index.json", "test-index")
    assert first == second == {"tag_name": "20261110"}
    assert calls["n"] == 1



# -- segmented transfers -----------------------------------------------------
def _ranged_handler(payload: bytes, seen: list[tuple[str | None, str | None]]):
    """A server that supports Range and records every request it got."""

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("range")
        seen.append((rng, request.headers.get("accept-encoding")))
        if rng is None:
            return httpx.Response(
                200,
                content=payload,
                headers={
                    "content-length": str(len(payload)),
                    "accept-ranges": "bytes",
                },
            )
        start, end = rng.removeprefix("bytes=").split("-")
        return httpx.Response(
            206,
            content=payload[int(start) : int(end) + 1],
            headers={"content-range": f"bytes {start}-{end}/{len(payload)}"},
        )

    return handler


def test_download_uses_several_connections_when_ranges_are_supported(
    tmp_path, monkeypatch
):
    payload = bytes(range(256)) * 40000  # 10 MB, above the parallel floor
    seen: list[tuple[str | None, str | None]] = []
    _mock_client(monkeypatch, _ranged_handler(payload, seen))
    monkeypatch.setenv("ENVXX_DOWNLOAD_CONNECTIONS", "4")

    dest = tmp_path / "big.bin"
    http.download(
        "https://example.test/big",
        dest,
        expected=hashlib.sha256(payload).hexdigest(),
        show_progress=False,
    )

    assert dest.read_bytes() == payload
    ranges = [rng for rng, _ in seen if rng is not None]
    # four segments, each a distinct closed range
    assert len({rng for rng in ranges}) == 4
    assert all(rng.startswith("bytes=") and rng.count("-") == 1 for rng in ranges)
    assert not dest.with_name(dest.name + ".part").exists()
    assert not list(tmp_path.glob("big.bin.part.*"))


def test_download_stays_single_stream_without_range_support(tmp_path, monkeypatch):
    payload = b"x" * (9 * 1024 * 1024)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        assert "range" not in request.headers
        return httpx.Response(
            200, content=payload, headers={"content-length": str(len(payload))}
        )

    _mock_client(monkeypatch, handler)
    monkeypatch.setenv("ENVXX_DOWNLOAD_CONNECTIONS", "4")

    dest = tmp_path / "flat.bin"
    http.download("https://example.test/flat", dest, show_progress=False)
    assert dest.read_bytes() == payload
    assert calls["n"] == 1


def test_download_connections_one_turns_parallel_off(tmp_path, monkeypatch):
    payload = b"y" * (9 * 1024 * 1024)

    def handler(request: httpx.Request) -> httpx.Response:
        assert "range" not in request.headers
        return httpx.Response(
            200,
            content=payload,
            headers={"content-length": str(len(payload)), "accept-ranges": "bytes"},
        )

    _mock_client(monkeypatch, handler)
    monkeypatch.setenv("ENVXX_DOWNLOAD_CONNECTIONS", "1")

    dest = tmp_path / "single.bin"
    http.download("https://example.test/single", dest, show_progress=False)
    assert dest.read_bytes() == payload


def test_a_short_file_is_not_split(tmp_path, monkeypatch):
    payload = b"tiny"
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        assert "range" not in request.headers
        return httpx.Response(
            200,
            content=payload,
            headers={"content-length": str(len(payload)), "accept-ranges": "bytes"},
        )

    _mock_client(monkeypatch, handler)
    dest = tmp_path / "tiny.bin"
    http.download("https://example.test/tiny", dest, show_progress=False)
    assert dest.read_bytes() == payload
    assert calls["n"] == 1


# -- cache revalidation ------------------------------------------------------
def test_get_json_revalidates_with_a_conditional_request(tmp_path, monkeypatch):
    payload = {"tag_name": "20261201"}
    requests: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(dict(request.headers))
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, json=payload, headers={"etag": '"v1"'})

    _mock_client(monkeypatch, handler)

    first = http.get_json("https://example.test/index.json", "reval", ttl=0)
    second = http.get_json("https://example.test/index.json", "reval", ttl=0)

    assert first == second == payload
    assert "if-none-match" not in requests[0]
    assert requests[1]["if-none-match"] == '"v1"'
    # neither call re-downloaded the body
    assert len(requests) == 2


def test_a_304_keeps_the_cache_fresh(tmp_path, monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if request.headers.get("if-none-match"):
            return httpx.Response(304)
        return httpx.Response(200, json={"a": 1}, headers={"etag": '"x"'})

    _mock_client(monkeypatch, handler)

    # ttl=0 forces every call to revalidate
    http.get_json("https://example.test/j.json", "freshness", ttl=0)
    http.get_json("https://example.test/j.json", "freshness", ttl=0)
    # the 304 refreshed the mtime, so a normal ttl is served from disk now
    assert http.get_json("https://example.test/j.json", "freshness", ttl=60) == {"a": 1}
    assert calls["n"] == 2


def test_metadata_reports_not_found_after_the_whole_chain(tmp_path, monkeypatch):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(404)

    _mock_client(monkeypatch, handler)
    monkeypatch.setenv("ENVXX_NODE_DIST", "https://mirror.example/node")

    with pytest.raises(Exception) as exc:
        http.get_json("https://nodejs.org/dist/index.json", "gone", ttl=0)
    assert "not found" in str(exc.value)
    assert seen[-1] == "https://nodejs.org/dist/index.json"

    # missing_ok turns the same walk into None instead of an error
    assert http.get_json(
        "https://nodejs.org/dist/index.json", "gone", ttl=0, missing_ok=True
    ) is None


def test_metadata_skips_a_mirror_that_serves_html(tmp_path, monkeypatch):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "mirror.example" in str(request.url):
            return httpx.Response(200, text="<html>not this</html>")
        return httpx.Response(200, json={"ok": True})

    _mock_client(monkeypatch, handler)
    monkeypatch.setenv("ENVXX_NODE_DIST", "https://mirror.example/node")

    assert http.get_json("https://nodejs.org/dist/index.json", "html", ttl=0) == {
        "ok": True
    }
    assert seen[0].startswith("https://mirror.example/")
    assert seen[-1] == "https://nodejs.org/dist/index.json"


# -- checksum sidecars -------------------------------------------------------
def test_checksum_text_prefers_the_publisher_over_a_mirror(tmp_path, monkeypatch):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "mirror.example" in str(request.url):
            return httpx.Response(200, text="deadbeef  tampered")
        return httpx.Response(200, text="cafe  real")

    _mock_client(monkeypatch, handler)
    monkeypatch.setenv("ENVXX_NODE_DIST", "https://mirror.example/node")

    text = http.get_checksum_text("https://nodejs.org/dist/v22.14.0/SHASUMS256.txt")
    assert text == "cafe  real"
    assert seen == ["https://nodejs.org/dist/v22.14.0/SHASUMS256.txt"]


def test_checksum_text_falls_back_to_a_mirror_when_the_publisher_is_down(
    tmp_path, monkeypatch
):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "nodejs.org" in str(request.url):
            raise httpx.ConnectError("github is unreachable")
        return httpx.Response(200, text="cafe  real")

    _mock_client(monkeypatch, handler)
    monkeypatch.setattr(http.time, "sleep", lambda _seconds: None)
    monkeypatch.setenv("ENVXX_NODE_DIST", "https://mirror.example/node")

    text = http.get_checksum_text("https://nodejs.org/dist/v22.14.0/SHASUMS256.txt")
    assert text == "cafe  real"
    assert seen[-1].startswith("https://mirror.example/")


# -- hosts that cannot be trusted to stream the artifact ---------------------
def test_a_waf_challenge_page_is_not_treated_as_the_file(tmp_path, monkeypatch):
    """Tencent's EdgeOne answers Python's TLS fingerprint with a 567 page."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if "challenge.example" in str(request.url):
            return httpx.Response(
                567,
                text="<script>function a(){}</script>",
                headers={"content-type": "text/html; charset=UTF-8"},
            )
        return httpx.Response(200, content=b"real-bytes")

    _mock_client(monkeypatch, handler)
    monkeypatch.setenv("ENVXX_NODE_DIST", "https://challenge.example/node")

    dest = tmp_path / "node.zip"
    http.download("https://nodejs.org/dist/v22.14.0/node.zip", dest, show_progress=False)
    assert dest.read_bytes() == b"real-bytes"
    assert seen[-1] == "https://nodejs.org/dist/v22.14.0/node.zip"


def test_html_with_a_200_status_is_also_rejected(tmp_path, monkeypatch):
    """A mirror can serve a challenge page as 200; content type gives it away."""

    def handler(request: httpx.Request) -> httpx.Response:
        if "challenge.example" in str(request.url):
            return httpx.Response(
                200, text="<html>verify</html>", headers={"content-type": "text/html"}
            )
        return httpx.Response(200, content=b"real-bytes")

    _mock_client(monkeypatch, handler)
    monkeypatch.setenv("ENVXX_NODE_DIST", "https://challenge.example/node")

    dest = tmp_path / "node.zip"
    http.download("https://nodejs.org/dist/v22.14.0/node.zip", dest, show_progress=False)
    assert dest.read_bytes() == b"real-bytes"


def test_a_host_that_rejects_segmentation_falls_back_to_one_stream(
    tmp_path, monkeypatch
):
    """USTC allows one transfer per client; 4 connections get 3 x 429."""
    payload = b"z" * (9 * 1024 * 1024)
    requests: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("range")
        requests.append(rng)
        if rng is None:
            return httpx.Response(
                200,
                content=payload,
                headers={
                    "content-length": str(len(payload)),
                    "accept-ranges": "bytes",
                },
            )
        # any explicit range is refused, which is what USTC does past the first
        return httpx.Response(429, text="too many")

    _mock_client(monkeypatch, handler)
    monkeypatch.setattr(http, "_no_parallel_hosts", set())
    monkeypatch.setenv("ENVXX_DOWNLOAD_CONNECTIONS", "4")

    dest = tmp_path / "big.bin"
    http.download(
        "https://example.test/big",
        dest,
        expected=hashlib.sha256(payload).hexdigest(),
        show_progress=False,
    )
    assert dest.read_bytes() == payload
    assert "example.test" in http._no_parallel_hosts
    # the probe streamed the whole file, then the fallback re-fetched it once
    assert requests.count(None) == 2


def test_a_throttled_host_is_remembered_for_the_next_file(tmp_path, monkeypatch):
    payload = b"q" * (9 * 1024 * 1024)
    requests: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("range")
        requests.append(rng)
        if rng is None:
            return httpx.Response(
                200, content=payload,
                headers={"content-length": str(len(payload)), "accept-ranges": "bytes"},
            )
        return httpx.Response(429)

    _mock_client(monkeypatch, handler)
    monkeypatch.setattr(http, "_no_parallel_hosts", set())
    monkeypatch.setenv("ENVXX_DOWNLOAD_CONNECTIONS", "4")

    http.download("https://example.test/a", tmp_path / "a.bin", show_progress=False)
    first = len(requests)
    requests.clear()
    http.download("https://example.test/b", tmp_path / "b.bin", show_progress=False)

    # the second file went straight to a single stream: no range requests
    assert all(rng is None for rng in requests)
    assert first > len(requests)


def test_leftovers_are_cleared_even_when_the_name_contains_glob_characters(
    tmp_path, monkeypatch
):
    """'[' and ']' are legal in a file name and are glob metacharacters."""
    payload = b"h" * (9 * 1024 * 1024)

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("range")
        if rng is None:
            return httpx.Response(
                200, content=payload,
                headers={"content-length": str(len(payload)), "accept-ranges": "bytes"},
            )
        start, end = rng.removeprefix("bytes=").split("-")
        return httpx.Response(206, content=payload[int(start) : int(end) + 1])

    _mock_client(monkeypatch, handler)
    monkeypatch.setattr(http, "_no_parallel_hosts", set())

    dest = tmp_path / "weird[name].bin"
    http.download("https://example.test/a", dest, show_progress=False)
    assert dest.read_bytes() == payload
    assert sorted(p.name for p in tmp_path.iterdir()) == [dest.name]
