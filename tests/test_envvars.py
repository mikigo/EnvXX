"""Persistent environment variables and PATH entries.

Both modules touch state outside the store (PATH, the registry, shell rc
files), so these tests substitute the platform layer rather than the store:
what matters is the decision the code makes, not that Windows really wrote a
registry key. tests/conftest.py already keeps every write inside tmp_path.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from envxx import envvars, store
from envxx.errors import UsageError


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    store.ensure_dirs()
    return tmp_path / "home"


@pytest.fixture
def posix(tmp_path, monkeypatch):
    """A shell rc file this test owns, and a forward-slash home."""
    monkeypatch.setattr(envvars, "is_windows", lambda: False)
    monkeypatch.setattr(envvars, "_expand", lambda value: value)
    rc = tmp_path / "shellrc"
    monkeypatch.setattr(envvars, "_shell_rc_files", lambda: [rc])
    monkeypatch.setattr(envvars, "_rc_file_for_write", lambda: rc)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "user"))
    return rc


@pytest.fixture
def windows(tmp_path, monkeypatch):
    """In-memory registry value, so a test can read back what was written.

    _expand is bypassed: the tests here use Windows-shaped literals
    ('C:\\Windows'), and expanding those on a Linux host would resolve them
    against its cwd. Expansion has its own tests below.
    """
    values: dict[str, str] = {}
    monkeypatch.setattr(envvars, "is_windows", lambda: True)
    monkeypatch.setattr(envvars, "_expand", lambda value: str(value))
    monkeypatch.setattr(envvars, "_win_read", lambda name, system=False: values.get(name))
    monkeypatch.setattr(
        envvars, "_win_list", lambda system=False: list(values.items())
    )
    monkeypatch.setattr(
        envvars, "_win_write", lambda name, value, system: values.__setitem__(name, value)
    )
    monkeypatch.setattr(
        envvars, "_win_delete", lambda name, system: values.pop(name, None) is not None
    )
    monkeypatch.setattr(envvars, "_win_broadcast", lambda: None)
    return values


# -- relative paths ----------------------------------------------------------
def test_a_relative_directory_is_expanded_when_written(tmp_path, monkeypatch):
    """PATH entries are read from arbitrary directories, so 'tools' alone
    would resolve against whatever cwd the reader happened to have."""
    monkeypatch.chdir(tmp_path)
    assert envvars._expand("tools") == str((tmp_path / "tools").resolve())


def test_an_absolute_directory_is_left_alone(tmp_path):
    absolute = tmp_path / "already"
    assert envvars._expand(str(absolute)) == str(absolute)


# -- refusing to replace PATH ------------------------------------------------
def test_set_env_refuses_to_replace_path():
    """A wholesale PATH replacement silently drops every existing entry."""
    with pytest.raises(UsageError, match="set-path"):
        envvars.set_env("PATH", "C:/only/this")


def test_set_env_refuses_path_in_any_case():
    with pytest.raises(UsageError):
        envvars.set_env("Path", "C:/only/this")


# -- Windows -----------------------------------------------------------------
def test_windows_set_env_returns_the_previous_value(windows):
    assert envvars.set_env("FOO", "one") is None
    assert envvars.read_env("FOO") == "one"
    assert envvars.set_env("FOO", "two") == "one"
    assert envvars.read_env("FOO") == "two"


def test_windows_unset_env_removes_only_what_is_there(windows):
    envvars.set_env("FOO", "one")
    assert envvars.unset_env("FOO") is True
    assert envvars.read_env("FOO") is None
    assert envvars.unset_env("FOO") is False


def test_windows_set_path_prepends(windows):
    windows["PATH"] = r"C:\existing"
    envvars.set_path(r"C:\new")
    assert windows["PATH"].split(envvars.path_sep())[0] == r"C:\new"


def test_windows_set_path_append_puts_it_last(windows):
    windows["PATH"] = r"C:\existing"
    envvars.set_path(r"C:\new", append=True)
    assert windows["PATH"].split(envvars.path_sep())[-1] == r"C:\new"


def test_re_adding_does_not_reorder(windows):
    target = r"C:\mine"
    windows["PATH"] = envvars.path_sep().join([r"C:\a", target])

    expanded, changed = envvars.set_path(target)

    assert changed is False
    assert expanded == target
    assert windows["PATH"] == envvars.path_sep().join([r"C:\a", target])


def test_windows_remove_path_matches_case_insensitively(windows):
    windows["PATH"] = envvars.path_sep().join([r"C:\Tools", r"C:\Windows"])
    assert envvars.remove_path(r"c:\tools") is True
    assert windows["PATH"] == r"C:\Windows"


# -- POSIX -------------------------------------------------------------------
def test_posix_set_env_round_trips(posix):
    assert envvars.set_env("FOO", "plain") is None
    assert envvars.read_env("FOO") == "plain"
    assert envvars.set_env("FOO", "other") == "plain"
    assert envvars.read_env("FOO") == "other"


def test_posix_set_env_keeps_other_variables(posix):
    envvars.set_env("FOO", "1")
    envvars.set_env("BAR", "2")
    assert envvars.read_env("FOO") == "1"
    assert envvars.read_env("BAR") == "2"


@pytest.mark.parametrize(
    "value",
    [
        r"C:\Users\mikigo",
        r"a\1b",
        r"a\U1234",
        'he said "hi"',
        "cost $HOME",
        "back`tick",
        "two words",
    ],
)
def test_posix_values_survive_escaping(posix, value):
    """A value written once must read back exactly, and rewriting it must not
    crash on regex escapes ('\\1', '\\U') or lose shell quoting."""
    envvars.set_env("X", value)
    assert envvars.read_env("X") == value
    # the second write replaces the block rather than appending to it
    assert envvars.set_env("X", value) == value
    assert envvars.read_env("X") == value
    assert posix.read_text(encoding="utf-8").count("# >>> envxx: X >>>") == 1


def test_posix_unset_env_removes_the_block(posix):
    envvars.set_env("FOO", "one")
    assert envvars.unset_env("FOO") is True
    assert envvars.read_env("FOO") is None
    assert "# >>> envxx: FOO >>>" not in posix.read_text(encoding="utf-8")


def test_posix_unset_env_of_a_missing_variable_writes_no_backup(posix, monkeypatch):
    monkeypatch.setattr(envvars, "_snapshot", lambda *a, **k: pytest.fail("snapshot"))
    assert envvars.unset_env("NOPE") is False


def test_posix_set_path_prepends(posix):
    envvars.set_path("/opt/a")
    envvars.set_path("/opt/b")
    assert envvars.read_path().split(envvars.path_sep()) == ["/opt/b", "/opt/a"]


def test_posix_set_path_append_puts_it_last(posix):
    envvars.set_path("/opt/a")
    envvars.set_path("/opt/b", append=True)
    assert envvars.read_path().split(envvars.path_sep()) == ["/opt/a", "/opt/b"]


def test_posix_remove_path_removes_the_entry(posix):
    envvars.set_path("/opt/a")
    envvars.set_path("/opt/b")
    assert envvars.remove_path("/opt/a") is True
    assert envvars.read_path().split(envvars.path_sep()) == ["/opt/b"]
    assert envvars.remove_path("/opt/a") is False


def test_posix_re_adding_does_not_reorder(posix):
    envvars.set_path("/opt/a")
    envvars.set_path("/opt/b")
    expanded, changed = envvars.set_path("/opt/a")
    assert changed is False
    assert expanded == "/opt/a"
    assert envvars.read_path().split(envvars.path_sep()) == ["/opt/b", "/opt/a"]


def test_posix_entries_below_home_use_a_variable(posix, tmp_path):
    """The store can move with the home directory; a literal path would not."""
    target = tmp_path / "user" / ".envxx" / "runtime" / "python" / "3.11.18" / "bin"
    envvars.set_path(str(target))
    body = posix.read_text(encoding="utf-8")
    assert "$HOME/.envxx/runtime/python/3.11.18/bin" in body


def test_posix_backups_are_written(posix, home):
    envvars.set_env("FOO", "one")
    saved = envvars.backups()
    assert saved
    data = json.loads(saved[0].read_text(encoding="utf-8"))
    assert data["name"] == "FOO"


# -- activating a runtime ----------------------------------------------------
@pytest.fixture
def live_store(tmp_path, monkeypatch):
    """A store at the default location, so PATH writes are not suppressed.

    ENVXX_HOME doubles as the test sandbox and as 'do not touch the real
    PATH', so the activation tests move the home directory instead.
    """
    user = tmp_path / "user"
    user.mkdir()
    monkeypatch.delenv(store.HOME_ENV, raising=False)
    monkeypatch.setattr(store.Path, "home", classmethod(lambda cls: user))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: user))
    return user / ".envxx"


def _runtime_dirs(home: Path, tool: str, version: str, *subdirs: str) -> list[Path]:
    root = home / "runtime" / tool / version
    dirs = [root]
    dirs.extend(root / sub for sub in subdirs)
    return dirs


def test_activate_puts_the_version_first(windows, live_store):
    dirs = _runtime_dirs(live_store, "python", "3.11.18", "Scripts")
    windows["PATH"] = r"C:\Windows"

    assert envvars.activate_tool_paths(live_store / "runtime" / "python", dirs) is True

    entries = windows["PATH"].split(envvars.path_sep())
    assert entries[:2] == [str(dirs[0]), str(dirs[1])]
    assert entries[-1] == r"C:\Windows"


def test_activate_replaces_an_older_version_of_the_same_tool(windows, live_store):
    """Installing 3.11 after 3.10 must not leave two pythons on PATH."""
    old = _runtime_dirs(live_store, "python", "3.10.22", "Scripts")
    windows["PATH"] = envvars.path_sep().join(str(p) for p in old)
    new = _runtime_dirs(live_store, "python", "3.11.18", "Scripts")

    envvars.activate_tool_paths(live_store / "runtime" / "python", new)

    entries = windows["PATH"].split(envvars.path_sep())
    assert str(old[0]) not in entries
    assert str(old[1]) not in entries
    assert str(new[0]) in entries


def test_activate_leaves_other_tools_alone(windows, live_store):
    rust = _runtime_dirs(live_store, "rust", "1.100.1", "bin")
    windows["PATH"] = envvars.path_sep().join(str(p) for p in rust)

    envvars.activate_tool_paths(
        live_store / "runtime" / "python",
        _runtime_dirs(live_store, "python", "3.11.18"),
    )

    entries = windows["PATH"].split(envvars.path_sep())
    assert str(rust[0]) in entries
    assert str(rust[1]) in entries


def test_activate_is_idempotent(windows, live_store):
    dirs = _runtime_dirs(live_store, "python", "3.11.18", "Scripts")
    envvars.activate_tool_paths(live_store / "runtime" / "python", dirs)
    before = windows["PATH"]
    assert envvars.activate_tool_paths(live_store / "runtime" / "python", dirs) is False
    assert windows["PATH"] == before


def test_activate_skips_a_pinned_store(windows, home, monkeypatch):
    """ENVXX_HOME means 'this store only'; the real PATH is not ours to edit."""
    monkeypatch.setenv(store.HOME_ENV, str(home))
    windows["PATH"] = r"C:\Windows"
    dirs = _runtime_dirs(home, "python", "3.11.18")
    assert envvars.activate_tool_paths(home / "runtime" / "python", dirs) is False
    assert windows["PATH"] == r"C:\Windows"


def test_deactivate_removes_the_tool(windows, live_store):
    dirs = _runtime_dirs(live_store, "python", "3.11.18", "Scripts")
    windows["PATH"] = envvars.path_sep().join([str(p) for p in dirs] + [r"C:\Windows"])

    assert envvars.deactivate_tool_paths(live_store / "runtime" / "python") is True
    assert windows["PATH"] == r"C:\Windows"


def test_posix_activate_rewrites_the_managed_block(posix, live_store):
    first = _runtime_dirs(live_store, "python", "3.10.22", "bin")
    second = _runtime_dirs(live_store, "python", "3.11.18", "bin")
    envvars.activate_tool_paths(live_store / "runtime" / "python", first)
    envvars.activate_tool_paths(live_store / "runtime" / "python", second)

    body = posix.read_text(encoding="utf-8")
    assert "3.10.22" not in body
    assert "3.11.18" in body
    assert body.count("# >>> envxx: PATH >>>") == 1


# -- legacy bin cleanup ------------------------------------------------------
def test_clean_legacy_bin_removes_the_entry_and_directory(windows, home):
    folder = home / "bin"
    folder.mkdir(parents=True)
    (folder / "python3.10.exe").write_bytes(b"MZ")
    windows["PATH"] = envvars.path_sep().join([str(folder), r"C:\Windows"])

    removed = envvars.clean_legacy_bin()

    assert windows["PATH"] == r"C:\Windows"
    assert not folder.exists()
    assert str(folder) in removed


def test_clean_legacy_bin_is_quiet_when_there_is_nothing(windows, home):
    windows["PATH"] = r"C:\Windows"
    assert envvars.clean_legacy_bin() == []
    assert windows["PATH"] == r"C:\Windows"


# -- the CLI surface ---------------------------------------------------------
def _unwrapped(text: str) -> str:
    """Drop every whitespace character before matching a printed message.

    rich wraps at the terminal width, and a tmp_path is wider than that, so a
    single message arrives with newlines inside it. Removing the newlines is
    not enough: rich also breaks a long word mid-segment, and the break lands
    next to a space ('... to' / 'PATH'), which leaves 'toPATH' behind.
    """
    return "".join(text.split())


def test_set_env_previous_value_is_readable(posix, capsys):
    from envxx.cli import main

    assert main(["set-env", "FOO", "one"]) == 0
    assert main(["set-env", "FOO", "two"]) == 0
    printed = capsys.readouterr().out
    assert "previousvalue:one" in _unwrapped(printed)


def test_unset_path_removes_a_directory(posix, monkeypatch, capsys):
    from envxx.cli import main

    envvars.set_path("/opt/app")
    assert main(["unset-path", "/opt/app"]) == 0
    assert "/opt/app" not in envvars.read_path()
    assert "removed" in _unwrapped(capsys.readouterr().out)


def test_unset_path_reports_a_missing_entry(posix, capsys):
    from envxx.cli import main

    assert main(["unset-path", "/opt/nowhere"]) == 0
    assert "isnotonPATH" in _unwrapped(capsys.readouterr().out)


def test_unset_path_dry_run_writes_nothing(posix, monkeypatch, capsys):
    from envxx.cli import main

    monkeypatch.setattr(
        envvars, "remove_path", lambda *a, **k: pytest.fail("PATH was rewritten")
    )
    assert main(["unset-path", "/opt/app", "--dry-run"]) == 0
    assert "wouldremove" in _unwrapped(capsys.readouterr().out)


def test_unset_path_needs_a_directory(capsys):
    from envxx.cli import main

    assert main(["unset-path"]) == 1
    assert _unwrapped("usage: envxx unset-path") in _unwrapped(
        capsys.readouterr().err
    )


def test_the_reminder_names_a_way_to_refresh_without_reopening(capsys):
    """A user who opened a new terminal and still sees nothing needs a
    command, not a suggestion to open another one."""
    from envxx.cli import _remind_new_shell

    _remind_new_shell()
    printed = capsys.readouterr().err
    if os.name == "nt":
        assert "GetEnvironmentVariable" in printed
    else:
        assert "source" in printed


# -- listing the environment -------------------------------------------------
def test_env_lists_the_user_scope_by_default(windows, home, capsys):
    from envxx.cli import main

    windows.update({"FOO": "one", "BAR": "two"})
    assert main(["env"]) == 0
    printed = capsys.readouterr().out
    assert "user environment" in printed
    assert "FOO" in printed and "one" in printed
    assert "BAR" in printed and "two" in printed


def test_env_system_reads_the_machine_key(monkeypatch, capsys):
    from envxx.cli import main

    seen = []

    def fake_list(system=False):
        seen.append(system)
        return [("MachineVar", "yes")]

    monkeypatch.setattr(envvars, "list_env", fake_list)
    monkeypatch.setattr(envvars, "supports_system_scope", lambda: True)

    assert main(["env", "--system"]) == 0
    assert seen == [True]
    assert "system environment" in capsys.readouterr().out

    assert main(["env", "-s"]) == 0
    assert seen == [True, True]


def test_env_user_flag_stays_on_the_user_scope(monkeypatch, capsys):
    from envxx.cli import main

    seen = []
    monkeypatch.setattr(
        envvars, "list_env", lambda system=False: seen.append(system) or []
    )
    assert main(["env", "-u"]) == 0
    assert seen == [False]
    assert "no user environment variables" in capsys.readouterr().err


def test_env_system_is_refused_where_it_does_not_exist(monkeypatch, capsys):
    from envxx.cli import main

    monkeypatch.setattr(envvars, "supports_system_scope", lambda: False)
    assert main(["env", "-s"]) == 1
    assert "system scope is not supported" in capsys.readouterr().err


def test_posix_env_lists_the_managed_variables(posix, home, monkeypatch):
    monkeypatch.setattr(envvars, "is_windows", lambda: False)
    envvars.set_env("FOO", "one")
    envvars.set_env("BAR", r"C:\x")
    printed = envvars.list_env()
    assert printed == [("FOO", "one"), ("BAR", r"C:\x")]


def test_path_shows_a_system_scope(monkeypatch, capsys):
    from envxx.cli import main

    target = store.version_dir("python", "3.11.18", kind="runtime")
    called = []
    monkeypatch.setattr(envvars, "supports_system_scope", lambda: True)
    monkeypatch.setattr(envvars, "is_windows", lambda: True)
    monkeypatch.setattr(
        envvars,
        "read_path",
        lambda system=False: called.append(system) or str(target),
    )
    monkeypatch.setattr("envxx.cli._remind_new_shell", lambda: None)

    assert main(["path", "-s"]) == 0
    # startup cleanup reads the user scope; the table reads the one asked for
    assert True in called
    assert "system PATH" in capsys.readouterr().out

    called.clear()
    assert main(["path"]) == 0
    assert called and set(called) == {False}
    assert "user PATH" in capsys.readouterr().out


def test_legacy_bin_is_cleaned_on_startup(monkeypatch, home, capsys):
    """An upgrade from 2.x must not leave a stale ~/.envxx/bin on PATH."""
    from envxx import cli

    folder = home / "bin"
    folder.mkdir(parents=True)
    cleaned = []
    monkeypatch.setattr(
        envvars, "clean_legacy_bin", lambda: cleaned.append(True) or []
    )
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(
        cli,
        "selfupdate",
        type("S", (), {"sweep_stale": staticmethod(lambda: None)}),
    )
    monkeypatch.setattr(cli, "app", lambda args=None, standalone_mode=True: None)

    cli.main(["--help"])
    assert cleaned == [True]


def test_a_failed_cleanup_does_not_stop_a_command(monkeypatch):
    from envxx import cli

    def boom():
        raise OSError("registry unavailable")

    monkeypatch.setattr(envvars, "clean_legacy_bin", boom)
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(
        cli,
        "selfupdate",
        type("S", (), {"sweep_stale": staticmethod(lambda: None)}),
    )

    assert cli.main(["--version"]) == 0


def test_activate_is_idempotent_on_posix(posix, live_store, monkeypatch):
    """A second activation must not report a change and rewrite the block."""
    monkeypatch.setattr(envvars, "is_windows", lambda: False)
    root = live_store / "runtime" / "python"
    dirs = [root / "3.11.18", root / "3.11.18" / "bin"]

    assert envvars.activate_tool_paths(root, dirs) is True
    before = posix.read_text(encoding="utf-8")
    assert envvars.activate_tool_paths(root, dirs) is False
    assert posix.read_text(encoding="utf-8") == before


def test_a_locked_legacy_launcher_does_not_fail_the_cleanup(windows, home, monkeypatch):
    """An old shim may be running (python3.10.exe); the PATH entry still goes."""
    folder = home / "bin"
    folder.mkdir(parents=True)
    (folder / "python3.10.exe").write_bytes(b"MZ")
    windows["PATH"] = envvars.path_sep().join([str(folder), r"C:\Windows"])

    def locked(path):
        raise PermissionError("in use")

    monkeypatch.setattr("envxx.store.remove_path", locked)

    removed = envvars.clean_legacy_bin()

    assert windows["PATH"] == r"C:\Windows"
    assert str(folder) in removed
    assert folder.is_dir()  # left for the next start


def test_a_posix_entry_is_displayed_as_an_absolute_path(posix, live_store, monkeypatch):
    """The rc block keeps '$HOME/...'; the table must show a real location."""
    monkeypatch.setattr(envvars, "is_windows", lambda: False)
    root = live_store / "runtime" / "python"
    bin_dir = root / "3.11.18" / "bin"
    envvars.activate_tool_paths(root, [root / "3.11.18", bin_dir])

    raw = envvars._posix_path_entries()
    assert all(entry.startswith("$HOME/") for entry in raw), raw
    assert envvars.expand_entry(raw[0]) == str(root / "3.11.18")
    assert envvars.expand_entry(raw[1]) == str(bin_dir)


# -- host independence -------------------------------------------------------
def test_case_folding_follows_the_platform_not_the_host(windows):
    """The Ubuntu runner failed on this: ntpath folds case, posixpath does not.

    A Windows-shaped test that passed locally was comparing 'C:\Tools' with
    'c:\tools' through os.path, which folds case only on Windows.
    """
    windows["PATH"] = envvars.path_sep().join([r"C:\Tools", r"C:\Windows"])

    assert envvars.remove_path(r"c:\tools") is True
    assert windows["PATH"] == r"C:\Windows"


def test_the_separator_follows_the_platform_not_the_host(monkeypatch, tmp_path):
    """os.pathsep is ':' on the Ubuntu runner even for a Windows-shaped case."""
    monkeypatch.setattr(envvars, "is_windows", lambda: True)
    assert envvars.path_sep() == ";"

    monkeypatch.setattr(envvars, "is_windows", lambda: False)
    assert envvars.path_sep() == ":"


def test_activation_ignores_the_host_path_separator(monkeypatch, windows, live_store):
    """A Linux host must not splice a Windows PATH apart at its drive letter.

    os.pathsep is ':' on the Ubuntu runner; the entries written for a Windows
    platform still have to be joined with ';' and split back the same way.
    """
    monkeypatch.setattr(envvars, "is_windows", lambda: True)
    monkeypatch.setattr(envvars, "_expand", lambda value: str(value))
    root = live_store / "runtime" / "python"
    dirs = [root / "3.11.18", root / "3.11.18" / "Scripts"]

    # the host's own separator is ':' here, as it is on the runner
    monkeypatch.setattr("os.pathsep", ":", raising=False)
    assert envvars.activate_tool_paths(root, dirs) is True
    written = windows["PATH"]
    assert written.split(";") == [str(dirs[0]), str(dirs[1])]
    assert envvars.activate_tool_paths(root, dirs) is False
