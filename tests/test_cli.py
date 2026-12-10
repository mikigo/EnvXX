from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from envxx import store
from envxx.cli import _match_selector, _split_target, main
from envxx.errors import UsageError


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    return tmp_path / "home"


def test_pipe_is_gone_recognises_epipe_and_windows_einval():
    from envxx.cli import _pipe_is_gone

    assert _pipe_is_gone(OSError(errno.EPIPE, "broken pipe"))
    # Windows reports a closed pipe as EINVAL, not EPIPE
    assert _pipe_is_gone(OSError(errno.EINVAL, "invalid argument")) == (os.name == "nt")
    assert not _pipe_is_gone(OSError(errno.ENOENT, "missing"))


def test_closed_pipe_exits_quietly(monkeypatch):
    # 'envxx --help | head' makes the writer hit a closed pipe mid-render;
    # that must not surface as a traceback
    from envxx import cli

    # Windows says EINVAL here, Unix says EPIPE; the test has to speak the
    # platform's dialect or it checks the wrong branch on one of them
    closed_pipe = errno.EINVAL if os.name == "nt" else errno.EPIPE

    def boom(*_args, **_kwargs):
        raise OSError(closed_pipe, "closed pipe")

    monkeypatch.setattr(cli, "_silence_streams", lambda: None)
    monkeypatch.setattr(cli, "app", boom)
    # the reader chose to stop early, so this is not a failure of the command
    assert cli.main(["--help"]) == 0


def test_other_oserrors_are_not_swallowed(monkeypatch):
    # a missing file must still blow up; only the closed-pipe shape is special
    from envxx import cli

    def boom(*_args, **_kwargs):
        raise OSError(errno.ENOENT, "missing")

    monkeypatch.setattr(cli, "app", boom)
    with pytest.raises(OSError):
        cli.main(["--help"])


def test_top_level_help_describes_each_tool(monkeypatch, capsys):
    # the command list used to read 'node runtimes' / 'claude builds', which
    # says nothing about where the thing comes from
    assert main([]) == 2
    printed = capsys.readouterr().out
    for spec_summary in (
        "python-build-standalone",
        "nodejs.org",
        "Open VSX",
        "MobaXterm",
    ):
        assert spec_summary in printed
    assert "node runtimes" not in printed
    assert "claude builds" not in printed


def test_no_args_shows_help_without_an_empty_error(capsys):
    # Typer's rich help goes to stdout, so click's NoArgsIsHelpError carries an
    # empty message; echoing it would print a stray 'error:' line
    assert main([]) == 2
    printed = capsys.readouterr()
    assert "Usage:" in printed.out
    assert "error" not in printed.err


def test_bare_subgroup_shows_help_without_an_empty_error(capsys):
    assert main(["node"]) == 2
    printed = capsys.readouterr()
    assert "Usage:" in printed.err or "Usage:" in printed.out
    assert "error:" not in printed.err


def test_unknown_subcommand_still_reports_the_error(capsys):
    assert main(["node", "nonsense"]) == 2
    assert "No such command" in capsys.readouterr().err


@pytest.mark.parametrize(
    "token,expected",
    [
        ("python3.11", ("python", "3.11")),
        ("python3", ("python", "3")),
        ("python3.11.9", ("python", "3.11.9")),
        ("py3.12", ("python", "3.12")),
        ("node22", ("node", "22")),
        ("node", None),
        ("python", None),
        ("nodejs22", ("node", "22")),
        ("python search", None),
        ("python3.11-m", None),
    ],
)
def test_match_selector(token, expected):
    matched = _match_selector(token)
    if expected is None:
        assert matched is None
    else:
        spec, query = matched
        assert (spec.name, query) == expected


@pytest.mark.parametrize(
    "target,expected",
    [
        ("node", ("node", None, None)),
        ("node@22", ("node", "22", None)),
        ("node@22:npm", ("node", "22", "npm")),
        ("node:npm", ("node", None, "npm")),
        ("python@3.11:pip", ("python", "3.11", "pip")),
    ],
)
def test_split_target(target, expected):
    assert _split_target(target) == expected


def test_run_without_target_errors():
    assert main(["run"]) == 1


def test_unknown_command_errors():
    assert main(["nope"]) == 2


def test_bare_runtime_goes_to_subcommands():
    # 'envxx node' must not try to execute node; it shows subcommand help.
    assert main(["node", "--help"]) == 0


def test_module_fallback_pip(tmp_path, monkeypatch):
    from envxx.platforms import Platform
    from envxx.providers.python_provider import PythonProvider
    from envxx.run import resolve_command

    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    venv = store.version_dir("python", "3.11.18", kind="runtime", scoped=False)
    venv.mkdir(parents=True)
    (venv / "python.exe").write_bytes(b"")

    provider = PythonProvider(Platform("windows", "x64"))
    exe, leading = resolve_command(provider, "3.11.18", "pip")
    assert exe.name == "python.exe"
    assert leading == ["-m", "pip"]


def test_copy_short_help_flag():
    # -h must work at every level, not just --help
    assert main(["-h"]) == 0
    assert main(["python", "-h"]) == 0
    assert main(["node", "-h"]) == 0
    assert main(["python", "search", "-h"]) == 0


def test_selector_does_not_match_subcommand_names():
    from envxx.cli import _match_selector

    for token in ("python", "node", "list", "search", "nodejs"):
        assert _match_selector(token) is None


def _stub_claude(monkeypatch, count=25):
    from envxx.platforms import Platform
    from envxx.providers.claude_provider import ClaudeProvider
    from envxx.providers.spec import VersionInfo

    versions = [VersionInfo(version=f"2.1.{n}") for n in range(count)]

    class Stub(ClaudeProvider):
        def _fetch_versions(self):
            return list(reversed(versions))

    monkeypatch.setattr("envxx.cli._provider", lambda spec: Stub(Platform("windows", "x64")))
    return versions


def test_claude_search_hides_versions_beyond_the_limit(monkeypatch, capsys):
    _stub_claude(monkeypatch, count=25)
    assert main(["claude", "search"]) == 0
    printed = capsys.readouterr()
    assert "2.1.24" in printed.out          # newest first
    assert "2.1.15" in printed.out
    assert "2.1.14" not in printed.out
    assert "15 more, use --all" in printed.err


def test_claude_search_all_shows_everything(monkeypatch, capsys):
    _stub_claude(monkeypatch, count=25)
    assert main(["claude", "search", "--all"]) == 0
    printed = capsys.readouterr()
    assert "2.1.0" in printed.out
    assert "more, use --all" not in printed.err


def test_runtime_search_is_newest_first(monkeypatch, capsys):
    from envxx.platforms import Platform
    from envxx.providers.node_provider import NodeProvider
    from envxx.providers.spec import VersionInfo

    class Stub(NodeProvider):
        def _fetch_versions(self):
            return [VersionInfo(version=v) for v in ("20.19.0", "22.14.0", "24.22.3")]

    monkeypatch.setattr("envxx.cli._provider", lambda spec: Stub(Platform("windows", "x64")))
    assert main(["node", "search"]) == 0
    out = capsys.readouterr().out
    assert out.index("24.22.3") < out.index("22.14.0") < out.index("20.19.0")


def test_search_hides_the_released_column_when_dates_are_missing(monkeypatch, capsys):
    from envxx.platforms import Platform
    from envxx.providers.claude_provider import ClaudeProvider
    from envxx.providers.spec import VersionInfo

    class Stub(ClaudeProvider):
        def _fetch_versions(self):
            return [VersionInfo(version="2.1.325"), VersionInfo(version="2.1.323")]

    monkeypatch.setattr("envxx.cli._provider", lambda spec: Stub(Platform("windows", "x64")))
    assert main(["claude", "search"]) == 0
    assert "released" not in capsys.readouterr().out


def test_search_shows_the_released_column_when_dates_exist(monkeypatch, capsys):
    from envxx.platforms import Platform
    from envxx.providers.node_provider import NodeProvider
    from envxx.providers.spec import VersionInfo

    class Stub(NodeProvider):
        def _fetch_versions(self):
            return [
                VersionInfo(version="22.14.0", released="2025-02-11"),
                VersionInfo(version="20.19.0", released="2025-03-24"),
            ]

    monkeypatch.setattr("envxx.cli._provider", lambda spec: Stub(Platform("windows", "x64")))
    assert main(["node", "search"]) == 0
    printed = capsys.readouterr().out
    assert "released" in printed
    assert "2025-02-11" in printed


def test_search_omits_blank_dates_when_other_rows_have_them(monkeypatch, capsys):
    from envxx.platforms import Platform
    from envxx.providers.node_provider import NodeProvider
    from envxx.providers.spec import VersionInfo

    class Stub(NodeProvider):
        def _fetch_versions(self):
            return [
                VersionInfo(version="22.14.0", released="2025-02-11"),
                VersionInfo(version="20.19.0", released=None),
            ]

    monkeypatch.setattr("envxx.cli._provider", lambda spec: Stub(Platform("windows", "x64")))
    assert main(["node", "search"]) == 0
    printed = capsys.readouterr().out
    assert "released" in printed
    assert "20.19.0" in printed


def test_app_tools_expose_rm_and_update():
    from envxx.cli import app

    group = next(g for g in app.registered_groups if g.name == "claude")
    names = {command.name for command in group.typer_instance.registered_commands}
    assert {"install", "uninstall", "rm", "update", "search", "list", "where"} <= names


def test_runtime_tools_have_no_app_only_commands():
    from envxx.cli import app

    group = next(g for g in app.registered_groups if g.name == "node")
    names = {command.name for command in group.typer_instance.registered_commands}
    assert "update" not in names
    assert "rm" not in names


def test_cc_switch_is_registered_as_an_app():
    from envxx.cli import app

    group = next(g for g in app.registered_groups if g.name == "cc-switch")
    names = {command.name for command in group.typer_instance.registered_commands}
    assert {"install", "uninstall", "rm", "update", "search", "list", "where"} <= names


def test_cc_switch_selector_runs_a_pinned_version():
    # apps declare selector prefixes too, so 'cc-switch4.0' runs 4.0.x
    from envxx.cli import _match_selector

    matched = _match_selector("cc-switch4.0")
    assert matched is not None
    spec, query = matched
    assert spec.name == "cc-switch"
    assert query == "4.0"
    assert _match_selector("cc-switch") is None


def test_claude_flag_run_dispatches_to_the_binary(monkeypatch):
    from envxx.cli import _dispatch_run

    calls = []
    monkeypatch.setattr("envxx.cli._provider", lambda spec: type(
        "P", (), {"spec": spec, "resolve": lambda self, q: "2.1.325"}
    )())
    monkeypatch.setattr("envxx.cli.runner.run", lambda p, v, a, entrypoint=None, scope=None: calls.append((v, a, entrypoint)) or 0)
    monkeypatch.setattr("envxx.cli.store.installed_versions", lambda name, kind="app", scoped=False: ["2.1.325"])

    assert _dispatch_run("claude", ["--version"]) == 0
    assert calls == [("2.1.325", ["--version"], None)]


@pytest.mark.parametrize(
    "token,rest,expected_entry,expected_args",
    [
        # 'npm' is a sibling launcher, not an argument to node
        ("node22", ["npm", "run", "dev"], "npm", ["run", "dev"]),
        ("node22", ["npx", "create-vite"], "npx", ["create-vite"]),
        # a script path is an argument, and so is a flag
        ("node22", ["script.js"], None, ["script.js"]),
        ("node22", ["-v"], None, ["-v"]),
        # 'node' itself is the default, so it stays out of the way
        ("node22", ["node", "x.js"], None, ["node", "x.js"]),
    ],
)
def test_dispatch_run_reads_a_launcher_before_the_default(
    monkeypatch, token, rest, expected_entry, expected_args
):
    from envxx.cli import _dispatch_run

    calls = []
    monkeypatch.setattr("envxx.cli._provider", lambda spec: type(
        "P", (), {"spec": spec, "resolve": lambda self, q: "22.23.5"}
    )())
    monkeypatch.setattr(
        "envxx.cli.runner.run",
        lambda p, v, a, entrypoint=None, scope=None: calls.append((v, a, entrypoint)) or 0,
    )
    monkeypatch.setattr("envxx.cli.store.installed_versions", lambda name, kind="app", scoped=False: ["22.23.5"])

    assert _dispatch_run(token, rest) == 0
    assert calls == [("22.23.5", expected_args, expected_entry)]


def test_python_entrypoint_shorthand(monkeypatch):
    # 'envxx python3.11 pip install x' should hit pip, not 'python pip install x'
    from envxx.cli import _dispatch_run

    calls = []
    monkeypatch.setattr("envxx.cli._provider", lambda spec: type(
        "P", (), {"spec": spec, "resolve": lambda self, q: "3.11.18"}
    )())
    monkeypatch.setattr(
        "envxx.cli.runner.run",
        lambda p, v, a, entrypoint=None, scope=None: calls.append((v, a, entrypoint)) or 0,
    )
    monkeypatch.setattr("envxx.cli.store.installed_versions", lambda name, kind="app", scoped=False: ["3.11.18"])

    assert _dispatch_run("python3.11", ["pip", "install", "requests"]) == 0
    assert calls == [("3.11.18", ["install", "requests"], "pip")]


def _force_platform(monkeypatch, os_name: str) -> None:
    """Pin the host platform so a test can lay out either runtime.

    The lookup itself branches on the platform (Scripts/name.exe against
    bin/name), so a test that only ever writes one layout passes on Windows
    and fails on Linux.
    """
    from envxx.platforms import Platform

    monkeypatch.setattr(
        "envxx.cli.detect_platform", lambda: Platform(os_name, "x64")
    )


@pytest.mark.parametrize(
    "os_name,script_dir,script_name",
    [
        ("windows", "Scripts", "envxx.exe"),
        ("linux", "bin", "envxx"),
    ],
)
def test_console_script_installed_by_pip_is_found(
    tmp_path, monkeypatch, os_name, script_dir, script_name
):
    # 'envxx python3.11 pip install -e .' then 'envxx python3.11 envxx' used to
    # hand 'envxx' to python as a script path, which died with Errno 2
    from envxx.cli import _dispatch_run

    _force_platform(monkeypatch, os_name)

    version = "3.11.18"
    root = store.version_dir("python", version, kind="runtime", scoped=False)
    (root / script_dir).mkdir(parents=True)
    (root / script_dir / script_name).write_bytes(b"")

    calls = []
    monkeypatch.setattr(
        "envxx.cli.runner.run",
        lambda p, v, a, entrypoint=None, scope=None: calls.append((v, a, entrypoint)) or 0,
    )
    monkeypatch.setattr("envxx.cli.store.installed_versions", lambda name, kind="app", scoped=False: [version])

    assert _dispatch_run("python3.11", ["envxx", "--version"]) == 0
    assert calls == [(version, ["--version"], "envxx")]


@pytest.mark.parametrize(
    "os_name,script_dir,script_name",
    [
        ("windows", "Scripts", "black.exe"),
        ("linux", "bin", "black"),
    ],
)
def test_a_name_that_is_not_a_console_script_stays_an_argument(
    tmp_path, monkeypatch, os_name, script_dir, script_name
):
    # an ordinary script path must still reach python untouched
    from envxx.cli import _match_selector, _provider, _split_entrypoint

    _force_platform(monkeypatch, os_name)

    version = "3.11.18"
    root = store.version_dir("python", version, kind="runtime", scoped=False)
    (root / script_dir).mkdir(parents=True)
    (root / script_dir / script_name).write_bytes(b"")

    spec, _ = _match_selector("python3.11")
    provider = _provider(spec)
    entry, args = _split_entrypoint(provider, version, ["script.py", "-v"])
    assert entry is None
    assert args == ["script.py", "-v"]

    entry, args = _split_entrypoint(provider, version, ["black", "--check", "."])
    assert entry == "black"
    assert args == ["--check", "."]


def test_script_lookup_refuses_names_that_climb_out(tmp_path):
    version = "3.11.18"
    root = store.version_dir("python", version, kind="runtime", scoped=False)
    (root / "Scripts").mkdir(parents=True)
    # a file placed outside the runtime must not be reachable by name
    (root.parent / "outside.exe").write_bytes(b"")

    from envxx.cli import _match_selector, _provider, _split_entrypoint

    spec, _ = _match_selector("python3.11")
    provider = _provider(spec)

    for name in ("../outside", "..\\outside", "Scripts/envxx", "/etc/passwd"):
        assert provider.script_path(version, name) is None
        entry, args = _split_entrypoint(provider, version, [name])
        assert entry is None
        assert args == [name]


def test_missing_console_script_names_the_fix(tmp_path, monkeypatch):
    from envxx.platforms import Platform
    from envxx.providers.python_provider import PythonProvider
    from envxx.run import resolve_command

    version = "3.11.18"
    root = store.version_dir("python", version, kind="runtime", scoped=False)
    root.mkdir(parents=True)
    (root / "python.exe").write_bytes(b"")

    provider = PythonProvider(Platform("windows", "x64"))
    with pytest.raises(Exception) as caught:
        resolve_command(provider, version, "nosuch")
    assert "pip install nosuch" in str(caught.value)


# -- selector in front of a management command -------------------------------
@pytest.mark.parametrize(
    "argv,expected",
    [
        # the reported bug: install succeeded, then python was asked to run a
        # script called 'install'
        (["python3.12", "install"], ["python", "install", "3.12"]),
        (["python3.12", "install", "--force"], ["python", "install", "3.12", "--force"]),
        (["python3.12", "uninstall", "-y"], ["python", "uninstall", "3.12", "-y"]),
        (["python3.12", "where"], ["python", "where", "3.12"]),
        # list and search scope over everything, so the version means nothing
        (["python3.12", "list"], ["python", "list"]),
        (["python3.12", "search", "--all"], ["python", "search", "--all"]),
        (["node22", "update"], ["node", "update"]),
    ],
)
def test_a_selector_before_a_command_manages_instead_of_running(
    monkeypatch, argv, expected
):
    from envxx import cli

    seen = {}

    def fake_app(args, standalone_mode=True):
        seen["argv"] = list(args)

    monkeypatch.setattr(cli, "app", fake_app)
    assert cli.main(argv) == 0
    assert seen["argv"] == expected


def test_a_selector_before_a_script_still_runs_it(monkeypatch):
    from envxx import cli

    calls = []
    monkeypatch.setattr(
        cli.runner, "run",
        lambda p, v, a, entrypoint=None, scope=None: calls.append((v, a, entrypoint)) or 0,
    )
    monkeypatch.setattr(
        "envxx.cli._ensure_installed",
        lambda provider, query, global_=False: ("3.12.16", "project"),
    )

    assert cli.main(["python3.12", "script.py", "--flag"]) == 0
    assert calls == [("3.12.16", ["script.py", "--flag"], None)]


# -- version -----------------------------------------------------------------
def test_version_flag_reports_the_package_version(capsys):
    from envxx import __version__ as package_version

    assert main(["--version"]) == 0
    printed = capsys.readouterr().out.strip()
    assert printed == f"envxx {package_version}"


def test_short_version_flag_is_equivalent(capsys):
    from envxx import __version__ as package_version

    assert main(["-V"]) == 0
    assert capsys.readouterr().out.strip() == f"envxx {package_version}"


def test_version_does_not_reach_a_tool(monkeypatch):
    # 'envxx --version' answers for envxx; only 'envxx <tool> -v' reaches a tool
    from envxx import cli

    calls = []
    monkeypatch.setattr(
        cli.runner, "run",
        lambda p, v, a, entrypoint=None, scope=None: calls.append((v, a, entrypoint)) or 0,
    )
    assert cli.main(["--version"]) == 0
    assert calls == []


def test_the_version_is_declared_once():
    """pyproject must read the version from the package, not restate it."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    text = (root / "pyproject.toml").read_text(encoding="utf-8")

    assert 'dynamic = ["version"]' in text
    assert '[tool.hatch.version]' in text
    # a hardcoded [project] version would drift from envxx.__version__
    assert "\nversion = " not in text.split("[tool.hatch.version]")[0]


# -- release consistency -----------------------------------------------------
def _git_tags(root) -> list[str]:
    import subprocess

    result = subprocess.run(
        ["git", "tag", "--list", "v*"],
        cwd=root, capture_output=True, text=True,
    )
    if result.returncode != 0:
        pytest.skip("not a git checkout")
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def test_the_version_is_not_behind_the_newest_tag():
    """__version__ may lead the newest tag by a bump, never trail it.

    Between "bump the version" and "create the tag" the two differ on
    purpose, so an equality check would fail during that window. What must
    never happen is the reverse: a tag released for 1.6.0 while the code
    still says 1.5.0, which is what CI rejects and what this catches early.
    """
    from envxx import __version__

    root = Path(__file__).resolve().parent.parent
    tags = _git_tags(root)
    if not tags:
        pytest.skip("no release tags yet")

    from envxx.versions import version_key

    newest = max(tags, key=lambda t: version_key(t.lstrip("v")))
    assert version_key(__version__) >= version_key(newest.lstrip("v")), (
        f"newest tag is {newest} but __version__ is {__version__}; "
        f"the code is behind a published release"
    )


def test_release_script_is_committed_executable():
    """scripts/release.sh derives the tag from __version__, removing the copy.

    The mode recorded in git is what matters: Windows cannot set the bit on
    disk, so checking os.access here would skip the assertion exactly where
    the file is written, and only CI would notice the script is not runnable.
    """
    import subprocess

    root = Path(__file__).resolve().parent.parent
    assert (root / "scripts" / "release.sh").is_file()

    result = subprocess.run(
        ["git", "ls-files", "-s", "scripts/release.sh"],
        cwd=root, capture_output=True, text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        pytest.skip("not a git checkout")
    mode = result.stdout.split()[0]
    assert mode == "100755", (
        f"release.sh is committed as {mode}, not 100755; "
        f"run 'git update-index --chmod=+x scripts/release.sh'"
    )


def test_the_linux_spec_is_tracked_by_git():
    """A file the build needs has to be in the checkout, not just the tree.

    .gitignore carries PyInstaller's stock '*.spec' rule, which silently
    excluded scripts/envxx-linux.spec. It built locally — the file was on
    disk — and the first CI run after the tag found no spec at all, because
    'git add -A' had done nothing. The tests read the working tree, so only a
    check against git can see this.
    """
    import subprocess

    root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        ["git", "ls-files", "scripts/envxx-linux.spec"],
        cwd=root, capture_output=True, text=True,
    )
    if result.returncode != 0:
        pytest.skip("not a git checkout")
    assert result.stdout.strip(), (
        "scripts/envxx-linux.spec is not committed; .gitignore's '*.spec' "
        "rule covers it, so check 'git status --short' before tagging"
    )
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "scripts/envxx-linux.spec"],
        cwd=root, capture_output=True,
    )
    assert ignored.returncode == 1, "the spec is still matched by an ignore rule"


def test_the_workflow_checks_the_tag_against_the_version():
    """A forgotten bump must fail CI before anything is published."""
    root = Path(__file__).resolve().parent.parent
    workflow = (root / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )

    assert "envxx.__version__" in workflow
    # the check has to run on tag pushes only; a manual run has no tag to compare
    assert "startsWith(github.ref, 'refs/tags/')" in workflow


def test_the_build_passes_pyinstaller_an_absolute_shim_path():
    """--specpath makes every relative path in --add-data resolve against the
    spec directory, not the working directory.

    The build step named the shim relatively while also writing the spec into
    build/, so PyInstaller looked for build/envxx/data/envxx-shim.exe. That
    file does not exist, and all six platform builds failed on it — after the
    tests had already gone green, which is why the tag shipped nothing.
    """
    root = Path(__file__).resolve().parent.parent
    workflow = (root / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    build_step = workflow.split("- name: build", 1)[1].split("- name:", 1)[0]

    add_data = [
        line.strip()
        for line in build_step.splitlines()
        if "--add-data" in line
    ]
    assert add_data, "the build no longer ships the shim binary"
    for line in add_data:
        assert "$GITHUB_WORKSPACE/" in line or line.startswith("/"), (
            "a relative --add-data path is resolved against --specpath, "
            f"not the checkout: {line}"
        )
    # the flag and the value have to stay on the same line for '>' folding
    assert "envxx/data/envxx-shim.exe:envxx/data" in add_data[0]


def test_the_linux_build_does_not_use_the_runner_python():
    """A Linux binary packaged by the runner's own interpreter demands the
    runner image's glibc.

    actions/setup-python installs a python-build-standalone built against the
    image, so on a 22.04 runner the bundled libpython requires GLIBC_2.35.
    The binary then aborts on any older glibc before it can print a word:

      Failed to load Python shared library '.../libpython3.12.so.1.0':
      /lib/x86_64-linux-gnu/libm.so.6: version `GLIBC_2.35' not found

    Kylin V10 SP1 ships glibc 2.31, which is why 2.1.0 never ran there. The
    Linux jobs therefore download a pinned python-build-standalone (glibc
    2.17) and build with that. Nothing in the source can assert the floor, so
    this reads the workflow instead: a regression here is invisible until
    someone on an older distro runs the release.
    """
    root = Path(__file__).resolve().parent.parent
    workflow = (root / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )

    def step(name):
        """The text of one step in the build job, up to the next one."""
        assert f"\n      - name: {name}\n" in workflow, f"no {name!r} step"
        body = workflow.split(f"\n      - name: {name}\n", 1)[1]
        return body.split("\n      - name:", 1)[0]

    builder = step("linux builder")
    assert "python-build-standalone" in builder
    # a floating tag would let a rebuild move the floor back up silently
    assert "PBS_TAG:" in builder and "PBS_VERSION:" in builder
    assert "sha256sum -c" in builder, "the downloaded interpreter is unverified"

    # the pin has to be the interpreter the build actually uses
    for name in ("install", "build"):
        body = step(name)
        assert "ENVXX_BUILD_PYTHON" in body, (
            f"{name!r} would run with the runner's interpreter"
        )
        assert "-m PyInstaller" in body or name != "build", (
            "the PyInstaller script in PATH may belong to another interpreter"
        )

    # the floor is measured on the artifact, because the runner cannot run it
    # against an older glibc to prove it
    floor = step("glibc floor")
    assert "CArchiveReader" in floor and "GLIBC_" in floor, (
        "nothing checks the glibc floor before the artifact is published"
    )
    # the check has to name the limit it enforces, not just print a number
    assert "LIMIT = (2, 17)" in floor


def test_the_linux_spec_excludes_system_libraries():
    """A packed libgcc put a 2.35 floor on a binary built for 2.17.

    pydantic_core needs libgcc_s.so.1, and PyInstaller resolves it to the
    build host's copy under /usr/lib. On the 22.04 runner that copy requires
    GLIBC_2.35, so the release that fixed the interpreter floor still failed
    its own floor check — the check caught it before anything shipped.

    Packing it is wrong twice over: the library is present on every glibc
    system, and _MEIPASS goes on LD_LIBRARY_PATH for child processes, so the
    copy shadows the real libgcc for every runtime envxx launches. A build
    that did not exclude it made 'envxx node22' load the runner's libgcc.

    The spec is the only place the call can live, so this file is the guard.
    """
    root = Path(__file__).resolve().parent.parent
    spec = (root / "scripts" / "envxx-linux.spec").read_text(encoding="utf-8")

    # a comment mentioning the call must not satisfy this
    calls = [
        line.strip()
        for line in spec.splitlines()
        if line.strip().startswith("a.exclude_system_libraries(")
    ]
    assert calls, "the Linux build packs the host's system libraries"
    assert calls == ["a.exclude_system_libraries()"], (
        "an exception list would let libgcc back in: %r" % (calls,)
    )

    # libpython lives outside /usr/lib (it comes from the pinned interpreter)
    # and has to travel with the binary; the default rule keeps '*python*'
    assert "python-build-standalone" in spec

    # the entry point and the shim have to resolve against the spec's own
    # directory, which is what made --add-data fail when --specpath moved it
    assert "SPECPATH" in spec
    assert '"envxx", "data", "envxx-shim.exe"' in spec

    workflow = (root / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    build_step = workflow.split("- name: build", 1)[1].split("- name:", 1)[0]
    assert "scripts/envxx-linux.spec" in build_step, (
        "the spec exists but the Linux build ignores it"
    )


# -- help grouping -----------------------------------------------------------
def test_help_splits_commands_into_panels(capsys):
    """A flat list of twenty tools hides which ones install a runtime."""
    from envxx.cli import (
        PANEL_APP,
        PANEL_INSTALLER,
        PANEL_MANAGE,
        PANEL_RUNTIME,
    )

    main(["--help"])
    printed = capsys.readouterr().out

    for panel in (PANEL_MANAGE, PANEL_RUNTIME, PANEL_APP, PANEL_INSTALLER):
        assert panel in printed, f"missing panel: {panel}"


def test_each_tool_lands_in_the_panel_matching_its_kind():
    from envxx.cli import (
        PANEL_APP,
        PANEL_INSTALLER,
        PANEL_RUNTIME,
        _panel_for,
    )
    from envxx.providers import tool_specs

    panels = {spec.name: _panel_for(spec) for spec in tool_specs()}

    # runtimes and the two application shapes must not share a panel
    assert panels["python"] == PANEL_RUNTIME
    assert panels["node"] == PANEL_RUNTIME
    assert panels["claude"] == PANEL_APP
    assert panels["git"] == PANEL_INSTALLER
    assert panels["vscode"] == PANEL_INSTALLER


def test_manage_commands_are_not_listed_as_tools():
    """set_env and the rest belong to envxx, not to any provider."""
    from envxx.providers import tool_specs

    names = {spec.name for spec in tool_specs()}
    for command in ("set-env", "set-path", "bin"):
        assert command not in names


def _stub_rust(monkeypatch, count=25):
    from envxx.platforms import Platform
    from envxx.providers.rust_provider import RustProvider
    from envxx.providers.spec import VersionInfo

    versions = [VersionInfo(version=f"1.{n}.0") for n in range(count)]

    class Stub(RustProvider):
        def _fetch_versions(self):
            return list(reversed(versions))

    monkeypatch.setattr("envxx.cli._provider", lambda spec: Stub(Platform("windows", "x64")))
    return versions


def test_rust_search_stops_at_ten_rows(monkeypatch, capsys):
    # a runtime whose catalogue is long enough to bury the newest versions
    _stub_rust(monkeypatch, count=25)
    assert main(["rust", "search"]) == 0
    printed = capsys.readouterr()
    assert "1.24.0" in printed.out           # newest first
    assert "1.15.0" in printed.out
    assert "1.14.0" not in printed.out
    assert "15 more, use --all" in printed.err


def test_rust_search_all_shows_the_whole_catalogue(monkeypatch, capsys):
    _stub_rust(monkeypatch, count=25)
    assert main(["rust", "search", "--all"]) == 0
    printed = capsys.readouterr()
    assert "1.0.0" in printed.out
    assert "more, use --all" not in printed.err


def test_a_runtime_without_a_search_limit_lists_everything(monkeypatch, capsys):
    # only a spec that asks for a cap gets one; Go is long but uncapped today
    from envxx.platforms import Platform
    from envxx.providers.go_provider import GoProvider
    from envxx.providers.spec import VersionInfo

    class Stub(GoProvider):
        def _fetch_versions(self):
            return [VersionInfo(version=f"1.{n}.0") for n in range(15)]

    monkeypatch.setattr("envxx.cli._provider", lambda spec: Stub(Platform("windows", "x64")))
    assert main(["go", "search"]) == 0
    printed = capsys.readouterr()
    assert "more, use --all" not in printed.err


# -- project and global scope ------------------------------------------------
def _store_with(root: Path, kind: str, tool: str, version: str) -> Path:
    folder = root / kind / tool / version
    folder.mkdir(parents=True)
    return folder


def test_install_defaults_to_the_project(tmp_path, monkeypatch):
    from envxx import install as installer

    work = tmp_path / "proj"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.delenv(store.HOME_ENV, raising=False)
    monkeypatch.setattr(store.Path, "home", classmethod(lambda cls: tmp_path / "user"))

    seen: list[str] = []

    def fake_install(provider, version, *, quiet=False, scope=None, update=False):
        seen.append(scope)
        return store.install_root("runtime", scope == "project") / "runtime" / "x"

    monkeypatch.setattr(installer, "install", fake_install)
    monkeypatch.setattr(installer, "cached_versions", lambda provider: [])
    monkeypatch.setattr("envxx.cli._provider", lambda spec: type(
        "P", (), {"spec": spec, "resolve": lambda self, q: "3.12.9"}
    )())

    from envxx.cli import main

    assert main(["python", "install", "3.12"]) == 0
    assert seen == ["project"]

    assert main(["python", "install", "3.12", "-g"]) == 0
    assert seen == ["project", "global"]


def test_run_installs_a_cached_archive_without_the_catalogue(tmp_path, monkeypatch):
    from envxx import install as installer
    from envxx.cli import _ensure_installed
    from envxx.platforms import Platform
    from envxx.providers.python_provider import PythonProvider

    home = tmp_path / "home"
    monkeypatch.setenv(store.HOME_ENV, str(home))
    downloads = home / "downloads"
    downloads.mkdir(parents=True)
    (downloads / (
        "cpython-3.10.22+20261009-x86_64-pc-windows-msvc-install_only.tar.gz"
    )).write_bytes(b"cached")

    provider = PythonProvider(Platform("windows", "x64"))

    def no_catalogue():
        raise AssertionError("the catalogue must not be queried")

    monkeypatch.setattr(provider, "search", no_catalogue)
    calls = []
    monkeypatch.setattr(
        installer,
        "install",
        lambda p, v, *, scope=None, update=False, quiet=False:
            calls.append((v, scope, update)) or home / "runtime",
    )

    assert _ensure_installed(provider, "3.10") == ("3.10.22", "project")
    assert calls == [("3.10.22", "project", False)]


def test_install_update_looks_past_a_cached_version(tmp_path, monkeypatch):
    from envxx import cli
    from envxx import install as installer

    calls = []
    fake = type("S", (), {
        "sweep_stale": staticmethod(lambda: None),
        "notice": staticmethod(lambda: None),
    })
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", fake)

    class Provider:
        def __init__(self, spec):
            self.spec = spec

        def cached_plans(self, names):
            return {"3.10.22": object()}

        def resolve(self, query):
            return "3.10.30"

    monkeypatch.setattr(cli, "_provider", lambda spec: Provider(spec))
    monkeypatch.setattr(
        installer,
        "install",
        lambda p, v, *, scope=None, update=False, quiet=False:
            calls.append((v, update)) or tmp_path,
    )

    assert cli.main(["python", "install", "3.10"]) == 0
    assert cli.main(["python", "install", "3.10", "-U"]) == 0
    assert calls == [("3.10.22", False), ("3.10.30", True)]

    # an installed version outranks the cache, which outranks the catalogue
    (tmp_path / "home" / "runtime" / "python" / "3.10.30").mkdir(parents=True)
    assert cli.main(["python", "install", "3.10"]) == 0
    assert calls[-1] == ("3.10.30", False)


def test_app_install_with_no_version_still_asks_for_the_latest(monkeypatch):
    from envxx import cli
    from envxx import install as installer

    calls = []
    fake = type("S", (), {
        "sweep_stale": staticmethod(lambda: None),
        "notice": staticmethod(lambda: None),
    })
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", fake)

    class Provider:
        def __init__(self, spec):
            self.spec = spec

        def resolve(self, query):
            return "2.6.0"

    monkeypatch.setattr(cli, "_provider", lambda spec: Provider(spec))
    monkeypatch.setattr(
        installer,
        "install",
        lambda p, v, *, scope=None, update=False, quiet=False:
            calls.append((v, update)) or Path("."),
    )

    # applications are single-version: 'install' without a version means the
    # newest release, not whatever happens to be installed
    assert cli.main(["opencode", "install"]) == 0
    assert calls == [("2.6.0", False)]


def test_run_prefers_the_project_copy_then_the_global_one(tmp_path, monkeypatch):
    from envxx.cli import _ensure_installed
    from envxx.platforms import Platform
    from envxx.providers.python_provider import PythonProvider

    work = tmp_path / "proj"
    home = work / store.PROJECT_DIR
    home.mkdir(parents=True)
    (home / store.MARKER).write_text("{}", encoding="utf-8")
    _store_with(home, "runtime", "python", "3.11.18")
    _store_with(tmp_path / "user" / store.PROJECT_DIR, "runtime", "python", "3.12.9")
    monkeypatch.chdir(work)
    monkeypatch.delenv(store.HOME_ENV, raising=False)
    monkeypatch.setattr(store.Path, "home", classmethod(lambda cls: tmp_path / "user"))

    provider = PythonProvider(Platform("windows", "x64"))
    provider._versions = []

    # a checkout that installed its own copy did so deliberately
    assert _ensure_installed(provider, "3") == ("3.11.18", "project")
    # --global ignores it
    assert _ensure_installed(provider, "3", global_=True) == ("3.12.9", "global")


def test_a_run_with_no_project_copy_falls_back_to_global(tmp_path, monkeypatch):
    from envxx.cli import _ensure_installed
    from envxx.platforms import Platform
    from envxx.providers.python_provider import PythonProvider

    work = tmp_path / "proj"
    home = work / store.PROJECT_DIR
    home.mkdir(parents=True)
    (home / store.MARKER).write_text("{}", encoding="utf-8")
    _store_with(tmp_path / "user" / store.PROJECT_DIR, "runtime", "python", "3.12.9")
    monkeypatch.chdir(work)
    monkeypatch.delenv(store.HOME_ENV, raising=False)
    monkeypatch.setattr(store.Path, "home", classmethod(lambda cls: tmp_path / "user"))

    provider = PythonProvider(Platform("windows", "x64"))
    provider._versions = []

    # a global runtime already on the machine is not downloaded a second time
    assert _ensure_installed(provider, None) == ("3.12.9", "global")


def test_global_flag_before_the_tool_is_understood(monkeypatch):
    from envxx import cli

    calls = []
    monkeypatch.setattr(
        cli, "_dispatch_run",
        lambda token, rest, global_=False: calls.append((token, rest, global_)) or 0,
    )
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", type(
        "S", (), {"sweep_stale": staticmethod(lambda: None)}
    ))

    assert cli.main(["-g", "python3.11", "x.py"]) == 0
    assert calls == [("python3.11", ["x.py"], True)]


def test_global_flag_after_the_tool_is_understood(monkeypatch):
    from envxx import cli

    calls = []
    monkeypatch.setattr(
        cli, "_dispatch_run",
        lambda token, rest, global_=False: calls.append((token, rest, global_)) or 0,
    )
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", type(
        "S", (), {"sweep_stale": staticmethod(lambda: None)}
    ))

    assert cli.main(["python3.11", "-g", "x.py"]) == 0
    assert calls == [("python3.11", ["x.py"], True)]


def test_a_tool_flag_that_is_not_global_is_passed_through(monkeypatch):
    from envxx import cli

    calls = []
    monkeypatch.setattr(
        cli, "_dispatch_run",
        lambda token, rest, global_=False: calls.append((token, rest, global_)) or 0,
    )
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", type(
        "S", (), {"sweep_stale": staticmethod(lambda: None)}
    ))

    # past the first argument, '-v' belongs to the tool
    assert cli.main(["node22", "-v"]) == 0
    assert calls == [("node22", ["-v"], False)]


def test_global_flag_reaches_a_manage_command(monkeypatch):
    """Manage commands are parsed by Typer, so the flag must survive in argv."""
    from envxx import cli

    seen = []
    fake = type("S", (), {
        "sweep_stale": staticmethod(lambda: None),
        "notice": staticmethod(lambda: None),
    })
    monkeypatch.setattr(
        cli, "app",
        lambda args=None, standalone_mode=True: seen.append(list(args)) or 0,
    )
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", fake)

    assert cli.main(["-g", "node", "list"]) == 0
    assert cli.main(["node", "-g", "install", "22"]) == 0
    assert seen == [
        ["node", "list", "-g"],
        ["node", "install", "-g", "22"],
    ]


def test_init_creates_a_manifest(tmp_path, monkeypatch, capsys):
    from envxx import cli, project

    root = tmp_path / "repo"
    root.mkdir()
    (root / ".python-version").write_text("3.11.9\n", encoding="utf-8")
    monkeypatch.chdir(root)
    fake = type(
        "S",
        (),
        {
            "sweep_stale": staticmethod(lambda: None),
            "notice": staticmethod(lambda: None),
        },
    )
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", fake)

    assert cli.main(["init"]) == 0
    manifest = project.load_manifest(root)
    assert manifest.runtimes == {"python": "3.11.9"}
    assert not (root / ".envxx").exists()
    assert not (root / "envxx.lock").exists()
    assert "envxx sync" in capsys.readouterr().out
def test_init_accepts_explicit_runtime_flags(tmp_path, monkeypatch):
    from envxx import cli, project

    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    fake = type(
        "S",
        (),
        {
            "sweep_stale": staticmethod(lambda: None),
            "notice": staticmethod(lambda: None),
        },
    )
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", fake)

    assert cli.main(["init", "--python", "3.11", "--node", "22"]) == 0
    assert project.load_manifest(root).runtimes == {
        "python": "3.11",
        "node": "22",
    }
def test_init_refuses_to_overwrite_without_force(tmp_path, monkeypatch):
    from envxx import cli, project

    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    fake = type(
        "S",
        (),
        {
            "sweep_stale": staticmethod(lambda: None),
            "notice": staticmethod(lambda: None),
        },
    )
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", fake)

    assert cli.main(["init", "--python", "3.11"]) == 0
    assert cli.main(["init", "--python", "3.12"]) == 1
    assert cli.main(["init", "--force", "--python", "3.12"]) == 0
    assert project.load_manifest(root).runtimes == {"python": "3.12"}
def test_sync_command_wires_to_the_project(tmp_path, monkeypatch, capsys):
    from envxx import cli

    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(cli.project, "find_project", lambda: root)
    monkeypatch.setattr(
        cli.project,
        "sync",
        lambda root, *, locked=False, offline=False, update=False: {
            "python": "3.11.18"
        },
    )
    fake = type(
        "S",
        (),
        {
            "sweep_stale": staticmethod(lambda: None),
            "notice": staticmethod(lambda: None),
        },
    )
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", fake)

    assert cli.main(["sync"]) == 0
    assert "python 3.11.18" in capsys.readouterr().out
def test_status_command_returns_one_on_drift(tmp_path, monkeypatch, capsys):
    from envxx import cli

    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(cli.project, "find_project", lambda: root)
    monkeypatch.setattr(
        cli.project,
        "load_manifest",
        lambda root: cli.project.Manifest(
            root=root,
            name="proj",
            runtimes={},
            env={},
            config={},
            tasks={},
        ),
    )
    monkeypatch.setattr(cli.deps, "status", lambda root, manifest, recorded: ([], True))
    monkeypatch.setattr(
        cli.project,
        "status",
        lambda root: (
            [
                {
                    "tool": "python",
                    "requested": "3.11",
                    "locked": "3.11.18",
                    "project": "-",
                    "global": "-",
                    "state": "not installed",
                }
            ],
            False,
        ),
    )
    fake = type(
        "S",
        (),
        {
            "sweep_stale": staticmethod(lambda: None),
            "notice": staticmethod(lambda: None),
        },
    )
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", fake)

    assert cli.main(["status"]) == 1
    capsys.readouterr()
    assert cli.main(["status", "--json"]) == 1
    import json

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["runtimes"][0]["state"] == "not installed"
def test_exec_command_forwards_args_and_returns_the_status(tmp_path, monkeypatch):
    from envxx import cli

    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(cli.project, "find_project", lambda: root)
    seen = []
    monkeypatch.setattr(
        cli.project,
        "run_in_project",
        lambda root, args, offline=False: seen.append(args) or 42,
    )
    fake = type(
        "S",
        (),
        {
            "sweep_stale": staticmethod(lambda: None),
            "notice": staticmethod(lambda: None),
        },
    )
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", fake)

    assert cli.main(["exec", "--", "echo", "hi"]) == 42
    assert seen == [["echo", "hi"]]
def test_task_command_lists_and_runs(tmp_path, monkeypatch, capsys):
    from envxx import cli

    root = tmp_path / "proj"
    root.mkdir()
    manifest = cli.project.Manifest(
        root=root,
        name="proj",
        runtimes={"python": "3.11"},
        env={},
        config={},
        tasks={"test": {"cmd": "pytest -q", "env": {}}},
    )
    monkeypatch.setattr(cli.project, "find_project", lambda: root)
    monkeypatch.setattr(cli.project, "load_manifest", lambda root: manifest)
    monkeypatch.setattr(cli.project, "run_task", lambda root, name, offline=False: 7)
    fake = type(
        "S",
        (),
        {
            "sweep_stale": staticmethod(lambda: None),
            "notice": staticmethod(lambda: None),
        },
    )
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", fake)

    assert cli.main(["task"]) == 0
    assert "pytest -q" in capsys.readouterr().out
    assert cli.main(["task", "test"]) == 7
def test_shell_command_returns_the_shell_status(tmp_path, monkeypatch):
    from envxx import cli

    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(cli.project, "find_project", lambda: root)
    monkeypatch.setattr(cli.project, "run_shell", lambda root, offline=False: 9)
    fake = type(
        "S",
        (),
        {
            "sweep_stale": staticmethod(lambda: None),
            "notice": staticmethod(lambda: None),
        },
    )
    monkeypatch.setattr(cli, "_migrate_any_store", lambda: None)
    monkeypatch.setattr(cli, "selfupdate", fake)

    assert cli.main(["shell"]) == 9
def test_a_manifest_project_does_not_fall_back_to_a_global_runtime(
    tmp_path, monkeypatch
):
    from envxx import install as installer
    from envxx.cli import _ensure_installed
    from envxx.platforms import Platform
    from envxx.providers.python_provider import PythonProvider

    work = tmp_path / "proj"
    work.mkdir()
    (work / "envxx.toml").write_text('[runtime]\npython = "3.11"\n', encoding="utf-8")
    _store_with(tmp_path / "user" / store.PROJECT_DIR, "runtime", "python", "3.12.9")
    monkeypatch.chdir(work)
    monkeypatch.delenv(store.HOME_ENV, raising=False)
    monkeypatch.setattr(store.Path, "home", classmethod(lambda cls: tmp_path / "user"))
    monkeypatch.setattr(installer, "cached_versions", lambda provider: [])

    provider = PythonProvider(Platform("windows", "x64"))
    provider._versions = []
    monkeypatch.setattr(provider, "resolve", lambda query: "3.11.18")
    installed = []
    monkeypatch.setattr(
        installer,
        "install",
        lambda p, v, *, scope=None, update=False, quiet=False, project_root=None: (
            installed.append((v, scope)) or work / ".envxx" / "runtime"
        ),
    )

    # envxx.toml means this checkout is the environment; a global copy must
    # not capture the run (or a pip install) that belongs to the project.
    assert _ensure_installed(provider, "3.11") == ("3.11.18", "project")
    assert installed == [("3.11.18", "project")]
