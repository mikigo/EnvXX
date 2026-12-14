from __future__ import annotations

import pytest

from envxx.platforms import Platform
from envxx.providers.go_provider import GoProvider
from envxx.providers.jdk_provider import JdkProvider
from envxx.providers.rust_provider import RustProvider, _components


@pytest.fixture
def win():
    return Platform("windows", "x64")


@pytest.fixture
def linux():
    return Platform("linux", "x64")


# -- go ----------------------------------------------------------------------
_GO_MANIFEST = [
    {
        "version": "go1.27.4",
        "stable": True,
        "files": [
            {"filename": "go1.27.4.windows-amd64.zip", "os": "windows",
             "arch": "amd64", "kind": "archive", "sha256": "a" * 64, "size": 79077744},
            {"filename": "go1.27.4.windows-amd64.msi", "os": "windows",
             "arch": "amd64", "kind": "installer", "sha256": "b" * 64},
            {"filename": "go1.27.4.linux-amd64.tar.gz", "os": "linux",
             "arch": "amd64", "kind": "archive", "sha256": "c" * 64},
            {"filename": "go1.27.4.darwin-arm64.tar.gz", "os": "darwin",
             "arch": "arm64", "kind": "archive", "sha256": "d" * 64},
        ],
    },
    {
        "version": "go1.26.5",
        "stable": True,
        "files": [
            {"filename": "go1.26.5.windows-amd64.zip", "os": "windows",
             "arch": "amd64", "kind": "archive", "sha256": "e" * 64},
        ],
    },
    {
        "version": "go1.28rc1",
        "stable": False,
        "files": [
            {"filename": "go1.28rc1.windows-amd64.zip", "os": "windows",
             "arch": "amd64", "kind": "archive", "sha256": "f" * 64},
        ],
    },
]


def _go(plat, monkeypatch):
    monkeypatch.setattr("envxx.http.get_json", lambda *a, **k: _GO_MANIFEST)
    return GoProvider(plat)


def test_go_versions_are_newest_first_and_hide_the_prefix(win, monkeypatch):
    versions = [info.version for info in _go(win, monkeypatch).search()]
    assert versions == ["1.28rc1", "1.27.4", "1.26.5"]


def test_go_marks_release_candidates_as_prerelease(win, monkeypatch):
    channels = {
        info.version: info.channel for info in _go(win, monkeypatch).search()
    }
    assert channels["1.27.4"] == "stable"
    assert channels["1.28rc1"] == "prerelease"


def test_go_default_version_skips_prereleases(win, monkeypatch):
    assert _go(win, monkeypatch).default_version() == "1.27.4"


def test_go_display_keeps_one_row_per_minor_line(monkeypatch):
    manifest = [
        {
            "version": version,
            "files": [
                {"filename": f"go{version}.windows-amd64.zip", "os": "windows",
                 "arch": "amd64", "kind": "archive", "sha256": "a" * 64},
            ],
        }
        for version in ("go1.27.4", "go1.27.3", "go1.27.1", "go1.26.11", "go1.26.10")
    ]
    monkeypatch.setattr("envxx.http.get_json", lambda *a, **k: manifest)

    provider = GoProvider(Platform("windows", "x64"))
    assert [info.version for info in provider.search()] == [
        "1.27.4", "1.27.3", "1.27.1", "1.26.11", "1.26.10",
    ]
    assert [info.version for info in provider.display_versions()] == [
        "1.27.4", "1.26.11",
    ]


@pytest.mark.parametrize(
    "plat,arch,filename,fmt",
    [
        ("windows", "x64", "go1.27.4.windows-amd64.zip", "zip"),
        ("linux", "x64", "go1.27.4.linux-amd64.tar.gz", "tar.gz"),
        ("macos", "arm64", "go1.27.4.darwin-arm64.tar.gz", "tar.gz"),
    ],
)
def test_go_plan_targets_the_archive_not_the_installer(plat, arch, filename, fmt):
    provider = GoProvider(Platform(plat, arch))
    provider._files = {
        "1.27.4": next(
            f
            for f in _GO_MANIFEST[0]["files"]
            if f["filename"] == filename
        )
    }
    plan = provider.plan("1.27.4")
    assert plan.asset.filename == filename
    assert plan.asset.format == fmt
    assert plan.asset.url == f"https://dl.google.com/go/{filename}"


def test_go_plan_rejects_a_version_with_no_build_for_this_platform(
    monkeypatch,
):
    from envxx.errors import VersionNotFound

    manifest = [
        {
            "version": "go1.27.4",
            # a release that exists, but only for another operating system
            "files": [
                {"filename": "go1.27.4.linux-amd64.tar.gz", "os": "linux",
                 "arch": "amd64", "kind": "archive", "sha256": "c" * 64},
            ],
        }
    ]
    monkeypatch.setattr("envxx.http.get_json", lambda *a, **k: manifest)

    provider = GoProvider(Platform("windows", "x64"))
    assert provider.search() == []
    with pytest.raises(VersionNotFound):
        provider.plan("1.27.4")


def test_go_entrypoints_use_the_bin_directory(win, linux):
    assert GoProvider(win).entrypoint_candidates("go") == ["bin/go.exe", "bin/go"]
    assert GoProvider(linux).entrypoint_candidates("go") == ["bin/go"]
    assert GoProvider(win).entrypoint_candidates("gofmt") == [
        "bin/gofmt.exe",
        "bin/gofmt",
    ]


# -- jdk ---------------------------------------------------------------------
def _jdk_row(version: str, build: int, name: str, arch: str = "x64", os_: str = "windows"):
    return {
        "release_name": f"jdk-{version}+{build}",
        "release_type": "ga",
        "version_data": {
            "openjdk_version": f"{version}+{build}-LTS",
            "semver": f"{version}+{build}.0.LTS",
            "build": build,
        },
        "binaries": [
            {
                "image_type": "jdk",
                "os": os_,
                "architecture": arch,
                "package": {
                    "name": name,
                    "link": f"https://github.com/adoptium/temurin21-binaries/releases/download/x/{name}",
                    "checksum": "e" * 64,
                    "size": 205421281,
                },
            }
        ],
    }


def _jdk(plat, monkeypatch, rows=None):
    if rows is None:
        rows = [_jdk_row("21.0.13", 9, "OpenJDK21U-jdk_x64_windows_hotspot_21.0.13_9.zip")]

    def fake_json(url, cache_key, ttl=86400, missing_ok=False):
        if "available_releases" in url:
            return {"available_lts_releases": [17, 21, 25], "most_recent_feature_release": 27}
        return rows

    monkeypatch.setattr("envxx.http.get_json", fake_json)
    return JdkProvider(plat)


def test_jdk_reports_openjdk_versions_without_the_build_suffix(win, monkeypatch):
    versions = [info.version for info in _jdk(win, monkeypatch).search()]
    assert versions == ["21.0.13"]


def test_jdk_skips_majors_below_the_floor(win, monkeypatch):
    # available_releases lists 8 and 11; a runtime that offers Java 8 is noise
    provider = _jdk(win, monkeypatch)
    assert min(provider._majors()) >= 17


def test_jdk_keeps_the_newest_build_for_one_version(win, monkeypatch):
    rows = [
        _jdk_row("21.0.13", 9, "new.zip"),
        _jdk_row("21.0.13", 8, "old.zip"),
    ]
    provider = _jdk(win, monkeypatch, rows)
    assert provider.plan("21.0.13").asset.filename == "new.zip"


def test_jdk_reads_the_version_from_semver(win, monkeypatch):
    # real payloads disagree: 27.0.1.0.2 reports openjdk_version '27.0.1.0'
    # while another 27 build reports '27+35'. semver is three-part in both.
    row = _jdk_row("27.0.1", 0, "jdk27.zip")
    row["version_data"] = {
        "openjdk_version": "27.0.1.0",
        "semver": "27.0.1+0",
        "build": 0,
    }
    provider = _jdk(win, monkeypatch, [row])
    assert [info.version for info in provider.search()] == ["27.0.1"]


def test_jdk_falls_back_to_openjdk_version_without_semver(win, monkeypatch):
    row = _jdk_row("21.0.13", 9, "jdk21.zip")
    row["version_data"] = {"openjdk_version": "21.0.13+9-LTS", "build": 9}
    provider = _jdk(win, monkeypatch, [row])
    assert [info.version for info in provider.search()] == ["21.0.13"]


def test_jdk_prefers_the_archive_over_the_installer(win, monkeypatch):
    row = _jdk_row("21.0.13", 9, "jdk.zip")
    row["binaries"][0]["installer"] = {
        "name": "jdk.msi",
        "link": "https://example.invalid/jdk.msi",
    }
    provider = _jdk(win, monkeypatch, [row])
    plan = provider.plan("21.0.13")
    assert plan.asset.filename == "jdk.zip"
    assert plan.asset.format == "zip"


def test_jdk_falls_back_to_lts_lines_when_the_probe_fails(win, monkeypatch):
    from envxx.errors import NetworkError

    def fake_json(url, cache_key, ttl=86400, missing_ok=False):
        if "available_releases" in url:
            raise NetworkError("offline")
        return [_jdk_row("21.0.13", 9, "jdk.zip")]

    monkeypatch.setattr("envxx.http.get_json", fake_json)
    provider = JdkProvider(win)
    assert provider._majors() == [21, 25]
    # both lines answer with the same row, and the duplicate collapses
    assert [info.version for info in provider.search()] == ["21.0.13"]


def test_jdk_entrypoints_are_bin_java(win, linux):
    assert JdkProvider(win).entrypoint_candidates("java") == ["bin/java.exe", "bin/java"]
    assert JdkProvider(linux).entrypoint_candidates("javac") == ["bin/javac"]


def test_jdk_needs_contents_home_on_macos():
    # the macOS build is a .app-style bundle: jdk-21.0.13+9/Contents/Home/bin/java
    mac = Platform("macos", "arm64")
    assert JdkProvider(mac).entrypoint_candidates("java") == [
        "Contents/Home/bin/java"
    ]




# -- rust --------------------------------------------------------------------
# rust-lang/rust tags stable releases as bare version numbers; the page also
# carries the odd branch tag that must not turn into an installable version
_RUST_TAGS = [
    {"name": "1.100.1"}, {"name": "1.100.0"}, {"name": "1.99.1"},
    {"name": "1.99.0"}, {"name": "1.91.0"}, {"name": "1.50.0"},
    {"name": "1.49.0"}, {"name": "1.19.0"}, {"name": "1.18.0"},
    {"name": "1.10.0"}, {"name": "1.0.0"},
    {"name": "release-0.7"}, {"name": "1.0.0-beta"}, {"name": "beta"},
]


def _rust(plat, monkeypatch):
    monkeypatch.setattr(
        "envxx.http.get_json",
        lambda url, *a, **k: _RUST_TAGS if "page=1" in url else [],
    )
    return RustProvider(plat)


def test_rust_versions_are_bare_numbers_newest_first(win, monkeypatch):
    versions = [info.version for info in _rust(win, monkeypatch).search()]
    assert versions[0] == "1.100.1"
    # branch tags and prereleases are not installable versions
    assert "release-0.7" not in versions
    assert "1.0.0-beta" not in versions
    assert "beta" not in versions


def test_rust_display_collapses_to_one_row_per_minor_line(win, monkeypatch):
    provider = _rust(win, monkeypatch)
    assert [info.version for info in provider.display_versions()][:4] == [
        "1.100.1", "1.99.1", "1.91.0", "1.50.0",
    ]


def test_rust_default_version_is_the_newest(win, monkeypatch):
    assert _rust(win, monkeypatch).default_version() == "1.100.1"


@pytest.mark.parametrize(
    "plat,arch,triple",
    [
        ("windows", "x64", "x86_64-pc-windows-gnu"),
        ("windows", "arm64", "aarch64-pc-windows-msvc"),
        ("linux", "x64", "x86_64-unknown-linux-gnu"),
        ("linux", "arm64", "aarch64-unknown-linux-gnu"),
        ("macos", "x64", "x86_64-apple-darwin"),
        ("macos", "arm64", "aarch64-apple-darwin"),
    ],
)
def test_rust_plan_targets_the_host_triple(plat, arch, triple):
    provider = RustProvider(Platform(plat, arch))
    provider._versions = []
    plan = provider.plan("1.91.0")
    parts = {asset.filename for asset in plan.all_assets()}
    # one tarball per component, all for this host, plus the host-independent
    # standard library source
    assert parts == {
        f"rustc-1.91.0-{triple}.tar.xz",
        f"cargo-1.91.0-{triple}.tar.xz",
        f"rust-std-1.91.0-{triple}.tar.xz",
        f"rustfmt-1.91.0-{triple}.tar.xz",
        f"clippy-1.91.0-{triple}.tar.xz",
        "rust-src-1.91.0.tar.xz",
    } | ({f"rust-mingw-1.91.0-{triple}.tar.xz"} if "windows-gnu" in triple else set())
    for asset in plan.all_assets():
        assert asset.url == f"https://static.rust-lang.org/dist/{asset.filename}"
        assert asset.format == "tar.xz"
        assert asset.sha256_url == f"{asset.url}.sha256"


def test_rust_plan_fetches_components_not_the_bundle():
    plan = RustProvider(Platform("windows", "x64")).plan("1.91.0")
    # the bundle is one file of ~290 MB; the components add up to ~157 MB
    assert plan.asset.filename == "rustc-1.91.0-x86_64-pc-windows-gnu.tar.xz"
    assert len(plan.all_assets()) == 7
    assert all("rust-1.91.0-" not in a.filename for a in plan.all_assets())


def test_rust_plan_merges_the_component_tree_at_the_root():
    plan = RustProvider(Platform("windows", "x64")).plan("1.91.0")
    # the bundle groups files as <bundle>/<component>/<file>; the selected
    # components are merged, so strip_top must not strip a component name
    assert plan.strip_top is False
    assert plan.components == (
        "rustc", "cargo", "rust-std-x86_64-pc-windows-gnu", "rust-mingw",
        "rustfmt-preview", "clippy-preview", "rust-src",
    )


def test_rust_installs_the_standard_library_source():
    """rust-analyzer needs lib/rustlib/src/rust to resolve std.

    The manual portable setup copies rustc-<version>-src.tar.xz (263 MB) there
    and renames the directory; upstream also publishes the same tree as the
    rust-src component (5.7 MB packed), which the extractor already folds to
    that layout. Without it rust-analyzer reports "can't load standard library
    from sysroot".
    """
    plan = RustProvider(Platform("windows", "x64")).plan("1.91.0")
    src = [a for a in plan.all_assets() if a.filename == "rust-src-1.91.0.tar.xz"]
    assert len(src) == 1
    assert "rust-src" in plan.components


def test_rust_requires_the_stdlib_source_in_an_install():
    provider = RustProvider(Platform("windows", "x64"))
    assert provider.required_layout("1.91.0") == [
        ("standard library source", ["lib/rustlib/src/rust"]),
    ]


def test_rust_linux_components_skip_rust_mingw():
    assert "rust-mingw" not in _components("x86_64-unknown-linux-gnu")
    assert "rust-mingw" in _components("x86_64-pc-windows-gnu")


def test_rust_hides_versions_that_predate_the_platform_build(win, monkeypatch):
    # 1.18.0 has a bundle for the x64 hosts, but 1.49.0 is where arm64 began,
    # so the same catalogue shows different floors per platform
    x64 = [info.version for info in _rust(win, monkeypatch).search()]
    assert "1.19.0" in x64
    assert "1.18.0" not in x64

    mac = Platform("macos", "arm64")
    monkeypatch.setattr(
        "envxx.http.get_json",
        lambda url, *a, **k: _RUST_TAGS if "page=1" in url else [],
    )
    arm = [info.version for info in RustProvider(mac).search()]
    assert "1.49.0" in arm
    assert "1.19.0" not in arm


def test_rust_plan_refuses_a_version_with_no_bundle_for_this_platform():
    from envxx.errors import VersionNotFound

    provider = RustProvider(Platform("macos", "arm64"))
    provider._versions = []
    with pytest.raises(VersionNotFound):
        provider.plan("1.19.0")


def test_rust_entrypoints_live_in_bin(win, linux):
    assert RustProvider(win).entrypoint_candidates("rustc") == [
        "bin/rustc.exe", "bin/rustc",
    ]
    assert RustProvider(linux).entrypoint_candidates("cargo") == ["bin/cargo"]


def test_rust_is_registered_as_a_runtime():
    from envxx.providers import provider_for, tool_specs

    by_name = {spec.name: spec for spec in tool_specs()}
    assert by_name["rust"].kind == "runtime"
    assert by_name["rust"].checksum == "sha256_file"
    assert isinstance(
        provider_for("rust", Platform("windows", "x64")), RustProvider
    )


def test_runtimes_recover_cached_versions_from_archive_names(win):
    from envxx.providers.node_provider import NodeProvider
    from envxx.providers.python_provider import PythonProvider

    rust = [
        f"{part}-1.100.1-x86_64-pc-windows-gnu.tar.xz"
        for part in (
            "rustc", "cargo", "rust-std", "rustfmt", "clippy", "rust-mingw",
        )
    ] + ["rust-src-1.100.1.tar.xz"]
    names = {
        "cpython-3.10.22+20261009-x86_64-pc-windows-msvc-install_only.tar.gz",
        "node-v22.14.0-win-x64.zip",
        # another platform's archive must not be offered here
        "node-v22.15.0-linux-x64.tar.gz",
        "go1.27.4.windows-amd64.zip",
        "OpenJDK21U-jdk_x64_windows_hotspot_21.0.5_9.zip",
        *rust,
    }

    assert set(PythonProvider(win).cached_plans(names)) == {"3.10.22"}
    assert set(NodeProvider(win).cached_plans(names)) == {"22.14.0"}
    assert set(GoProvider(win).cached_plans(names)) == {"1.27.4"}
    assert set(JdkProvider(win).cached_plans(names)) == {"21.0.5"}
    assert set(RustProvider(win).cached_plans(names)) == {"1.100.1"}

    # a partial Rust set is not installable offline; rust-src alone is one of
    # the parts, so the version still needs every component tarball
    partial = {
        "rustc-1.100.1-x86_64-pc-windows-gnu.tar.xz",
        "rust-src-1.100.1.tar.xz",
    }
    assert RustProvider(win).cached_plans(partial) == {}

# -- PATH directories per runtime --------------------------------------------
@pytest.mark.parametrize(
    "tool,platform,parts",
    [
        ("python", "windows", [(), ("Scripts",)]),
        ("python", "linux", [("bin",)]),
        ("node", "windows", [()]),
        ("node", "linux", [("bin",)]),
        ("go", "windows", [("bin",)]),
        ("jdk", "windows", [("bin",)]),
        ("jdk", "macos", [("Contents", "Home", "bin")]),
        ("rust", "windows", [("bin",)]),
        ("rust", "linux", [("bin",)]),
    ],
)
def test_a_runtime_declares_the_directories_that_make_it_runnable(
    tool, platform, parts, tmp_path, monkeypatch
):
    """The PATH entries come from where the entrypoints live, not a hand table.

    python on Windows needs its root (python.exe) and Scripts/ (pip);
    everywhere else bin/ holds both. macOS keeps JDK's bundle layout.
    """
    from envxx import store
    from envxx.platforms import Platform
    from envxx.providers import provider_types

    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    provider = provider_types()[tool](Platform(platform, "x64"))
    root = store.version_dir(tool, "1.2.3", kind="runtime")

    assert provider.path_directories("1.2.3") == [
        root.joinpath(*suffix) for suffix in parts
    ]
