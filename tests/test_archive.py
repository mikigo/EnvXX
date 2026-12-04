from __future__ import annotations

import io
import os
import tarfile
import zipfile
from pathlib import Path

import pytest

from envxx.archive import extract
from envxx.errors import ArchiveError


def test_zip_strips_top_directory(tmp_path: Path):
    archive = tmp_path / "node-v22-x64.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("node-v22-x64/node.exe", b"binary")
        zf.writestr("node-v22-x64/npm.cmd", b"@echo off")

    dest = tmp_path / "out"
    extract(archive, dest, strip_top=True)

    assert (dest / "node.exe").read_bytes() == b"binary"
    assert (dest / "npm.cmd").exists()
    assert not (dest / "node-v22-x64").exists()


def test_zip_keeps_top_directory_when_disabled(tmp_path: Path):
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("top/file.txt", b"x")

    dest = tmp_path / "out"
    extract(archive, dest, strip_top=False)
    assert (dest / "top" / "file.txt").exists()


def _make_tar(path: Path, members: list[tuple[str, bytes]]) -> None:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data))


def test_tar_strips_top_directory(tmp_path: Path):
    archive = tmp_path / "python.tar.gz"
    _make_tar(
        archive,
        [
            ("python/bin/python3", b"py"),
            ("python/lib/os.py", b"os"),
        ],
    )
    dest = tmp_path / "out"
    extract(archive, dest, strip_top=True)
    assert (dest / "bin" / "python3").exists()
    assert (dest / "lib" / "os.py").exists()
    assert not (dest / "python").exists()


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_tar_symlink_preserved(tmp_path: Path):
    archive = tmp_path / "py.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        data = b"py"
        info = tarfile.TarInfo("python/bin/python3.11")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))

        link = tarfile.TarInfo("python/bin/python3")
        link.type = tarfile.SYMTYPE
        link.linkname = "python3.11"
        tar.addfile(link)

    dest = tmp_path / "out"
    extract(archive, dest, strip_top=True)
    assert (dest / "bin" / "python3").is_symlink()


def test_zip_rejects_path_escape(tmp_path: Path):
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("top/../../escape.txt", b"nope")

    with pytest.raises(ArchiveError):
        extract(archive, tmp_path / "out", strip_top=True)


def test_tar_rejects_path_escape(tmp_path: Path):
    archive = tmp_path / "evil.tar.gz"
    _make_tar(archive, [("top/../../escape.txt", b"nope")])

    with pytest.raises(ArchiveError):
        extract(archive, tmp_path / "out", strip_top=True)


def test_tar_xz_is_supported(tmp_path: Path):
    # Rust's standalone bundles are .tar.xz, which tarfile reads through lzma
    archive = tmp_path / "rust.tar.xz"
    with tarfile.open(archive, "w:xz") as tar:
        info = tarfile.TarInfo("rust/bin/rustc")
        info.size = 3
        tar.addfile(info, io.BytesIO(b"exe"))

    dest = tmp_path / "out"
    extract(archive, dest, strip_top=True)
    assert (dest / "bin" / "rustc").read_bytes() == b"exe"


def _make_component_bundle(path: Path) -> None:
    """A wrapper dir holding one directory per component, like Rust's bundle."""
    with tarfile.open(path, "w:gz") as tar:
        for name, data in [
            ("product", None),
            ("product/rustc", None),
            ("product/rustc/bin/rustc", b"compiler"),
            ("product/rustc/share/man/rustc.1", b"man"),
            ("product/cargo", None),
            ("product/cargo/bin/cargo", b"cargo"),
            ("product/rust-std-host", None),
            ("product/rust-std-host/lib/rustlib/host/lib", None),
            ("product/rust-std-host/lib/rustlib/host/lib/libstd.rlib", b"std"),
            ("product/rust-docs", None),
            ("product/rust-docs/share/doc/index.html", b"huge"),
            ("product/LICENSE-MIT", b"mit"),
        ]:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))


def test_components_merge_at_the_root_and_drop_the_rest(tmp_path: Path):
    """Rust's bundle groups files per component; each selected one lands at
    the root, unselected components and the wrapper metadata are skipped."""
    archive = tmp_path / "rust.tar.gz"
    _make_component_bundle(archive)

    dest = tmp_path / "out"
    extract(
        archive,
        dest,
        strip_top=False,
        components=("rustc", "cargo", "rust-std-host"),
    )

    assert (dest / "bin" / "rustc").read_bytes() == b"compiler"
    assert (dest / "bin" / "cargo").read_bytes() == b"cargo"
    assert (dest / "lib" / "rustlib" / "host" / "lib" / "libstd.rlib").read_bytes() == b"std"
    # the component directories themselves are gone, so the trees merged
    assert not (dest / "rustc").exists()
    assert not (dest / "product").exists()
    # an unselected component and the root metadata are not installed
    assert not (dest / "share" / "doc" / "index.html").exists()
    assert not (dest / "LICENSE-MIT").exists()
    # VSCode extensions ship as zip containers with a .vsix name
    archive = tmp_path / "Anthropic.claude-code-2.1.325@win32-x64.vsix"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("extension/package.json", b"{}")
        zf.writestr("extension/resources/native-binary/claude.exe", b"bin")

    dest = tmp_path / "out"
    extract(archive, dest, strip_top=True)
    assert (dest / "resources" / "native-binary" / "claude.exe").read_bytes() == b"bin"
    assert not (dest / "extension").exists()


def test_unsupported_format(tmp_path: Path):
    archive = tmp_path / "weird.tar.zst"
    archive.write_bytes(b"x")
    with pytest.raises(ArchiveError):
        extract(archive, tmp_path / "out")
