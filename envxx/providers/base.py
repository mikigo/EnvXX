from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Iterable
from pathlib import Path

from ..platforms import Platform
from ..versions import best_match, version_key
from .spec import EntryPoint, InstallPlan, ToolSpec, VersionInfo

# A console script name as package tooling writes it: 'envxx', 'pip-compile'.
# No separators, and the first character cannot be a dot, so '..' cannot be
# spelled to walk out of the version directory.
_SCRIPT_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")


def newest_first(infos: list[VersionInfo]) -> list[VersionInfo]:
    """Sort a catalogue newest-first, the order every listing uses."""
    return sorted(infos, key=lambda info: version_key(info.version), reverse=True)


def latest_per_line(infos: list[VersionInfo], depth: int = 2) -> list[VersionInfo]:
    """Keep the highest version of each line, newest first.

    'depth' is how many leading components define a line: 1 collapses node to
    20, 22, 24; 2 collapses go to 1.26, 1.27. Input order does not matter.
    """
    best: dict[tuple[int, ...], VersionInfo] = {}
    for info in infos:
        line = version_key(info.version)[:depth]
        current = best.get(line)
        if current is None or version_key(info.version) > version_key(current.version):
            best[line] = info
    return newest_first(list(best.values()))


class Provider(ABC):
    spec: ToolSpec

    def __init__(self, platform: Platform) -> None:
        self.platform = platform
        self._versions: list[VersionInfo] | None = None

    # -- remote catalogue ------------------------------------------------
    @abstractmethod
    def _fetch_versions(self) -> list[VersionInfo]:
        """Versions available for the current platform; order is ours to set."""

    def search(self) -> list[VersionInfo]:
        """The whole catalogue, newest first.

        Sorting happens once, here, so a provider only has to return the
        versions it found and every listing in the CLI agrees on direction.
        """
        if self._versions is None:
            self._versions = newest_first(self._fetch_versions())
        return self._versions

    def display_versions(self) -> list[VersionInfo]:
        """Rows for 'envxx <tool> search'. Defaults to the full catalogue."""
        return self.search()

    def search_all(self) -> list[VersionInfo]:
        """Rows for 'envxx <tool> search --all'.

        display_versions may collapse a catalogue to one row per line; --all
        is the escape hatch that asks for every version again. Providers that
        never collapse inherit this unchanged.
        """
        return self.search()

    # -- install planning ------------------------------------------------
    @abstractmethod
    def plan(self, version: str) -> InstallPlan:
        """Asset + install details for an exact version."""

    def cached_plans(self, names: Iterable[str]) -> dict[str, InstallPlan]:
        """Install plans recoverable from downloads/ names, keyed by version.

        A download already on disk makes the remote catalogue unnecessary: the
        filename carries the version and the platform, so an install can go
        straight from the archive. Providers that can prove a file belongs to
        this platform override this and return a plan only when every part the
        plan needs is present. The default returns nothing, so tools whose
        names cannot be trusted keep resolving remotely.
        """
        return {}

    # -- entrypoints -----------------------------------------------------
    def entrypoint_candidates(self, name: str, version: str | None = None) -> list[str]:
        """Relative paths to try inside a version dir, first existing wins.

        Vendors that put the version in the binary name ('MobaXterm_Personal_
        26.6.exe') write '{version}' into the spec; it is filled in once the
        caller knows which version it is looking at.
        """
        entry = self.spec.entrypoint(name)
        relpath = entry.relpath
        if version is not None:
            relpath = relpath.replace("{version}", version)
        if self.platform.os == "windows":
            if entry.kind == "cmd":
                return [relpath + ".cmd", relpath + ".exe", relpath]
            return [relpath + self.platform.exe_suffix, relpath]
        return [relpath]

    def entrypoint_path(self, version: str, name: str | None = None) -> Path:
        """Where an entry point lives inside a version directory."""
        from .. import store

        entry: EntryPoint = self.spec.entrypoint(name)
        root = store.version_dir(
            self.spec.name, version, kind=self.spec.kind
        )
        candidates = self.entrypoint_candidates(entry.name, version)
        for relpath in candidates:
            path = root / relpath
            if path.exists():
                return path
        return root / candidates[0]

    def script_path(self, version: str, name: str) -> Path | None:
        """A console script that pip (or a package manager) left in the version dir.

        'envxx python3.11 envxx' after 'envxx python3.11 pip install -e .' is
        the main case: the script exists but the spec cannot list every package
        that might be installed into the runtime, so it is discovered by name.
        A plain name only -- no path separators, so it cannot climb out of
        the version directory.
        """
        if not self.spec.script_dirs or not _SCRIPT_NAME_RE.match(name):
            return None
        from .. import store

        root = store.version_dir(
            self.spec.name, version, kind=self.spec.kind
        )
        for sub in self.spec.script_dirs:
            for suffix in self.platform.script_suffixes:
                path = root / sub / (name + suffix)
                if path.is_file():
                    return path
        return None

    def path_directories(self, version: str) -> list[Path]:
        """The directories on PATH that make this version's commands resolvable.

        Derived from where the declared entrypoints live, so each provider
        does not restate what its archive already says: python gets its root
        and Scripts/ (or bin/), node its root, go and rust bin/, and the macOS
        JDK its Contents/Home/bin. The parent directory is used even when the
        launcher itself is absent: pip creates Scripts/ later, and the PATH
        entry is harmless until it exists.
        """
        from .. import store

        root = store.version_dir(self.spec.name, version, kind=self.spec.kind)
        directories: list[Path] = []
        seen: set[Path] = set()
        for entry in self.spec.entrypoints:
            for relpath in self.entrypoint_candidates(entry.name, version):
                directory = (root / relpath).parent
                if directory in seen:
                    continue
                seen.add(directory)
                directories.append(directory)
        return directories

    def module_fallback(self, name: str | None = None) -> tuple[str, str] | None:
        """(launcher entrypoint, module) to use when no launcher file exists.

        python-build-standalone ships pip only as an importable module, so
        'pip' is served by '<python> -m pip'.
        """
        entry = self.spec.entrypoint(name)
        if not entry.module:
            return None
        return self.spec.default_entrypoint, entry.module

    # -- install verification --------------------------------------------
    def required_layout(self, version: str) -> list[tuple[str, list[str]]]:
        """(description, candidate paths) a complete install must contain.

        The entrypoint check alone misses content that is optional to the
        command line but expected by tooling: Rust's standard library source
        under lib/rustlib/src is what rust-analyzer reads, and a toolchain
        unpacked before that component was installed would otherwise stay
        incomplete forever. A candidate list works like entrypoints': the
        first path that exists satisfies the requirement, which covers the
        layouts an upstream renamed between releases.
        """
        return []

    def prepare(self, version: str, staging: Path, target: Path) -> None:
        """Finish the install inside `staging` before it is moved to `target`.

        Runs in the staging directory, so a failure here leaves no half-made
        version behind. `target` is passed for files that must name their
        final location (a launcher's interpreter path, for instance), since
        staging is renamed away. The default does nothing; providers use it
        for work the upstream archive cannot express.
        """

    # -- execution -------------------------------------------------------
    def augment_args(self, version: str, args: list[str]) -> list[str]:
        """Adjust the argv handed to the launcher before it runs.

        Tools that need a companion resource (dufs and its UI assets) inject
        the flag here, so 'envxx dufs' works without the user spelling it out.
        """
        return args

    # -- version selection -----------------------------------------------
    def available_versions(self) -> list[str]:
        return [info.version for info in self.search()]

    def default_version(self) -> str:
        """Highest stable version, or highest of anything if only prereleases exist.

        Picks by comparison rather than by taking the first row, so the
        catalogue's order cannot change what 'install' with no version gets.
        """
        infos = self.search()
        if not infos:
            from ..errors import VersionNotFound

            raise VersionNotFound(
                f"no {self.spec.name} versions available for {self.platform.tag}"
            )
        stable = [info.version for info in infos if info.channel != "prerelease"]
        return max(stable or self.available_versions(), key=version_key)

    def resolve(self, query: str | None) -> str:
        if not query:
            return self.default_version()

        infos = self.search()
        stable = [info.version for info in infos if info.channel != "prerelease"]
        # explicit prerelease queries (3.16.0a2) still get a chance
        has_suffix = any(ch.isalpha() for ch in query)
        pools = (
            [stable, self.available_versions()]
            if not has_suffix
            else [self.available_versions()]
        )

        for pool in pools:
            match = best_match(pool, query)
            if match is not None:
                return match

        from ..errors import VersionNotFound

        raise VersionNotFound(
            f"{self.spec.name} {query} is not available for {self.platform.tag}"
        )


class VersionedProvider(Provider):
    """Runtime with many side-by-side versions (python, node, go, jdk)."""


class AppProvider(Provider):
    """Single-version or channel-based application (reserved for later tools)."""

    def channels(self) -> list[VersionInfo]:
        return self.search()
