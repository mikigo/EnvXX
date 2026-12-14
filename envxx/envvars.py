"""Persistent environment variables and PATH entries.

EnvXX's promise is that everything lives in one directory and deleting it
uninstalls the tool. Writing to the system's environment breaks that promise
unless it is done carefully, so every mutation here backs up the previous
value first and can be undone.

The platform split is not cosmetic. Windows keeps the user environment in the
registry and broadcasts a message so new processes pick it up; POSIX systems
keep it in shell startup files, which only new shells read. Neither can change
the environment of a terminal that is already open, and both say so.

PATH is managed differently from a single variable: envxx owns a set of
directories (one per installed runtime) and rewrites the whole set on every
change, so installing a new version of a tool replaces the old one rather than
piling another entry on top.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from . import store
from .errors import UsageError

HOME_ENV = store.HOME_ENV

# Windows truncates a registry value at 1024 characters in some consumers and
# setx refuses anything longer outright, so PATH is edited in place instead.
_PATH_NAME = "PATH"

# Written by 1.x-2.x when a tool got a launcher in ~/.envxx/bin. Removed by
# 'envxx path --clean'.
LEGACY_BIN_DIR = "bin"


def _backup_dir() -> Path:
    return store.global_home() / ".backup"


def _snapshot(kind: str, name: str, previous: str | None) -> Path:
    """Record a value before changing it, so --restore has something to use."""
    folder = _backup_dir()
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = folder / f"{kind}-{name}-{stamp}.json"
    path.write_text(
        json.dumps(
            {"kind": kind, "name": name, "previous": previous, "at": stamp},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def _expand(value: str) -> str:
    """Turn a relative path into an absolute one.

    A relative entry in PATH is resolved against whatever directory the
    reading process happens to be in, which is almost never the one that
    wrote it. Expanding once at write time is the only way the entry means
    what the user intended.
    """
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    return str(path)


def _reject_path_name(name: str) -> None:
    if name.upper() == _PATH_NAME:
        raise UsageError(
            "use 'envxx set-path' for PATH: replacing it wholesale would "
            "drop every existing entry"
        )


def _path_module():
    """Path rules for the platform being handled, not the host running envxx.

    ntpath and posixpath differ in exactly the places this module cares
    about: ntpath folds case and treats both separators as separators,
    posixpath does neither. Using os.path would make 'C:/Tools' and
    'c:/tools' compare equal on Windows and not on Linux, which is how a
    test can pass on one host and fail on the other.
    """
    import ntpath
    import posixpath

    return ntpath if is_windows() else posixpath


def expand_entry(value: str) -> str:
    """A PATH entry as an absolute path.

    '$HOME' is resolved against the real home directory rather than the
    environment, because a startup file may be read by a process whose HOME
    is unset (and on Windows it never is). The result keeps its case: this is
    what a user reads.
    """
    expanded = value
    if expanded.startswith("$HOME"):
        expanded = str(Path.home()) + expanded[len("$HOME"):]
    expanded = os.path.expanduser(os.path.expandvars(expanded))
    # native separators for the reader. Display follows the host, not the
    # platform being reasoned about: the person looking at the table is on
    # this machine.
    return os.path.normpath(expanded)


def _normalized(value: str) -> str:
    """A PATH entry in the form two entries can be compared by."""
    module = _path_module()
    return module.normcase(module.normpath(expand_entry(value)))


def _same_path(left: str, right: str) -> bool:
    """Compare two PATH entries the way the filesystem would."""
    return _normalized(left) == _normalized(right)


def _sep_in(text: str) -> str:
    """The separator a normalized path actually uses.

    normpath leaves whichever separator was in the string. A Windows path
    arriving in a Windows-shaped test keeps '\' even when this process runs
    on a host whose own separator is '/'.
    """
    return "\\" if "\\" in text else "/"


def _under(value: str, root: str) -> bool:
    """Whether a PATH entry lives inside a directory (e.g. a tool's store)."""
    return relative_to_root(value, root) is not None


def relative_to_root(value: str, root: str) -> str | None:
    """The part of a PATH entry below root, or None when it is not below it.

    Used to name the version a runtime entry points at, so it has to agree
    with _under about what 'below' means.
    """
    module = _path_module()
    expanded = _normalized(value)
    target = module.normcase(module.normpath(str(root)))
    if expanded == target:
        return ""
    sep = _sep_in(target)
    if not expanded.startswith(target + sep):
        return None
    return expanded[len(target) + 1:]


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------
def _win_scope(system: bool):
    import winreg

    return (
        winreg.HKEY_LOCAL_MACHINE,
        r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
    ) if system else (winreg.HKEY_CURRENT_USER, "Environment")


def _win_read(name: str, system: bool) -> str | None:
    import winreg

    root, subkey = _win_scope(system)
    try:
        with winreg.OpenKey(root, subkey) as key:
            value, _ = winreg.QueryValueEx(key, name)
    except FileNotFoundError:
        return None
    return str(value)


def _win_list(system: bool) -> list[tuple[str, str]]:
    """Every value in the user or machine environment key.

    Reading the machine key needs no elevation; writing it does, which is
    why the scope is offered for inspection as well as for set_env.
    """
    import winreg

    root, subkey = _win_scope(system)
    try:
        key = winreg.OpenKey(root, subkey)
    except FileNotFoundError:
        return []
    values: list[tuple[str, str]] = []
    try:
        index = 0
        while True:
            try:
                name, value, _kind = winreg.EnumValue(key, index)
            except OSError:
                break
            values.append((str(name), str(value)))
            index += 1
    finally:
        key.Close()
    return values


def _win_write(name: str, value: str, system: bool) -> None:
    import winreg

    root, subkey = _win_scope(system)
    with winreg.CreateKeyEx(root, subkey, 0, winreg.KEY_SET_VALUE) as key:
        # REG_EXPAND_SZ so a value containing %OTHER% keeps expanding; a plain
        # path works the same either way
        kind = winreg.REG_EXPAND_SZ
        winreg.SetValueEx(key, name, 0, kind, value)


def _win_delete(name: str, system: bool) -> bool:
    import winreg

    root, subkey = _win_scope(system)
    try:
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, name)
            return True
    except FileNotFoundError:
        return False


def _win_broadcast() -> None:
    """Tell running programs the environment changed.

    Without this only processes started from a fresh login see the update;
    Explorer caches the environment block it hands to new processes.

    SendMessageTimeout rather than SendMessage: the plain call blocks until
    every top-level window answers, and one hung application is enough to
    make 'envxx set-env' hang forever. The registry write has already
    happened at this point, so a timed-out broadcast is not worth failing for.
    """
    import ctypes

    HWND_BROADCAST = 0xFFFF
    WM_SETTINGCHANGE = 0x001A
    SMTO_ABORTIFHUNG = 0x0002
    try:
        ctypes.windll.user32.SendMessageTimeoutW(  # type: ignore[attr-defined]
            HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment",
            SMTO_ABORTIFHUNG, 2000, None,
        )
    except OSError:
        pass


# ---------------------------------------------------------------------------
# POSIX
# ---------------------------------------------------------------------------
def _shell_rc_files() -> list[Path]:
    """Startup files this login shell would read, most specific first."""
    home = Path.home()
    files: list[Path] = []
    shell = os.environ.get("SHELL", "")

    if "zsh" in shell:
        files.append(home / ".zshrc")
    if "bash" in shell or not shell:
        files.extend([home / ".bashrc", home / ".bash_profile"])
    files.append(home / ".profile")
    return files


def _marker(name: str) -> tuple[str, str]:
    begin = f"# >>> envxx: {name} >>>"
    end = f"# <<< envxx: {name} <<<"
    return begin, end


def _block_pattern(name: str) -> re.Pattern[str]:
    begin, end = _marker(name)
    return re.compile(re.escape(begin) + r".*?" + re.escape(end) + r"\n?", re.S)


def _write_block(text: str, name: str, body: str) -> str:
    """Replace or append the marked block for `name`.

    A replacement function is used rather than a string: a value may contain
    backslashes or regex escapes ('a\\1b', 'C:\\Users\\x'), and re.sub would
    interpret them as template escape sequences.
    """
    begin, end = _marker(name)
    block = f"{begin}\n{body}\n{end}\n"
    pattern = _block_pattern(name)
    if pattern.search(text):
        return pattern.sub(lambda _match: block, text)
    if text and not text.endswith("\n"):
        text += "\n"
    return text + block


def _read_block(name: str) -> str | None:
    """The body between the markers, whichever startup file holds it."""
    pattern = _block_pattern(name)
    for rc in _shell_rc_files():
        if not rc.is_file():
            continue
        text = rc.read_text(encoding="utf-8", errors="replace")
        match = pattern.search(text)
        if match:
            lines = match.group(0).splitlines()
            return "\n".join(lines[1:-1])
    return None


def _posix_managed_names() -> list[str]:
    """Variable names envxx manages in this shell's startup files."""
    names: list[str] = []
    for rc in _shell_rc_files():
        if not rc.is_file():
            continue
        text = rc.read_text(encoding="utf-8", errors="replace")
        for match in re.finditer(r"^# >>> envxx: (?P<name>.+?) >>>$", text, re.M):
            name = match.group("name")
            if name != _PATH_NAME and name not in names:
                names.append(name)
    return names


def _rc_file_for_write() -> Path:
    """The first startup file this shell would read; created if missing."""
    rc = _shell_rc_files()[0]
    rc.touch(exist_ok=True)
    return rc


def _read_rc(path: Path) -> str:
    """The startup file's text, or '' when it does not exist yet."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _sh_value(value: str) -> str:
    """Escape a value for a double-quoted shell assignment.

    Backslash, double quote, dollar and backtick are the four characters a
    double-quoted string interprets. The written text has to evaluate back to
    the exact value the user gave.
    """
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def _sh_path(value: str) -> str:
    """Escape a PATH value for a double-quoted assignment.

    Unlike _sh_value this leaves '$' alone: '$HOME/...' is meant to expand at
    shell startup, and escaping it would write a literal directory name. Only
    the characters that break a double-quoted string are escaped.
    """
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def _unsh_value(text: str) -> str:
    """Undo _sh_value for a value read back from a startup file."""
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            nxt = text[index + 1]
            if nxt in ('"', "\\", "$", "`"):
                out.append(nxt)
                index += 2
                continue
        out.append(char)
        index += 1
    return "".join(out)


def _posix_read_value(name: str) -> str | None:
    body = _read_block(name)
    if body is None:
        return None
    match = re.search(rf'^export\s+{re.escape(name)}=(.*)$', body, re.MULTILINE)
    if not match:
        return None
    return _unsh_value(match.group(1).strip())


def _posix_write_value(name: str, value: str) -> Path:
    rc = _rc_file_for_write()
    text = _read_rc(rc)
    body = f"export {name}={_sh_value(value)}"
    rc.write_text(_write_block(text, name, body), encoding="utf-8")
    return rc


def _posix_remove_value(name: str) -> bool:
    pattern = _block_pattern(name)
    removed = False
    for rc in _shell_rc_files():
        if not rc.is_file():
            continue
        text = rc.read_text(encoding="utf-8", errors="replace")
        if not pattern.search(text):
            continue
        rc.write_text(pattern.sub("", text), encoding="utf-8")
        removed = True
    return removed


# -- managed PATH block ------------------------------------------------------
def _literal(path: str) -> str:
    """A PATH entry as written into the rc file.

    Paths below the home directory are written with $HOME so moving the store
    (or the whole home directory) keeps the entry valid.
    """
    # a shell reads '/' as the separator, so both sides are compared in that
    # form; comparing against Path.home() would otherwise depend on the host
    # that happens to run the code
    expanded = os.path.expanduser(path).replace("\\", "/")
    home = str(Path.home()).replace("\\", "/").rstrip("/")
    if expanded == home:
        return "$HOME"
    if expanded.startswith(home + "/"):
        return "$HOME" + expanded[len(home):]
    return expanded


def _posix_path_entries() -> list[str]:
    """The directories envxx put on PATH, in order.

    Returns the entries as written ('$HOME/...'), because rewriting the block
    must not lose the relocation-friendly spelling. Comparisons go through
    _same_path/_under, which expand both sides.
    """
    body = _read_block(_PATH_NAME)
    if body is None:
        return []
    match = re.search(r'^export\s+PATH=(.*)$', body, re.MULTILINE)
    if not match:
        return []
    raw = match.group(1).strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        raw = raw[1:-1]
    raw = raw.removesuffix(":$PATH").removesuffix(":${PATH}")
    return [entry for entry in raw.split(":") if entry]


def _posix_write_path(entries: list[str]) -> Path:
    rc = _rc_file_for_write()
    text = _read_rc(rc)
    if entries:
        joined = ":".join(entries)
        body = f"export PATH={_sh_path(joined + ':$PATH')}"
    else:
        body = "export PATH=$PATH"
    rc.write_text(_write_block(text, _PATH_NAME, body), encoding="utf-8")
    return rc


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------
def is_windows() -> bool:
    return os.name == "nt"


def path_sep() -> str:
    """The PATH separator of the platform being handled.

    ';' on Windows and ':' elsewhere. Read through is_windows() rather than
    os.pathsep so the separator always agrees with the code deciding which
    platform it is on: a test or the cross-platform plugin can claim Windows
    while the process runs on Linux, where os.pathsep would be ':' and a
    'C:/...' entry would be split at its drive letter.
    """
    return ";" if is_windows() else ":"


def supports_system_scope() -> bool:
    """macOS dropped /etc/launchd.conf, so system scope is refused there."""
    return is_windows() or os.environ.get("ENVXX_TEST_POSIX", "") == "linux"


def read_env(name: str, system: bool = False) -> str | None:
    if is_windows():
        return _win_read(name, system)
    return _posix_read_value(name)


def list_env(system: bool = False) -> list[tuple[str, str]]:
    """Every variable in the user or machine environment, as (name, value).

    Windows enumerates the registry key; POSIX reports the marked blocks
    envxx wrote into the startup file, which is the only part of the shell
    environment a file can describe.
    """
    if is_windows():
        return _win_list(system)
    values: list[tuple[str, str]] = []
    for name in _posix_managed_names():
        value = _posix_read_value(name)
        if value is not None:
            values.append((name, value))
    return values


def set_env(name: str, value: str, system: bool = False) -> str | None:
    """Set one variable permanently. Returns the previous value, if any."""
    _reject_path_name(name)
    if system and not supports_system_scope():
        raise UsageError("system scope is not supported on this platform")

    previous = read_env(name, system)
    _snapshot("env", name, previous)

    if is_windows():
        _win_write(name, value, system)
        _win_broadcast()
    else:
        _posix_write_value(name, value)
    return previous


def unset_env(name: str, system: bool = False) -> bool:
    _reject_path_name(name)
    previous = read_env(name, system)
    if previous is None and not is_windows():
        # nothing to remove: a backup of 'unset' would only clutter the list
        return False
    _snapshot("env", name, previous)

    if is_windows():
        gone = _win_delete(name, system)
        if gone:
            _win_broadcast()
        return gone
    return _posix_remove_value(name)


def read_path(system: bool = False) -> str:
    """The PATH envxx manages, as a ':'-joined string.

    On Windows that is the real user PATH. On POSIX it is only the directories
    in envxx's marked block, because the rest of PATH is the shell's business
    and is preserved with '$PATH' in the same line.
    """
    if is_windows():
        return _win_read(_PATH_NAME, system) or ""
    return path_sep().join(_posix_path_entries())


def _split_path(value: str) -> list[str]:
    return [part for part in value.split(path_sep()) if part]


def set_path(
    directory: str, system: bool = False, *, append: bool = False
) -> tuple[str, bool]:
    """Put a directory on PATH. Returns (expanded path, whether it changed).

    Prepended by default: a directory the user just asked to add is the one
    they want to win, and later entries in PATH lose to earlier ones. An
    entry already present is left where it is, so running the command twice
    does not reorder a PATH or grow it with duplicates.
    """
    if system and not supports_system_scope():
        raise UsageError("system scope is not supported on this platform")

    expanded = _expand(directory)
    current = read_path(system)
    entries = _split_path(current)

    if any(_same_path(entry, expanded) for entry in entries):
        return expanded, False

    _snapshot("path", _PATH_NAME, current)
    if is_windows():
        entries = [*entries, expanded] if append else [expanded, *entries]
        _win_write(_PATH_NAME, path_sep().join(entries), system)
        _win_broadcast()
    else:
        entries = [*entries, _literal(expanded)] if append else [
            _literal(expanded), *entries
        ]
        _posix_write_path(entries)
    return expanded, True


def remove_path(directory: str, system: bool = False) -> bool:
    """Drop a directory from PATH, matching on the expanded form."""
    expanded = _expand(directory)
    current = read_path(system)
    entries = _split_path(current)
    kept = [entry for entry in entries if not _same_path(entry, expanded)]
    if len(kept) == len(entries):
        return False

    _snapshot("path", _PATH_NAME, current)
    if is_windows():
        _win_write(_PATH_NAME, path_sep().join(kept), system)
        _win_broadcast()
    else:
        _posix_write_path(kept)
    return True


def _current_entries() -> list[str]:
    """PATH entries as a list, in the spelling files use.

    POSIX keeps '$HOME/...' in the rc block so the store can move; writing it
    back has to keep that spelling, while comparisons expand it.
    """
    if is_windows():
        return _split_path(read_path())
    return _posix_path_entries()


def _write_entries(entries: list[str]) -> None:
    if is_windows():
        _win_write(_PATH_NAME, path_sep().join(entries), system=False)
        _win_broadcast()
    else:
        _posix_write_path(entries)


def activate_tool_paths(root: Path, directories: list[Path]) -> bool:
    """Make one version's directories the current ones for its tool.

    Every entry under `root` (the tool's directory in the store) is removed
    first, so installing 3.11 after 3.10 replaces it instead of stacking a
    second python on PATH. The new directories go in front: the tool just
    installed or selected is the one the user meant.

    Returns whether PATH changed.
    """
    if os.environ.get(HOME_ENV):
        # ENVXX_HOME means "this process uses exactly this store": a sandbox
        # or CI job must not write the developer's real PATH.
        return False

    root_text = str(root)
    entries = _current_entries()
    kept = [entry for entry in entries if not _under(entry, root_text)]
    merged: list[str] = []
    for path in directories:
        wanted = str(path) if is_windows() else _literal(str(path))
        if not any(_same_path(wanted, entry) for entry in merged):
            merged.append(wanted)
    merged.extend(
        entry for entry in kept
        if not any(_same_path(entry, path) for path in merged)
    )

    # compare by meaning, not by spelling: a '$HOME/...' entry and the
    # absolute path it expands to describe the same directory. zip() alone
    # would call an empty list equal to the merged one.
    if len(merged) == len(entries) and all(
        _same_path(left, right) for left, right in zip(merged, entries)
    ):
        return False

    _snapshot("path", _PATH_NAME, read_path())
    _write_entries(merged)
    return True


def deactivate_tool_paths(root: Path) -> bool:
    """Remove every PATH entry that lives inside a tool's store directory."""
    root_text = str(root)
    entries = _current_entries()
    kept = [entry for entry in entries if not _under(entry, root_text)]
    if len(kept) == len(entries):
        return False

    _snapshot("path", _PATH_NAME, read_path())
    _write_entries(kept)
    return True


def clean_legacy_bin() -> list[str]:
    """Remove the ~/.envxx/bin entry and directory left by 2.x.

    Shim launchers are gone, so the directory only holds stale copies that
    would shadow the PATH entries envxx now manages. Runs on every start as
    well as from 'envxx path --clean', so an upgrade tidies itself up.

    A launcher that is currently running (an old 'python3.10.exe' shim) cannot
    be deleted on Windows. That is not an error: the PATH entry is gone, and
    the next start after the process exits will finish the job.
    """
    folder = store.global_home() / LEGACY_BIN_DIR
    removed: list[str] = []

    entries = _current_entries()
    kept = [entry for entry in entries if not _under(entry, str(folder))]
    if len(kept) != len(entries):
        _snapshot("path", _PATH_NAME, read_path())
        _write_entries(kept)
        removed.append(str(folder))

    if folder.is_dir():
        try:
            store.remove_path(folder)
        except OSError:
            pass
        else:
            if str(folder) not in removed:
                removed.append(str(folder))
    return removed


def backups() -> list[Path]:
    folder = _backup_dir()
    if not folder.is_dir():
        return []
    return sorted(folder.glob("*.json"), reverse=True)
