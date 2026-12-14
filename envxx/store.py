from __future__ import annotations

import errno
import os
import shutil
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .errors import LockTimeout

HOME_ENV = "ENVXX_HOME"
# Name of the store directory under the user's home. There is one store per
# machine; ENVXX_HOME relocates it for a CI job or a test sandbox.
STORE_DIR = ".envxx"

# A directory whose files Windows will not let go of is moved aside instead of
# deleted. A process can hold a handle to an open file there -- an editor's
# rust-analyzer has libgcc_s_seh-1.dll and rustc_driver-*.dll mapped from the
# toolchain it was started with -- which blocks unlink but not rename. The
# renamed directory keeps working for that process, and the next start
# removes it once the handle is gone.
RETIRED_SUFFIX = ".retired"


def global_home() -> Path:
    """The one store, overridable per invocation.

    ENVXX_HOME covers two different needs: relocating the store somewhere
    else, and giving a test or a CI job its own sandbox. Both mean "this is
    the store for this process", so both are answered here.
    """
    override = os.environ.get(HOME_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / STORE_DIR


def display_path(path: Path) -> str:
    """Render a store path in terms the reader can map to a location."""
    if os.environ.get(HOME_ENV):
        return str(path)
    try:
        relative = path.relative_to(global_home())
    except ValueError:
        return str(path)
    return (
        "~/.envxx"
        if relative == Path(".")
        else f"~/.envxx/{relative.as_posix()}"
    )


def kind_dir(kind: str) -> Path:
    """Where tools of one kind live: '<home>/runtime' or '<home>/app'."""
    if kind not in ("runtime", "app"):
        raise ValueError(f"unknown kind: {kind}")
    return global_home() / kind


def tool_dir(tool: str, kind: str = "app") -> Path:
    return kind_dir(kind) / tool


def version_dir(tool: str, version: str, kind: str = "app") -> Path:
    return tool_dir(tool, kind=kind) / version


def assets_dir(tool: str, kind: str = "app") -> Path:
    """Side artefacts a tool needs at runtime (e.g. dufs UI themes).

    Dot-prefixed so 'installed_versions' never mistakes them for a version.
    """
    return tool_dir(tool, kind=kind) / ".assets"


def is_retired(name: str) -> bool:
    """'1.100.1.retired' is a parked version, not an installed one."""
    return name.endswith(RETIRED_SUFFIX)


def installed_versions(tool: str, kind: str = "app") -> list[str]:
    root = tool_dir(tool, kind=kind)
    if not root.is_dir():
        return []
    return sorted(
        entry.name
        for entry in root.iterdir()
        if entry.is_dir()
        and not entry.name.startswith(".")
        and not is_retired(entry.name)
    )


def is_installed(tool: str, version: str, kind: str = "app") -> bool:
    return version_dir(tool, version, kind=kind).is_dir()


def ensure_dirs() -> None:
    """Create the machine-wide directories an install needs."""
    for path in (cache_dir(), downloads_dir(), locks_dir(), global_home() / "app"):
        path.mkdir(parents=True, exist_ok=True)


def cache_dir() -> Path:
    return global_home() / "cache"


def downloads_dir() -> Path:
    """Archives are cached once per machine, whatever tool asked for them."""
    return global_home() / "downloads"


def installer_path(filename: str) -> Path:
    """Where a downloaded installer lives.

    Installers are not unpacked, so downloads/ is their final home rather
    than a cache. The file keeps the publisher's name; it is something the
    user opens, not an internal artefact.
    """
    return downloads_dir() / filename


def locks_dir() -> Path:
    return global_home() / ".locks"


def _force_writable(function: object, target: str, _exc: object) -> None:
    """rmtree retry after the read-only bit is cleared (Windows only)."""
    os.chmod(target, stat.S_IWRITE)
    function(target)  # type: ignore[operator]


def _rmtree(path: Path) -> None:
    if os.name == "nt":
        # onerror is deprecated in 3.12 but onexc does not exist before it,
        # and this project still supports 3.10
        shutil.rmtree(path, onerror=_force_writable)
    else:
        shutil.rmtree(path)


def remove_path(path: Path) -> None:
    """Delete a directory, making read-only files writable first.

    rmtree with ignore_errors would leave the directory behind on Windows
    whenever something in it is read-only (extracted archives keep their
    mode bits), and the caller would then see a directory that exists but
    is incomplete. Clear the flag instead and let a real failure surface.
    """
    _rmtree(path)


def retire_path(path: Path) -> Path | None:
    """Move a directory out of the way, or delete it. None means it is gone.

    Deleting first keeps the common case free of leftovers; the rename is
    only the fallback for a directory something is still using. Returns the
    path it was parked at, which the caller may report to the user.
    """
    try:
        _rmtree(path)
        return None
    except OSError:
        if not path.is_dir():
            return None

    parked = path.with_name(path.name + RETIRED_SUFFIX)
    # A previous retirement of the same version may still be waiting for the
    # next start. Try to clear it; if it too is in use, keep the older one and
    # leave this attempt reporting the failure it is.
    if parked.exists():
        try:
            _rmtree(parked)
        except OSError:
            pass
    if parked.exists():
        raise PermissionError(errno.EACCES, "in use", str(path))

    path.rename(parked)
    return parked


def sweep_retired(tool: str, kind: str = "app") -> None:
    """Delete '.retired' directories a previous install could not remove.

    Called for one tool by an install, and for everything by the CLI start,
    matching sweep_stale in selfupdate. Failure is ignored: a parked
    directory is untidy, never a reason for a command to fail.
    """
    root = tool_dir(tool, kind=kind)
    if not root.is_dir():
        return
    for entry in root.iterdir():
        if entry.is_dir() and entry.name.endswith(RETIRED_SUFFIX):
            try:
                _rmtree(entry)
            except OSError:
                pass


def sweep_all_retired() -> None:
    for kind in ("runtime", "app"):
        root = kind_dir(kind)
        if not root.is_dir():
            continue
        for tool in root.iterdir():
            if tool.is_dir() and not tool.name.startswith("."):
                sweep_retired(tool.name, kind=kind)


def remove_version(tool: str, version: str, kind: str = "app") -> None:
    """Delete one version directory."""
    root = version_dir(tool, version, kind=kind)
    if not root.is_dir():
        return
    remove_path(root)


def temp_beside(target: Path) -> Path:
    """Hidden staging directory next to a version dir, so rename stays on one volume.

    Taken as the target path rather than a tool/kind triple: staging has to
    land on the same volume as its final home.
    """
    path = target.parent / f".tmp-{uuid.uuid4().hex}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def temp_dir(tool: str, kind: str = "app") -> Path:
    """Hidden staging directory next to version dirs, so rename stays on one volume."""
    return temp_beside(tool_dir(tool, kind=kind))


def activate(staging: Path, target: Path, attempts: int = 5) -> None:
    """Move a staged install into place.

    On Windows an on-access virus scanner can hold a handle to the freshly
    written executables for a moment, which makes the directory rename fail
    with a permission error. Retry briefly, then fall back to copying.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            staging.rename(target)
            return
        except PermissionError as exc:
            last = exc
            if attempt < attempts - 1:
                time.sleep(0.25 * (attempt + 1))

    shutil.copytree(staging, target, dirs_exist_ok=True)
    shutil.rmtree(staging, ignore_errors=True)
    if not target.is_dir():  # pragma: no cover - copy failure surfaces here
        raise last  # type: ignore[misc]


# ---------------------------------------------------------------------------
# migrating a store created before the runtime/app split
# ---------------------------------------------------------------------------
def store_needs_migration(store: Path) -> bool:
    """True for a store that still uses the flat '<store>/tools/<tool>' layout."""
    return (store / "tools").is_dir()


def migrate_layout(store: Path, runtime_names: set[str]) -> list[tuple[str, str]]:
    """Move '<store>/tools/<tool>' into runtime/ or app/.

    Layout 2 split the old flat 'tools/' directory by kind. Moving is cheap
    (a rename on the same volume), and the alternative is that every install
    made before the split silently disappears from 'list'.

    The migration is driven by the directory itself rather than a marker
    file: version 2.3 wrote a marker, but a store made before that has none,
    and requiring one left those stores invisible forever.
    """
    tools = store / "tools"
    if not tools.is_dir():
        return []

    moved: list[tuple[str, str]] = []
    for entry in sorted(tools.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        kind = "runtime" if entry.name in runtime_names else "app"
        destination = store / kind / entry.name

        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            # a newer copy already exists; the old one is dead weight but
            # deleting it is not ours to decide
            continue
        try:
            entry.rename(destination)
            moved.append((entry.name, kind))
        except OSError:
            # a locked file or a different volume leaves the old copy behind;
            # the tool is then simply absent, which 'list' will show honestly
            continue

    # only drop the old container once it is empty, so a failed move does not
    # take the remaining tools with it
    try:
        tools.rmdir()
    except OSError:
        pass

    return moved


# ---------------------------------------------------------------------------
# cross-process install lock
# ---------------------------------------------------------------------------
def _pid_alive(pid: int) -> bool:
    """Best-effort process liveness check.

    os.kill(pid, 0) is not usable on Windows: CPython implements it as
    TerminateProcess, so probing would kill the process.
    """
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _lock_is_stale(lock_path: Path, max_age: float) -> bool:
    """A lock whose owner died (or that is absurdly old) can be reclaimed."""
    try:
        owner = lock_path.read_text(encoding="utf-8").strip()
        mtime = lock_path.stat().st_mtime
    except OSError:
        return False
    if owner.isdigit() and not _pid_alive(int(owner)):
        return True
    return time.time() - mtime > max_age


@contextmanager
def install_lock(
    tool: str,
    version: str,
    timeout: float = 600.0,
    poll: float = 0.2,
    stale_after: float = 6 * 60 * 60,
):
    """Cross-process lock so two concurrent installs of the same version serialize."""
    locks_dir().mkdir(parents=True, exist_ok=True)
    lock_path = locks_dir() / f"{tool}-{version}.lock"
    deadline = time.monotonic() + timeout
    fd: int | None = None
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            # the previous owner may have been killed mid-install
            if _lock_is_stale(lock_path, stale_after):
                try:
                    lock_path.unlink()
                except FileNotFoundError:
                    pass
                continue
            if time.monotonic() >= deadline:
                raise LockTimeout(
                    f"another envxx process is installing {tool} {version}"
                ) from None
            time.sleep(poll)
        except OSError as exc:  # pragma: no cover - unusual fs errors
            if exc.errno == errno.EEXIST:
                continue
            raise
    try:
        os.write(fd, str(os.getpid()).encode())
        yield
    finally:
        if fd is not None:
            os.close(fd)
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass
