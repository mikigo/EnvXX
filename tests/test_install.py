from __future__ import annotations

from envxx import store
from envxx.install import _cache_name


def test_versioned_asset_names_are_kept_verbatim():
    # python, node and claude all embed the version already
    assert _cache_name("22.14.0", "node-v22.14.0-win-x64.zip") == (
        "node-v22.14.0-win-x64.zip"
    )
    assert _cache_name("3.11.18", "cpython-3.11.18+x86_64-pc-windows-msvc-install_only.tar.gz") == (
        "cpython-3.11.18+x86_64-pc-windows-msvc-install_only.tar.gz"
    )


def test_constant_asset_names_are_qualified_per_version():
    # opencode ships the same filename for every release
    first = _cache_name("2.3.0", "opencode-windows-x64.zip")
    second = _cache_name("2.2.6", "opencode-windows-x64.zip")
    assert first != second
    assert first == "2.3.0-opencode-windows-x64.zip"


def test_cached_downloads_do_not_collide(tmp_path, monkeypatch):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    store.ensure_dirs()

    a = store.downloads_dir() / _cache_name("2.3.0", "opencode-windows-x64.zip")
    b = store.downloads_dir() / _cache_name("2.2.6", "opencode-windows-x64.zip")
    a.write_bytes(b"new")
    b.write_bytes(b"old")

    assert a.read_bytes() == b"new"
    assert b.read_bytes() == b"old"


# -- incomplete installs -----------------------------------------------------
def _fake_tarball_with(entry: str, wrapper: str = "python-3.11.18") -> bytes:
    """A .tar.gz holding one file at the wrapper directory's given path."""
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        payload = b"binary"
        info = tarfile.TarInfo(f"{wrapper}/{entry}")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


class _FakePython:
    """A python provider whose download writes a tarball we control."""

    def __init__(self, entry: str = "python.exe"):
        from envxx.platforms import Platform
        from envxx.providers.python_provider import PythonProvider

        self.inner = PythonProvider(Platform("windows", "x64"))
        self.entry = entry
        self.downloads = 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def plan(self, version):
        from envxx.providers.spec import Asset, InstallPlan

        return InstallPlan(
            version=version,
            asset=Asset(url="file:///unused", filename="fake.tar.gz", format="tar.gz"),
        )


def _install_with_fake(monkeypatch, provider, version="3.11.18"):
    from envxx import http
    from envxx.install import install

    def fake_download(url, dest, expected=None, show_progress=True, resume=True, ref=None):
        provider.downloads += 1
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_fake_tarball_with(provider.entry))
        return dest

    monkeypatch.setattr(http, "download", fake_download)
    return install(provider, version, quiet=True)


def test_install_reuses_a_cached_python_archive(tmp_path, monkeypatch):
    from envxx import http
    from envxx.install import install
    from envxx.platforms import Platform
    from envxx.providers.python_provider import PythonProvider

    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    store.ensure_dirs()
    name = (
        "cpython-3.10.22+20261009-x86_64-pc-windows-msvc-install_only.tar.gz"
    )
    (store.downloads_dir() / name).write_bytes(_fake_tarball_with("python.exe"))

    def no_network(*args, **kwargs):
        raise AssertionError("a cached install must not touch the network")

    for attribute in ("get_text", "get_json", "get_checksum_text", "download"):
        monkeypatch.setattr(http, attribute, no_network)

    provider = PythonProvider(Platform("windows", "x64"))
    target = install(provider, "3.10.22", quiet=True)

    assert (target / "python.exe").is_file()
    assert target == store.version_dir("python", "3.10.22", kind="runtime")


def test_install_replaces_a_directory_that_has_no_entrypoint(monkeypatch):
    # an interrupted install leaves the version dir behind with nothing in it;
    # trusting the directory would make the broken state permanent
    provider = _FakePython()
    root = store.version_dir("python", "3.11.18", kind="runtime")
    root.mkdir(parents=True)
    assert root.is_dir() and not (root / "python.exe").exists()

    result = _install_with_fake(monkeypatch, provider)

    assert provider.downloads == 1
    assert (result / "python.exe").is_file()


def test_install_skips_a_complete_directory(monkeypatch):
    provider = _FakePython()
    root = store.version_dir("python", "3.11.18", kind="runtime")
    root.mkdir(parents=True)
    (root / "python.exe").write_bytes(b"already here")

    result = _install_with_fake(monkeypatch, provider)

    assert provider.downloads == 0          # nothing downloaded
    assert result == root
    assert (result / "python.exe").read_bytes() == b"already here"


def test_install_replaces_a_directory_whose_entrypoint_is_missing(monkeypatch):
    # the directory looks populated but the launcher is gone
    provider = _FakePython()
    root = store.version_dir("python", "3.11.18", kind="runtime")
    (root / "Lib").mkdir(parents=True)

    result = _install_with_fake(monkeypatch, provider)

    assert provider.downloads == 1
    assert (result / "python.exe").is_file()


def test_install_replaces_a_directory_missing_a_required_layout(monkeypatch):
    # Rust's launcher works without the stdlib source, so the entrypoint
    # check alone would call a pre-rust-src toolchain complete and never
    # fetch the component rust-analyzer needs
    from envxx.errors import InstallError
    from envxx.install import _verify_entrypoints
    from envxx.platforms import Platform
    from envxx.providers.rust_provider import RustProvider

    provider = RustProvider(Platform("windows", "x64"))
    staging = store.version_dir("rust", "1.91.0", kind="runtime")
    (staging / "bin").mkdir(parents=True)
    (staging / "bin" / "rustc.exe").write_bytes(b"exe")
    (staging / "lib" / "rustlib" / "x86_64-pc-windows-gnu").mkdir(parents=True)

    import pytest

    with pytest.raises(InstallError, match="standard library source"):
        _verify_entrypoints(provider, "1.91.0", staging)

    (staging / "lib" / "rustlib" / "src" / "rust" / "library").mkdir(parents=True)
    _verify_entrypoints(provider, "1.91.0", staging)


def test_remove_version_clears_read_only_files(tmp_path, monkeypatch):
    # Windows keeps extracted archives' mode bits; rmtree used to swallow the
    # permission error and leave the directory in place
    import os

    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    root = store.version_dir("python", "3.11.18", kind="runtime")
    (root / "bin").mkdir(parents=True)
    locked = root / "bin" / "stale.dll"
    locked.write_bytes(b"x")
    os.chmod(locked, 0o444)

    store.remove_version("python", "3.11.18", kind="runtime")

    assert not root.exists()


# -- installers keep the publisher's name ------------------------------------
def test_an_installer_download_keeps_the_original_file_name(tmp_path, monkeypatch):
    from envxx import http
    from envxx.install import install
    from envxx.platforms import Platform
    from envxx.providers.git_provider import GitProvider

    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    monkeypatch.setattr(
        "envxx.http.get_json",
        lambda *a, **k: {"assets": [], "tag_name": "v2.56.1.windows.1"},
    )
    seen = {}

    def fake_download(url, dest, expected=None, show_progress=True, resume=True, ref=None):
        seen["url"] = url
        seen["ref"] = ref
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"MZ")
        return dest

    monkeypatch.setattr(http, "download", fake_download)
    monkeypatch.setattr("envxx.install.launch_installer", lambda path, quiet: False)

    path = install(GitProvider(Platform("windows", "x64")), "2.56.1.windows.1", quiet=True)

    assert path.name == "Git-2.56.1-64-bit.exe"
    # the mirror indexes this release by its display name
    assert seen["ref"] == "Git for Windows v2.56.1.windows.1"


# -- replacing a toolchain a program is still using --------------------------
def test_install_replaces_a_directory_a_program_holds_open(monkeypatch):
    """An editor's rust-analyzer keeps rustc's DLLs mapped while the user
    reinstalls the toolchain; deleting the tree fails, renaming it does not."""
    from pathlib import Path

    from envxx import http
    from envxx import install as installer
    from envxx.platforms import Platform
    from envxx.providers.rust_provider import RustProvider

    provider = RustProvider(Platform("windows", "x64"))
    root = store.version_dir("rust", "1.100.1", kind="runtime")
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "libgcc_s_seh-1.dll").write_bytes(b"dll")

    def locked(path):
        raise PermissionError("in use")

    monkeypatch.setattr(store, "_rmtree", locked)
    monkeypatch.setattr(installer, "_activate", lambda *a, **k: False)

    config = provider._host()[0]
    files = {
        f"{part}-1.100.1-{config}.tar.xz": (part, config)
        for part in ("rustc", "cargo", "rust-std", "rustfmt", "clippy", "rust-mingw")
    }
    files["rust-src-1.100.1.tar.xz"] = ("rust-src", None)

    def fake_download(url, dest, expected=None, show_progress=True, resume=True, ref=None):
        name = Path(url).name
        component, triple = files[name]
        payload = _fake_tarball_with(
            "lib/rustlib/src/rust/library" if component == "rust-src" else "bin/rustc.exe",
            # every tarball keeps the <name>-<version>-<host>/<component>/ shape
            wrapper=f"{component}-1.100.1" + (f"-{triple}" if triple else "")
            + f"/{component}",
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        return dest

    monkeypatch.setattr(http, "download", fake_download)
    # the sidecar digest is fetched from the network; this test is about the
    # directory swap, not checksums
    monkeypatch.setattr(installer, "_expected_sha256", lambda *a, **k: None)

    result = installer.install(provider, "1.100.1", quiet=True)

    assert result == root
    assert (root / "bin" / "rustc.exe").is_file()
    # the old tree is parked, not lost, until the next start sweeps it
    parked = root.parent / "1.100.1.retired"
    assert parked.is_dir()


# -- the pip launcher a Windows archive leaves out ---------------------------
def _stub_pip_tree(root):
    """Enough of a Windows python-build-standalone tree to build a launcher."""
    dist = root / "Lib" / "site-packages" / "pip-26.3.dist-info"
    dist.mkdir(parents=True)
    (dist / "entry_points.txt").write_text(
        "[console_scripts]\n"
        "pip=pip._internal.cli.main:cli\n"
        "pip3=pip._internal.cli.main:cli\n",
        encoding="utf-8",
    )
    launchers = root / "Lib" / "site-packages" / "pip" / "_vendor" / "distlib"
    launchers.mkdir(parents=True)
    (launchers / "t64.exe").write_bytes(b"MZ" + b"stub" * 32)
    (root / "Scripts").mkdir()
    (root / "python.exe").write_bytes(b"MZ")


def test_windows_python_gets_a_pip_launcher_from_the_archive(tmp_path):
    from envxx.platforms import Platform
    from envxx.providers.python_provider import PythonProvider

    staging = tmp_path / ".tmp-install"
    target = tmp_path / "runtime" / "python" / "3.11.18"
    _stub_pip_tree(staging)

    PythonProvider(Platform("windows", "x64")).prepare("3.11.18", staging, target)

    pip = staging / "Scripts" / "pip.exe"
    assert pip.is_file()
    assert (staging / "Scripts" / "pip3.exe").is_file()
    data = pip.read_bytes()
    # stub, then the shebang naming where the interpreter will finally be
    assert data.startswith(b"MZ")
    assert f"#!{target / 'python.exe'}\n".encode() in data
    # the zipapp body calls the entry point pip's metadata declared
    assert b"from pip._internal.cli.main import cli" in data


def test_pip_launcher_follows_an_older_entry_point_name(tmp_path):
    from envxx.platforms import Platform
    from envxx.providers.python_provider import PythonProvider

    staging = tmp_path / "tree"
    target = staging
    _stub_pip_tree(staging)
    (staging / "Lib" / "site-packages" / "pip-26.3.dist-info" / "entry_points.txt").write_text(
        "[console_scripts]\npip=pip._internal.cli.main:main\n", encoding="utf-8"
    )

    PythonProvider(Platform("windows", "x64")).prepare("3.11.18", staging, target)

    data = (staging / "Scripts" / "pip.exe").read_bytes()
    assert b"from pip._internal.cli.main import main" in data
    # a catalogue that only names 'pip' still gets just that one launcher
    assert not (staging / "Scripts" / "pip3.exe").exists()


def test_a_linux_python_keeps_the_launcher_its_archive_ships(tmp_path):
    from envxx.platforms import Platform
    from envxx.providers.python_provider import PythonProvider

    staging = tmp_path / "tree"
    _stub_pip_tree(staging)

    PythonProvider(Platform("linux", "x64")).prepare("3.11.18", staging, staging)

    # no Scripts/ content to write on POSIX; bin/pip arrives in the archive
    assert list((staging / "Scripts").iterdir()) == []


def test_a_launcher_already_present_is_left_alone(tmp_path):
    from envxx.platforms import Platform
    from envxx.providers.python_provider import PythonProvider

    staging = tmp_path / "tree"
    _stub_pip_tree(staging)
    existing = staging / "Scripts" / "pip.exe"
    existing.write_bytes(b"from a newer python")

    PythonProvider(Platform("windows", "x64")).prepare("3.11.18", staging, staging)

    assert existing.read_bytes() == b"from a newer python"


def test_install_repairs_a_version_directory_missing_the_launcher(monkeypatch):
    """Re-running install fills in what a provider adds on top of the archive.

    A directory whose entrypoint is present was installed before the launcher
    step existed; the completeness check has to stay true for it, and the
    provider gets another chance to finish the job.
    """
    from envxx import install as installer
    from envxx.platforms import Platform
    from envxx.providers.python_provider import PythonProvider

    root = store.version_dir("python", "3.11.18", kind="runtime")
    _stub_pip_tree(root)
    monkeypatch.setattr(installer, "_activate", lambda *a, **k: False)

    installer.install(PythonProvider(Platform("windows", "x64")), "3.11.18", quiet=True)

    assert (root / "Scripts" / "pip.exe").is_file()


def test_an_implicit_run_does_not_put_the_version_on_path(monkeypatch):
    """A script that needs 3.11 downloads it; running it is not a request to
    make 3.11 the machine-wide default."""
    from envxx import cli
    from envxx import install as installer
    from envxx.platforms import Platform
    from envxx.providers.python_provider import PythonProvider

    provider = PythonProvider(Platform("windows", "x64"))
    provider._versions = []
    monkeypatch.setattr(installer, "cached_versions", lambda p: [])
    monkeypatch.setattr(provider, "resolve", lambda query: "3.11.18")
    seen = {}
    monkeypatch.setattr(
        installer,
        "install",
        lambda p, v, *, quiet=False, update=False, activate=True:
            seen.update(activate=activate) or store.version_dir("python", v, kind="runtime"),
    )
    monkeypatch.setattr("envxx.cli._confirm_activation", lambda *a: None)

    assert cli._ensure_installed(provider, "3.11") == ("3.11.18", True)
    assert seen["activate"] is False
