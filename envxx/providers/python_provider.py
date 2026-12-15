from __future__ import annotations

import io
import json
import re
import zipfile
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import unquote

from ..errors import NetworkError, VersionNotFound
from .base import VersionedProvider, latest_per_line
from .spec import Asset, EntryPoint, InstallPlan, ToolSpec, VersionInfo

# Astral publishes a flat NDJSON index of every python-build-standalone
# artifact. uv reads the same file (crates/uv-python-managed/fetch-download-
# metadata.py), and it exists because the GitHub release API is a poor fit:
# each release embeds hundreds of assets across platforms, so asking for the
# full catalogue means many megabytes per page and many pages, while this is
# one 20 MB document listing all 500-odd builds with their sha256.
_INDEX = "https://releases.astral.sh/github/versions/main/v1/python-build-standalone.ndjson"

PYTHON_SPEC = ToolSpec(
    name="python",
    kind="runtime",
    versioned=True,
    summary="CPython builds from python-build-standalone",
    selector_prefixes=("python", "py"),
    entrypoints=(
        EntryPoint("python", "python"),
        # install_only archives ship pip as a module, not a launcher script
        EntryPoint("pip", "pip", kind="cmd", module="pip"),
    ),
    default_entrypoint="python",
    # 'pip install -e .' leaves envxx.exe in Scripts/ (bin/ on Unix), and a
    # user expects 'envxx python3.11 envxx' to find it without a spec entry
    script_dirs=("Scripts", "bin"),
    # the index reports a sha256 for every artifact
    checksum="api_digest",
)

# Preference order when several variants exist for one version. The stripped
# build is the same interpreter without the debug symbols: about half the
# download (25 MB against 49 MB for 3.11 on Windows), and symbols are of no
# use to a runtime whose job is to execute scripts.
_VARIANT_ORDER = (
    "install_only_stripped",
    "install_only",
    "shared+install_only_stripped",
    "shared+install_only",
)

_PRERELEASE_RE = re.compile(r"[a-z]")

# A python-build-standalone archive already in downloads/: version, build date
# and variant are all in the name, so the 20 MB index is not needed to install
# it again.
_PY_CACHE_RE = re.compile(
    r"^cpython-(?P<version>\d+\.\d+\.\d+(?:[a-z]+\d+)?)"
    r"(?:\+\d+)?-.*-"
    r"(?P<variant>install_only(?:_stripped)?|shared\+install_only(?:_stripped)?)"
    r"\.tar\.gz$"
)


def _variant_rank(variant: str) -> int:
    try:
        return _VARIANT_ORDER.index(variant)
    except ValueError:
        return len(_VARIANT_ORDER)


# -- pip launcher for the Windows archives -----------------------------------
# A console script on Windows is three parts: the PE launcher stub from
# distlib, a '#!<interpreter>' line the stub reads out of itself, and a zip
# holding __main__.py. pip vendors all of it, so the pieces are taken from
# the installed pip rather than run or downloaded.
_LAUNCHER_STUBS = ("t64.exe", "t32.exe")
_LAUNCHER_TEMPLATE = (
    "# -*- coding: utf-8 -*-\n"
    "import re\n"
    "import sys\n"
    "if __name__ == '__main__':\n"
    "    from {module} import {function}\n"
    "    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])\n"
    "    sys.exit({function}())\n"
)


def _pip_package(root: Path) -> Path | None:
    """The installed pip package directory, Windows or POSIX layout."""
    sites = [root / "Lib" / "site-packages", *root.glob("lib/python*/site-packages")]
    for site in sites:
        if (site / "pip").is_dir():
            return site / "pip"
    return None


def _pip_entry_points(root: Path) -> dict[str, str]:
    """Console script name -> 'module:function', as pip's metadata declares.

    Older wheels name 'pip._internal.cli.main:main', newer ones ':cli'; both
    spellings are read from the file rather than assumed.
    """
    pip = _pip_package(root)
    if pip is None:
        return {}
    for meta in sorted(pip.parent.glob("pip-*.dist-info/entry_points.txt")):
        try:
            text = meta.read_text(encoding="utf-8")
        except OSError:
            continue
        entries = {}
        for line in text.splitlines():
            name, sep, value = line.partition("=")
            if sep and not line.lstrip().startswith("["):
                entries[name.strip()] = value.strip()
        if entries:
            return entries
    return {}


def _distlib_stub(root: Path) -> bytes | None:
    """The console-script launcher stub pip itself vendors."""
    pip = _pip_package(root)
    if pip is None:
        return None
    for name in _LAUNCHER_STUBS:
        stub = pip / "_vendor" / "distlib" / name
        if stub.is_file():
            return stub.read_bytes()
    return None


def _launcher_body(entry_point: str) -> bytes | None:
    """__main__.py for the launcher, calling one declared entry point."""
    module, _, function = entry_point.partition(":")
    function = function.split("[")[0].strip()
    if not module.strip() or not function:
        return None
    text = _LAUNCHER_TEMPLATE.format(module=module.strip(), function=function)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("__main__.py", text.encode("utf-8"))
    return buffer.getvalue()


class PythonProvider(VersionedProvider):
    spec = PYTHON_SPEC

    def __init__(self, platform) -> None:
        super().__init__(platform)
        self._by_version: dict[str, list[tuple[int, dict]]] | None = None

    def _index(self) -> dict[str, list[tuple[int, dict]]]:
        """version -> [(variant rank, artifact)] for this platform.

        Keyed by the bare version ('3.10.22'); the build date is part of the
        artifact URL, not the key, because a version that was rebuilt twice
        is still one installable version as far as the user is concerned.
        """
        if self._by_version is not None:
            return self._by_version

        from .. import http

        text = http.get_text(_INDEX, "python-index")
        index: dict[str, list[tuple[int, dict]]] = {}

        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                # one malformed row should not discard the other 500
                continue

            version = str(row.get("version", "")).split("+", 1)[0]
            if not version:
                continue

            for artifact in row.get("artifacts") or ():
                if artifact.get("platform") != self.platform.python_triples[0]:
                    continue
                variant = str(artifact.get("variant", ""))
                if "freethreaded" in variant:
                    continue
                if artifact.get("archive_format") != "tar.gz":
                    continue
                index.setdefault(version, []).append(
                    (_variant_rank(variant), artifact)
                )

        if not index:
            raise NetworkError(
                f"no python-build-standalone builds for {self.platform.tag}"
            )
        self._by_version = index
        return index

    def _fetch_versions(self) -> list[VersionInfo]:
        result = []
        for version in self._index():
            channel = "prerelease" if _PRERELEASE_RE.search(version) else "stable"
            result.append(VersionInfo(version=version, channel=channel))
        # order is set by the base class; only the contents matter here
        return result

    def display_versions(self) -> list[VersionInfo]:
        """One row per minor line, newest first: 3.13, 3.12, 3.11, ...

        The index has every patch of every line back to 3.8, which is far more
        than a search listing can show. 'search --all' still returns them.
        """
        return latest_per_line(self.search(), depth=2)

    def plan(self, version: str) -> InstallPlan:
        candidates = self._index().get(version)
        if not candidates:
            raise VersionNotFound(
                f"python {version} has no build for {self.platform.tag}"
            )
        _, artifact = min(candidates, key=lambda item: item[0])

        url = str(artifact["url"])
        # the URL percent-encodes the '+' between version and build date
        name = unquote(url.rsplit("/", 1)[-1].split("?")[0])
        return InstallPlan(
            version=version,
            asset=Asset(
                url=url,
                filename=unquote(name),
                format="tar.gz",
                sha256=artifact.get("sha256"),
            ),
        )

    def cached_plans(self, names: Iterable[str]) -> dict[str, InstallPlan]:
        """Python archives whose version and platform are in the filename."""
        result: dict[str, InstallPlan] = {}
        ranks: dict[str, int] = {}
        triple = self.platform.python_triples[0]
        for name in names:
            match = _PY_CACHE_RE.match(name)
            if not match or f"-{triple}-" not in name:
                continue
            if "-freethreaded-" in name:
                continue
            version = match.group("version")
            rank = _variant_rank(match.group("variant"))
            # several builds of one version may be cached; keep the variant
            # plan() would have chosen
            if version in result and rank >= ranks[version]:
                continue
            build = ""
            if "+" in name:
                build = name.split("+", 1)[1].split("-", 1)[0]
            url = (
                "https://github.com/astral-sh/python-build-standalone/"
                f"releases/download/{build}/{name}"
                if build
                else ""
            )
            result[version] = InstallPlan(
                version=version,
                asset=Asset(url=url, filename=name, format="tar.gz"),
            )
            ranks[version] = rank
        return result

    def entrypoint_candidates(
        self, name: str, version: str | None = None
    ) -> list[str]:
        """Windows keeps launchers at the root; POSIX uses bin/ with pip3 naming."""
        entry = self.spec.entrypoint(name)
        if self.platform.os == "windows":
            if entry.kind == "cmd":
                return ["Scripts/pip.exe", "Scripts/pip3.exe", "Scripts/pip"]
            return ["python.exe", "python"]
        if entry.kind == "cmd":
            return ["bin/pip3", "bin/pip"]
        return ["bin/python3", "bin/python"]

    def prepare(self, version: str, staging: Path, target: Path) -> None:
        """Give Windows the pip launcher its archive leaves out.

        The Windows install_only builds ship pip as an importable module with
        an empty Scripts/, so 'python -m pip' works while a bare 'pip' does
        not: the directory is on PATH, the command is not there to be found.
        The POSIX builds carry bin/pip, so this only fills that one gap.

        The launcher is the launcher any wheel's console script would get:
        pip's own distlib stub, followed by a shebang and a zipapp that calls
        the entry point named in pip's metadata. It is written offline from
        the archive rather than by running 'pip install pip', which needs the
        interpreter to start and unpack itself again.

        The shebang names the interpreter under `target`, not `staging`: the
        stub resolves it literally, and staging is renamed away after this.
        """
        if self.platform.os != "windows":
            return
        scripts = staging / "Scripts"
        if not scripts.is_dir():
            return
        if any((scripts / name).exists() for name in ("pip.exe", "pip3.exe")):
            return
        stub = _distlib_stub(staging)
        entries = _pip_entry_points(staging)
        bodies = [body for body in map(_launcher_body, entries.values()) if body]
        if stub is None or not bodies:
            return  # no launcher material to build from; 'python -m pip' still works
        shebang = f"#!{target / 'python.exe'}\n".encode()
        # every name pip declares gets a launcher; the first one is its own
        # entry point, and a single entry point serves all the aliases
        body = bodies[0]
        for name in entries or {"pip": ""}:
            (scripts / f"{name}.exe").write_bytes(stub + shebang + body)
