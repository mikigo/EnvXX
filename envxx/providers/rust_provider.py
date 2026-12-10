from __future__ import annotations

import re
from collections.abc import Iterable

from ..errors import NetworkError, VersionNotFound
from ..versions import version_key
from .base import VersionedProvider, latest_per_line
from .spec import Asset, EntryPoint, InstallPlan, ToolSpec, VersionInfo

# The standalone (non-rustup) installers documented at
# https://forge.rust-lang.org/infra/other-installation-methods.html#standalone
# are plain tarballs per host triple. They are a bundle of the same components
# rustup installs, grouped as <bundle>/<component>/<file>.
_DIST = "https://static.rust-lang.org/dist"

# rust-lang/rust tags every release as a bare version number ('1.91.0'), so
# unlike the crate tags of a Cargo project this listing is usable as a
# catalogue. Two small pages cover the whole stable history.
_TAGS = "https://api.github.com/repos/rust-lang/rust/tags"
_PAGE = 100
_TAG_RE = re.compile(r"^(?P<version>\d+\.\d+\.\d+)$")

RUST_SPEC = ToolSpec(
    name="rust",
    kind="runtime",
    versioned=True,
    summary="Rust toolchain (rustc, cargo) from static.rust-lang.org",
    selector_prefixes=("rust", "rustc"),
    entrypoints=(
        EntryPoint("rustc", "bin/rustc"),
        EntryPoint("cargo", "bin/cargo"),
        EntryPoint("rustdoc", "bin/rustdoc"),
        EntryPoint("rustfmt", "bin/rustfmt"),
        EntryPoint("cargo-fmt", "bin/cargo-fmt"),
        EntryPoint("clippy-driver", "bin/clippy-driver"),
        EntryPoint("cargo-clippy", "bin/cargo-clippy"),
    ),
    default_entrypoint="rustc",
    # static.rust-lang.org publishes a '<hex>  <name>' sidecar next to every
    # tarball, so the digest is fetched along with the asset
    checksum="sha256_file",
    # a hundred-odd line listing is unreadable; 'search --all' has the rest
    search_limit=10,
)

# host os/arch -> (host triple, first version published as .tar.xz).
#
# x64 Windows uses the GNU triple on purpose: its bundle carries rust-mingw,
# so rustc and cargo link without a Visual Studio installation, which is the
# only way a downloaded directory can stand on its own the way envxx promises.
# There is no GNU build for Windows arm64, so that platform takes MSVC and
# needs the Visual Studio C++ tools to link, like rustup's default.
#
# The floors are where the xz bundle starts: 1.19.0 for every x64 host and
# aarch64 Linux, 1.49.0 for the arm64 macOS and Windows hosts, which did not
# exist before that release.
_HOSTS: dict[tuple[str, str], tuple[str, tuple[int, ...]]] = {
    ("windows", "x64"): ("x86_64-pc-windows-gnu", (1, 19)),
    ("windows", "arm64"): ("aarch64-pc-windows-msvc", (1, 49)),
    ("linux", "x64"): ("x86_64-unknown-linux-gnu", (1, 19)),
    ("linux", "arm64"): ("aarch64-unknown-linux-gnu", (1, 19)),
    ("macos", "x64"): ("x86_64-apple-darwin", (1, 19)),
    ("macos", "arm64"): ("aarch64-apple-darwin", (1, 49)),
}

# The components worth carrying. rust-docs is ~600 MB, and the llvm tooling
# plus rust-analyzer add ~280 MB; none of it is needed to compile, and a
# runtime that unpacks a gigabyte to run 'rustc --version' would be absurd.
# rustc carries rustdoc, and cargo carries the shell completion, so the entry
# points come from three components plus the two linters.
_FORMATTERS = ("rustfmt-preview", "clippy-preview")


def _components(triple: str) -> tuple[str, ...]:
    """Component directories to merge, in the order rust's installer uses.

    rust-std is named after the target the build compiles for, which is the
    host itself here. rust-mingw only exists on the Windows GNU hosts and
    holds the linker rustc calls, so leaving it out would produce a toolchain
    that cannot produce an executable.
    """
    names = ["rustc", "cargo", f"rust-std-{triple}"]
    if triple.endswith("pc-windows-gnu"):
        names.append("rust-mingw")
    names.extend(_FORMATTERS)
    return tuple(names)


# Component name (as the directory inside the tarball) -> the name it is
# published under. Most are their own file; the two previews drop the suffix.
def _tar_names(triple: str) -> tuple[tuple[str, str], ...]:
    """(file prefix, component directory) for each tarball to fetch."""
    names = [("rustc", "rustc"), ("cargo", "cargo"), ("rust-std", f"rust-std-{triple}")]
    if triple.endswith("pc-windows-gnu"):
        names.append(("rust-mingw", "rust-mingw"))
    names.append(("rustfmt", "rustfmt-preview"))
    names.append(("clippy", "clippy-preview"))
    return tuple(names)


class RustProvider(VersionedProvider):
    """The official portable Rust toolchain, without rustup."""

    spec = RUST_SPEC

    def _host(self) -> tuple[str, tuple[int, ...]]:
        return _HOSTS[(self.platform.os, self.platform.arch)]

    # -- catalogue -------------------------------------------------------
    def _fetch_versions(self) -> list[VersionInfo]:
        from .. import http

        _, floor = self._host()
        versions: list[str] = []
        page = 1
        while True:
            batch = http.get_json(
                f"{_TAGS}?per_page={_PAGE}&page={page}", f"rust-tags-{page}"
            )
            if not isinstance(batch, list):
                raise NetworkError("unexpected rust tags payload")

            for tag in batch:
                match = _TAG_RE.match(str(tag.get("name", "")))
                if match:
                    versions.append(match.group("version"))

            if len(batch) < _PAGE:
                break
            page += 1

        # A version below the floor has no bundle for this platform, and
        # offering one would only turn into a 404 after the download starts.
        return [
            VersionInfo(version=version)
            for version in versions
            if version_key(version) >= floor
        ]

    def display_versions(self) -> list[VersionInfo]:
        """One row per minor line, newest first: 1.91, 1.90, ....

        Rust ships a patch release per line once a point release lands; the
        listing would otherwise be 140 rows of mostly 1.x.0.
        """
        return latest_per_line(self.search(), depth=2)

    # -- install ---------------------------------------------------------
    def _check_floor(self, version: str) -> str:
        triple, floor = self._host()
        if version_key(version) < floor:
            raise VersionNotFound(
                f"rust {version} predates the standalone builds for "
                f"{self.platform.tag} (first is {'.'.join(map(str, floor))})"
            )
        return triple

    def plan(self, version: str) -> InstallPlan:
        """One tarball per component rather than the whole bundle.

        The bundle is ~290 MB and carries rust-docs and the llvm tooling that
        this tool does not install; the components it does install add up to
        ~151 MB, and they are fetched over several connections besides.
        Each component tarball has the same <name>-<version>-<host>/<component>/
        layout as the bundle, so the extractor merges them the same way.
        """
        triple = self._check_floor(version)
        stem = f"{{name}}-{version}-{triple}.tar.xz"
        assets = tuple(
            Asset(
                url=f"{_DIST}/{stem.format(name=name)}",
                filename=stem.format(name=name),
                format="tar.xz",
                # every component publishes its own digest beside the tarball
                sha256_url=f"{_DIST}/{stem.format(name=name)}.sha256",
            )
            for name, _ in _tar_names(triple)
        )
        return InstallPlan(
            version=version,
            asset=assets[0],
            assets=assets,
            components=_components(triple),
            strip_top=False,
        )

    def cached_plans(self, names: Iterable[str]) -> dict[str, InstallPlan]:
        """A component set is only reusable when every part is already here.

        The bundle is one archive, but install fetches six component tarballs;
        a cache holding only rustc cannot produce a working toolchain, so the
        version is offered only when all of them are present.
        """
        triple, _ = self._host()
        available = set(names)
        versions: set[str] = set()
        pattern = re.compile(
            r"(?:rustc|cargo|rust-std|rustfmt|clippy|rust-mingw)-"
            r"(?P<version>\d+\.\d+\.\d+)-" + re.escape(triple) + r"\.tar\.xz"
        )
        for name in available:
            match = pattern.fullmatch(name)
            if match:
                versions.add(match.group("version"))

        result: dict[str, InstallPlan] = {}
        for version in versions:
            try:
                plan = self.plan(version)
            except VersionNotFound:
                # a cache copied from an older host can predate this platform's
                # first build; it is simply not installable here
                continue
            needed = {asset.filename for asset in plan.all_assets()}
            if needed <= available:
                result[version] = plan
        return result
