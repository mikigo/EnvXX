from __future__ import annotations

import errno
import json
import os
import re
import shutil
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import __version__, envvars, selfupdate, store
from . import install as installer
from . import run as runner
from ._click import ClickExit, ClickNoArgsIsHelp, ClickUsageError
from .errors import EnvxxError, SelfUpdateError, UsageError
from .platforms import detect_platform
from .providers import Provider, provider_types, tool_specs
from .providers.spec import ToolSpec
from .versions import best_match, version_key

out = Console()
err = Console(stderr=True)

CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}


class _ExitCode(Exception):
    """A command finished normally but wants a non-zero process status.

    Typer's own Exit is swallowed when the app runs with standalone_mode=False,
    which is how main() invokes it, so the code has to travel as an exception
    main() can catch.
    """

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


PANEL_MANAGE = "Manage envxx"
PANEL_RUNTIME = "Runtimes"
PANEL_APP = "Portable applications"
PANEL_INSTALLER = "Installer applications"


class _GroupedCommands(typer.core.TyperGroup):
    """Assign every command to a help panel by what it does.

    A flat list of twenty-odd entries gives no clue which install a runtime
    and which manage the store. Typer renders panels from the
    'rich_help_panel' attribute, so this only has to label each command once,
    before the help is drawn.
    """

    def list_commands(self, ctx):
        names = super().list_commands(ctx)
        from .providers import tool_specs

        panels = {spec.name: _panel_for(spec) for spec in tool_specs()}
        for name in names:
            command = self.get_command(ctx, name)
            if command is None or getattr(command, "rich_help_panel", None):
                continue
            command.rich_help_panel = panels.get(name, PANEL_MANAGE)
        return names


def _panel_for(spec: ToolSpec) -> str:
    if spec.installer:
        return PANEL_INSTALLER
    if spec.kind == "runtime":
        return PANEL_RUNTIME
    return PANEL_APP


app = typer.Typer(
    cls=_GroupedCommands,
    add_completion=False,
    no_args_is_help=True,
    context_settings=CONTEXT_SETTINGS,
    help=(
        "Portable copies of python, node, claude and friends. "
        "Everything lives in ~/.envxx; delete the folder to uninstall."
    ),
    epilog=(
        "Examples:\n"
        "envxx python3.11 -m pip install requests\n"
        "envxx node22 -v\n"
        "envxx claude\n"
        "envxx node search\n"
        "envxx python3.10 use      # put 3.10 on PATH as 'python'"
    ),
)

# tool catalogues such as claude's run to hundreds of entries
SEARCH_LIMIT = 10


# ---------------------------------------------------------------------------
# registry-driven parsing
# ---------------------------------------------------------------------------
def _selector_table() -> list[tuple[re.Pattern[str], ToolSpec]]:
    table = []
    for spec in tool_specs():
        if not spec.versioned:
            continue
        for prefix in sorted(spec.selector_prefixes, key=len, reverse=True):
            pattern = re.compile(rf"^{re.escape(prefix)}(\d+(?:\.\d+){{0,2}})$")
            table.append((pattern, spec))
    return table


def _match_selector(token: str) -> tuple[ToolSpec, str] | None:
    for pattern, spec in _selector_table():
        match = pattern.match(token)
        if match:
            return spec, match.group(1)
    return None


def _find_spec(name: str) -> ToolSpec | None:
    for spec in tool_specs():
        if spec.name == name or name in spec.aliases:
            return spec
    return None


def _provider(spec: ToolSpec) -> Provider:
    return provider_types()[spec.name](detect_platform())


# ---------------------------------------------------------------------------
# version resolution
# ---------------------------------------------------------------------------
def _env_pinned() -> bool:
    """ENVXX_HOME is set: this process addresses one explicit store."""
    return bool(os.environ.get(store.HOME_ENV))


def _installed_versions(provider: Provider) -> list[str]:
    spec = provider.spec
    return store.installed_versions(spec.name, kind=spec.kind)


def _ensure_installed(
    provider: Provider, query: str | None
) -> tuple[str, bool]:
    """(version to run, whether it was just installed).

    An installed match wins over downloading another copy. With nothing
    installed, a complete archive already in downloads/ is enough: resolving
    the catalogue here would pick a newer patch and fetch it, which is
    exactly the download the cache was meant to avoid.
    """
    spec = provider.spec
    installed = store.installed_versions(spec.name, kind=spec.kind)
    match = (
        best_match(installed, query)
        if query
        else (max(installed, key=version_key) if installed else None)
    )
    if match:
        return match, False

    cached = installer.cached_versions(provider)
    match = (
        best_match(cached, query)
        if query
        else (max(cached, key=version_key) if cached else None)
    )
    if match is None:
        match = provider.resolve(query)

    installer.install(provider, match, activate=False)
    return match, True


def _split_entrypoint(
    provider: Provider,
    version: str,
    args: list[str],
) -> tuple[str | None, list[str]]:
    """'envxx node22 npm run dev' -> ('npm', ['run', 'dev']).

    Without this, 'npm' looks like an argument to node and node tries to load
    a module by that name. Only the non-default entrypoints count, so
    'envxx node22 script.js' still passes the file to node untouched.

    A console script that pip installed into the runtime counts too, which is
    what makes 'envxx python3.11 envxx' work after 'pip install -e .'.
    """
    spec = provider.spec
    if not args:
        return None, args

    head = args[0]
    declared = {entry.name for entry in spec.entrypoints} - {spec.default_entrypoint}
    if head in declared:
        return head, args[1:]
    if spec.script_dirs and provider.script_path(version, head) is not None:
        return head, args[1:]
    return None, args


def _split_target(target: str) -> tuple[str, str | None, str | None]:
    """'node@22:npm' -> ('node', '22', 'npm')."""
    name, _, rest = target.partition("@")
    if not rest:
        name, _, rest = target.partition(":")
        return name, None, rest or None
    query, sep, entry = rest.partition(":")
    return name, query or None, (entry or None) if sep else None


def _dispatch_run(token: str, rest: list[str]) -> int:
    """Handle 'python3.11 ...', 'node22 ...', bare app names and 'envxx run'."""
    if token == "run":
        if not rest:
            raise UsageError("usage: envxx run <tool>[@version][:entrypoint] -- <args>")
        target, *args = rest
        if args and args[0] == "--":
            args = args[1:]
        name, query, entry = _split_target(target)
        spec = _find_spec(name)
        if spec is None:
            raise UsageError(f"unknown tool: {name}")
        provider = _provider(spec)
        version, installed_now = _ensure_installed(provider, query)
        _confirm_activation(spec, version, query, installed_now)
        return runner.run(provider, version, args, entrypoint=entry)

    matched = _match_selector(token)
    if matched:
        spec, query = matched
        provider = _provider(spec)
        version, installed_now = _ensure_installed(provider, query)
        _confirm_activation(spec, version, query, installed_now)
        entry, args = _split_entrypoint(provider, version, rest)
        return runner.run(provider, version, args, entrypoint=entry)

    spec = _find_spec(token)
    if spec is not None:
        if spec.installer:
            raise UsageError(
                f"{spec.name} is an installer; run 'envxx {spec.name} install' "
                f"to download it"
            )
        provider = _provider(spec)
        version, installed_now = _ensure_installed(provider, None)
        _confirm_activation(spec, version, None, installed_now)
        entry, args = _split_entrypoint(provider, version, rest)
        return runner.run(provider, version, args, entrypoint=entry)

    raise UsageError(f"unknown command: {token}")


def _confirm_activation(
    spec: ToolSpec, version: str, query: str | None, installed_now: bool
) -> None:
    """Mention a runtime that was fetched by a run, not by an explicit install.

    Installing a runtime on demand must not rewrite PATH on its own: running
    a script is not a request to make that version the machine-wide default.
    The user is told how to make it so.
    """
    if spec.kind != "runtime" or not installed_now or _env_pinned():
        return
    label = query or version
    err.print(
        f"[dim]downloaded {spec.name} {version}; "
        f"run 'envxx {spec.name}{label} use' to put it on PATH[/dim]"
    )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _installer_path_of(provider: Provider, version: str | None) -> str:
    """The downloaded installer file, resolved the same way 'install' would."""
    resolved = provider.resolve(version)
    path = store.installer_path(provider.plan(resolved).asset.filename)
    if not path.is_file():
        raise UsageError(
            f"{provider.spec.name} {resolved} has not been downloaded yet; "
            f"run 'envxx {provider.spec.name} install {resolved}'"
        )
    return str(path)


def _list_installers(spec: ToolSpec) -> None:
    """Show downloaded installers.

    An installer never lands in runtime/ or app/, so 'installed' would always
    be false. What the user wants to know is which installers are sitting in
    downloads/ waiting to be run.
    """
    provider = _provider(spec)
    table = Table(title=f"{spec.name} installers", header_style="bold")
    table.add_column("version")
    table.add_column("file")
    table.add_column("size", justify="right")

    found = 0
    try:
        versions = provider.search()
    except EnvxxError:
        versions = []

    for info in versions:
        try:
            path = store.installer_path(provider.plan(info.version).asset.filename)
        except EnvxxError:
            continue
        if not path.is_file():
            continue
        found += 1
        table.add_row(info.version, _display_path(path), _fmt_size(path.stat().st_size))

    if not found:
        err.print(f"[dim]no {spec.name} installers downloaded[/dim]")
        return
    out.print(table)
    err.print("[dim]double-click a file above to install it[/dim]")


def _fmt_size(size: int | None) -> str:
    if not size:
        return ""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return ""


def _display_path(path: Path) -> str:
    """Show paths inside the store relative to the one store in use."""
    return store.display_path(path)


def _dir_size(path: Path) -> int:
    total = 0
    for entry in path.rglob("*"):
        try:
            if entry.is_file() and not entry.is_symlink():
                total += entry.stat().st_size
        except OSError:
            pass
    return total


# ---------------------------------------------------------------------------
# per-tool subcommands
# ---------------------------------------------------------------------------
# Names that manage the store rather than run the tool. A selector in front of
# one of them ('python3.12 install') used to fall through to execution, so the
# word became a script path and python died looking for a file called install.
MANAGE_COMMANDS = (
    "search",
    "list",
    "install",
    "uninstall",
    "update",
    "where",
    "rm",
    "use",
)

# Of those, the ones that take a version argument. 'list' and 'search' scope
# over every installed or published version, so a selector in front of them
# carries no meaning and is simply dropped.
VERSIONED_COMMANDS = ("install", "uninstall", "where", "rm", "use")


def _add_tool_commands(group: typer.Typer, spec: ToolSpec) -> None:
    @group.command("search")
    def search(
        all_versions: bool = typer.Option(False, "--all", help="show every version"),
    ) -> None:
        """Remote versions available for this platform."""
        provider = _provider(spec)
        # providers with huge catalogues serve a short recent list by default
        # and only walk the whole thing when --all is explicit
        if all_versions:
            infos = provider.search_all()
        else:
            infos = provider.display_versions()
        # The catalogue is newest first, so a limit only ever trims the tail.
        # Apps are capped because a settled application only needs the newest;
        # a runtime is capped only when its spec asks for it, since a long
        # runtime history (Rust ships a patch release per line) is just as
        # unreadable and --all is right there.
        installed = set(_installed_versions(provider))
        hidden = 0
        limit = SEARCH_LIMIT if spec.kind == "app" else spec.search_limit
        if limit is not None and not all_versions and len(infos) > limit:
            hidden = len(infos) - limit
            infos = infos[:limit]

        table = Table(title=f"{spec.name} available", header_style="bold")
        table.add_column("version")
        table.add_column("channel")
        # catalogues that carry no publication dates (claude, cc-switch) would
        # only get an empty column, so show it when at least one row has one
        show_released = any(info.released for info in infos)
        if show_released:
            table.add_column("released")
        table.add_column("installed")
        for info in infos:
            status = (
                "[green]yes[/green]" if info.version in installed else "[dim]-[/dim]"
            )
            cells = [info.version, info.notes or info.channel]
            if show_released:
                cells.append(info.released or "")
            cells.append(status)
            table.add_row(*cells)
        out.print(table)
        if hidden:
            err.print(f"[dim]{hidden} more, use --all to list them[/dim]")
        if not infos:
            err.print(f"[yellow]no {spec.name} versions for this platform[/yellow]")

    @group.command("list")
    def list_cmd() -> None:
        """Versions already downloaded."""
        if spec.installer:
            _list_installers(spec)
            return
        rows = [
            (
                version,
                store.version_dir(spec.name, version, kind=spec.kind),
            )
            for version in store.installed_versions(spec.name, kind=spec.kind)
        ]
        if not rows:
            err.print(f"[dim]no {spec.name} versions installed[/dim]")
            return
        table = Table(title=f"{spec.name} installed", header_style="bold")
        table.add_column("version")
        table.add_column("path")
        table.add_column("size", justify="right")
        active = _active_version(spec)
        for version, path in sorted(
            rows, key=lambda row: version_key(row[0]), reverse=True
        ):
            label = version + (" [green](on PATH)[/green]" if version == active else "")
            table.add_row(label, _display_path(path), _fmt_size(_dir_size(path)))
        out.print(table)

    @group.command("install")
    def install_cmd(
        version: str | None = typer.Argument(
            None if spec.kind == "app" else ...,
            help="e.g. 3.11, 3.11.9, 22"
            + (", defaults to latest" if spec.kind == "app" else ""),
        ),
        force: bool = typer.Option(False, "--force", help="reinstall if present"),
        update: bool = typer.Option(
            False,
            "--update",
            "-U",
            help="ask the catalogue for the newest version instead of installing a cached one",
        ),
    ) -> None:
        """Download and install a version.

        A runtime also becomes the one on PATH: its directories replace any
        earlier version of the same tool, at the front of PATH.
        """
        provider = _provider(spec)
        resolved = None
        if not update and spec.kind == "runtime":
            # Prefer what is already installed, then a complete archive in
            # downloads/. Both keep a repeat install offline; -U is the
            # explicit request to look at the published catalogue instead.
            # Applications keep asking the catalogue: their 'install' with no
            # version means 'the latest', not 'whatever is here'.
            installed = store.installed_versions(spec.name, kind=spec.kind)
            resolved = (
                best_match(installed, version)
                if version
                else (max(installed, key=version_key) if installed else None)
            )
            if resolved is None:
                cached = installer.cached_versions(provider)
                resolved = (
                    best_match(cached, version)
                    if version
                    else (max(cached, key=version_key) if cached else None)
                )
        if resolved is None:
            resolved = provider.resolve(version)
        if force and store.is_installed(spec.name, resolved, kind=spec.kind):
            _retire_or_fail(
                store.version_dir(spec.name, resolved, kind=spec.kind), spec.name
            )
        installer.install(provider, resolved, update=update)

    # apps get an 'rm' shorthand below; listing both with the same description
    # is just noise, so keep 'uninstall' working but out of the help
    @group.command("uninstall", hidden=spec.kind == "app")
    def uninstall_cmd(
        version: str | None = typer.Argument(None, help="version to remove"),
        yes: bool = typer.Option(False, "--yes", "-y", help="skip confirmation"),
    ) -> None:
        """Remove an installed version."""
        if spec.installer:
            raise UsageError(
                f"{spec.name} is an installer; delete its file from "
                f"{_display_path(store.downloads_dir())} instead"
            )
        versions = store.installed_versions(spec.name, kind=spec.kind)
        if not versions:
            raise UsageError(f"no {spec.name} versions installed")
        target = (
            best_match(versions, version) if version else max(versions, key=version_key)
        )
        if not target:
            raise UsageError(f"{spec.name} {version} is not installed")
        if not yes and not typer.confirm(
            f"remove {spec.name} {target}?", default=False
        ):
            raise typer.Abort()
        active = spec.kind == "runtime" and _active_version(spec) == target
        _retire_or_fail(
            store.version_dir(spec.name, target, kind=spec.kind), spec.name
        )
        out.print(f"removed {spec.name} {target}")
        if active:
            _deactivate_or_switch(spec, target)

    if spec.kind == "app":
        # 'rm' is the usual shorthand for an app-style tool
        group.command("rm", help="Remove an installed version.")(uninstall_cmd)

        @group.command("update")
        def update_cmd() -> None:
            """Install the newest version and point the default at it."""
            provider = _provider(spec)
            latest = provider.default_version()
            installed = store.installed_versions(spec.name, kind=spec.kind)
            if latest in installed:
                out.print(f"{spec.name} {latest} is already the latest")
            else:
                installer.install(provider, latest)
            older = sorted(
                (v for v in installed if v != latest), key=version_key, reverse=True
            )
            if older:
                joined = ", ".join(older)
                err.print(
                    f"[dim]older versions still on disk: {joined}"
                    f" (envxx {spec.name} rm {older[0]} to remove)[/dim]"
                )

    @group.command("where")
    def where_cmd(
        version: str | None = typer.Argument(None),
    ) -> None:
        """Print the absolute path of an installed launcher."""
        provider = _provider(spec)
        if spec.installer:
            typer.echo(_installer_path_of(provider, version))
            return
        installed = store.installed_versions(spec.name, kind=spec.kind)
        resolved = (
            best_match(installed, version)
            if version
            else (max(installed, key=version_key) if installed else None)
        )
        if not resolved:
            raise UsageError(f"{spec.name} {version or ''} is not installed".strip())
        # a path is meant to be copied into an editor or a script, so no rich
        # wrapping: at 80 columns it would break the path across two lines
        typer.echo(runner.which(provider, resolved))

    # an installer has no binary to activate, so the command would only ever
    # fail for it; an application has no command name of its own to put on
    # PATH. Only runtimes are registered with an entry to switch.
    if spec.kind == "runtime" and not spec.installer:

        @group.command("use")
        def use_cmd(
            version: str | None = typer.Argument(
                None, help="version to put on PATH (default: the newest installed)"
            ),
        ) -> None:
            """Put an installed version's directories on PATH as this tool's commands."""
            _use_runtime(spec, version)


for _spec in tool_specs():
    _group = typer.Typer(
        add_completion=False,
        no_args_is_help=True,
        context_settings=CONTEXT_SETTINGS,
        help=_spec.summary,
    )
    _add_tool_commands(_group, _spec)
    app.add_typer(_group, name=_spec.name)


# ---------------------------------------------------------------------------
# PATH management per runtime
# ---------------------------------------------------------------------------
def _active_version(spec: ToolSpec, *, system: bool = False) -> str | None:
    """Which installed version currently owns this tool's PATH entries.

    A PATH entry names a concrete version directory, so the active one is
    whichever version directory is the parent of an envxx-managed entry.
    """
    entries = _path_entries_for(spec, system=system)
    if not entries:
        return None
    # the entry is written '$HOME/...' on POSIX and absolute on Windows;
    # relative_to_root expands both before comparing
    root = store.tool_dir(spec.name, kind=spec.kind)
    relative = envvars.relative_to_root(entries[0], str(root))
    if not relative:
        return None
    return relative.split(envvars._sep_in(relative))[0] or None


def _path_entries_for(spec: ToolSpec, *, system: bool = False) -> list[str]:
    """The PATH entries envxx manages for this tool, as written."""
    root = store.tool_dir(spec.name, kind=spec.kind)
    return [
        entry
        for entry in envvars.read_path(system=system).split(envvars.path_sep())
        if entry and envvars._under(entry, str(root))
    ]


def _retire_or_fail(target: Path, tool: str) -> None:
    """Remove a version directory that a running program may still be using.

    Same tolerance as install: a directory Windows refuses to delete is parked
    under '.retired' and swept on the next start, so an editor holding the
    toolchain's DLLs cannot break 'uninstall' or '--force'.
    """
    try:
        parked = store.retire_path(target)
    except OSError as exc:
        raise UsageError(
            f"cannot remove {_display_path(target)}: {exc}. "
            f"Close the programs using it and retry."
        ) from exc
    if parked is not None:
        err.print(
            f"[dim]{tool} files are still in use by another program; "
            f"{_display_path(parked)} will be removed next time envxx starts[/dim]"
        )


def _deactivate_or_switch(spec: ToolSpec, removed: str) -> None:
    """After removing the active version, fall back to the newest remaining one."""
    remaining = [
        version
        for version in store.installed_versions(spec.name, kind=spec.kind)
        if version != removed
    ]
    if not remaining:
        envvars.deactivate_tool_paths(store.tool_dir(spec.name, kind=spec.kind))
        err.print(f"[dim]{spec.name} is no longer on PATH[/dim]")
        return
    newest = max(remaining, key=version_key)
    _use_runtime(spec, newest, quiet=False)


def _use_runtime(spec: ToolSpec, version: str | None, *, quiet: bool = False) -> None:
    if spec.kind != "runtime":
        raise UsageError(f"{spec.name} has no PATH entry to manage")
    if _env_pinned():
        raise UsageError(
            "ENVXX_HOME is set; envxx does not change the real PATH while it "
            "is pinned to a sandbox store"
        )
    provider = _provider(spec)
    installed = store.installed_versions(spec.name, kind=spec.kind)
    if not installed:
        raise UsageError(
            f"no {spec.name} versions installed; run 'envxx {spec.name} install'"
        )
    resolved = (
        best_match(installed, version) if version else max(installed, key=version_key)
    )
    if not resolved:
        raise UsageError(f"{spec.name} {version} is not installed")

    directories = provider.path_directories(resolved)
    root = store.tool_dir(spec.name, kind=spec.kind)
    changed = envvars.activate_tool_paths(root, directories)
    if quiet and not changed:
        return
    if changed:
        joined = ", ".join(store.display_path(path) for path in directories)
        out.print(f"{spec.name} {resolved} is now on PATH ({joined})")
        _remind_new_shell()
    else:
        out.print(f"{spec.name} {resolved} is already on PATH")


@app.command("env")
def env_cmd(
    user: bool = typer.Option(
        False, "--user", "-u", help="the current user's environment (the default)"
    ),
    system: bool = typer.Option(
        False,
        "--system",
        "--sys",
        "-s",
        help="the machine-wide environment (needs admin to change, not to read)",
    ),
) -> None:
    """List the user or system environment variables."""
    del user  # accepted for symmetry; the user scope is already the default
    _print_environment(system=system)


def _print_environment(*, system: bool) -> None:
    if system and not envvars.supports_system_scope():
        raise UsageError("system scope is not supported on this platform")
    scope = "system" if system else "user"
    values = sorted(envvars.list_env(system=system), key=lambda item: item[0].upper())
    if not values:
        err.print(f"[dim]no {scope} environment variables[/dim]")
        return

    table = Table(title=f"{scope} environment", header_style="bold")
    table.add_column("name", no_wrap=True)
    table.add_column("value")
    for name, value in values:
        table.add_row(name, value)
    out.print(table)


@app.command("path")
def path_cmd(
    system: bool = typer.Option(
        False,
        "--system",
        "--sys",
        "-s",
        help="inspect the machine-wide PATH (needs admin to change, not to read)",
    ),
    sync: bool = typer.Option(
        False, "--sync", help="rebuild the PATH entries from what is installed"
    ),
    remove_all: bool = typer.Option(
        False, "--remove-all", help="take every envxx-managed directory off PATH"
    ),
    clean: bool = typer.Option(
        False, "--clean", help="remove the ~/.envxx/bin launchers left by 2.x"
    ),
) -> None:
    """Show or repair the directories envxx keeps on PATH."""
    if clean:
        removed = envvars.clean_legacy_bin()
        if removed:
            for item in removed:
                out.print(f"removed {store.display_path(Path(item))}")
            _remind_new_shell()
        else:
            err.print("[dim]nothing left over from the old bin directory[/dim]")
        return

    if remove_all:
        removed = 0
        for spec in tool_specs():
            if spec.kind != "runtime" or spec.installer:
                continue
            root = store.tool_dir(spec.name, kind=spec.kind)
            if envvars.deactivate_tool_paths(root):
                removed += 1
        if removed:
            out.print("envxx-managed directories removed from PATH")
            _remind_new_shell()
        else:
            err.print("[dim]envxx has no directories on PATH[/dim]")
        return

    if sync:
        if _env_pinned():
            raise UsageError("ENVXX_HOME is set; refusing to change the real PATH")
        restored = 0
        for spec in tool_specs():
            if spec.kind != "runtime" or spec.installer:
                continue
            active = _active_version(spec)
            installed = store.installed_versions(spec.name, kind=spec.kind)
            if active is not None or not installed:
                continue
            _use_runtime(spec, None)
            restored += 1
        if not restored:
            err.print("[dim]every installed runtime is already on PATH[/dim]")
        return

    _print_path_table(system=system)


def _managed_owner(entry: str) -> str:
    """'python 3.11.18' when a PATH entry belongs to an envxx runtime."""
    for spec in tool_specs():
        if spec.kind != "runtime" or spec.installer:
            continue
        root = store.tool_dir(spec.name, kind=spec.kind)
        relative = envvars.relative_to_root(entry, str(root))
        if relative is None:
            continue
        version = relative.split(envvars._sep_in(relative))[0] if relative else ""
        return f"{spec.name} {version}".strip()
    return ""


def _print_path_table(*, system: bool) -> None:
    if system and not envvars.supports_system_scope():
        raise UsageError("system scope is not supported on this platform")
    scope = "system" if system else "user"
    # Windows can hand over the whole PATH value; on POSIX the shell builds
    # it at startup, so only the directories envxx wrote are knowable.
    entries = envvars.read_path(system=system).split(envvars.path_sep())
    entries = [entry for entry in entries if entry]

    title = f"{scope} PATH" if envvars.is_windows() else f"{scope} PATH (envxx-managed entries)"
    # a path is the one thing in this table that must not be cut, and a table
    # laid out to the terminal width truncates it. no_wrap keeps every row on
    # one line, and a console wider than any terminal stops rich shrinking it.
    table = Table(
        title=title, header_style="bold", box=None, pad_edge=False, show_lines=False
    )
    table.add_column("directory", no_wrap=True)
    table.add_column("managed by", no_wrap=True)

    for entry in entries:
        # a real location, not the '$HOME/...' spelling the rc file keeps:
        # this table is read to see what is actually on PATH
        table.add_row(envvars.expand_entry(entry), _managed_owner(entry))

    if not entries:
        err.print(f"[dim]the {scope} PATH is empty[/dim]")
        if not system and _env_pinned():
            err.print("[dim](ENVXX_HOME is set, so PATH is left alone)[/dim]")
        return
    wide = Console(width=max(200, shutil.get_terminal_size().columns))
    wide.print(table)
    if not envvars.is_windows():
        err.print("[dim]the rest of PATH lives in the shell, not in the rc block[/dim]")
    _remind_new_shell()


# ---------------------------------------------------------------------------
# environment variables
# ---------------------------------------------------------------------------
@app.command("set-env")
def set_env_cmd(
    name: str | None = typer.Argument(None, help="variable name"),
    value: str | None = typer.Argument(None, help="value to store"),
    unset: bool = typer.Option(False, "--unset", help="remove the variable"),
    system: bool = typer.Option(False, "--system", help="for every user (needs admin)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="print the change only"),
    list_values: bool = typer.Option(False, "--list", help="show envxx-managed names"),
) -> None:
    """Set a permanent environment variable for the current user."""
    if list_values:
        _print_backups("env")
        return
    if not name:
        raise UsageError("usage: envxx set-env NAME VALUE [--unset] [--system]")

    if unset:
        if dry_run:
            out.print(f"would unset {name}")
            return
        gone = envvars.unset_env(name, system=system)
        out.print(f"unset {name}" if gone else f"{name} was not set by envxx")
        _remind_new_shell()
        return

    if value is None:
        raise UsageError("a value is required unless --unset is given")

    if dry_run:
        out.print(f"would set {name}={value}")
        return
    previous = envvars.set_env(name, value, system=system)
    if previous is not None and previous != value:
        out.print(f"[dim]previous value: {previous}[/dim]")
    out.print(f"set {name}={value}")
    _remind_new_shell()


@app.command("unset-env")
def unset_env_cmd(
    name: str | None = typer.Argument(None, help="variable name"),
    system: bool = typer.Option(
        False, "--system", help="for every user (needs admin)"
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="print the change only"),
) -> None:
    """Remove a permanent environment variable set by envxx."""
    if not name:
        raise UsageError("usage: envxx unset-env NAME [--system] [--dry-run]")
    if dry_run:
        out.print(f"would unset {name}")
        return
    gone = envvars.unset_env(name, system=system)
    out.print(f"unset {name}" if gone else f"{name} was not set by envxx")
    _remind_new_shell()


def _edit_path(
    path: str | None,
    *,
    remove: bool,
    append: bool,
    system: bool,
    dry_run: bool,
    command: str,
) -> None:
    """Add or remove one PATH entry.

    Shared by 'set-path' and 'unset-path' so the two spellings cannot drift
    into printing different messages for the same change.
    """
    if not path:
        raise UsageError(f"usage: envxx {command} PATH")

    if dry_run:
        target = str(Path(path).expanduser())
        out.print(f"would {'remove' if remove else 'add'} {target}")
        return

    if remove:
        gone = envvars.remove_path(path, system=system)
        out.print(f"removed {path} from PATH" if gone else f"{path} is not on PATH")
    else:
        expanded, changed = envvars.set_path(path, system=system, append=append)
        if changed:
            position = "at the end of" if append else "to the front of"
            out.print(f"added {expanded} {position} PATH")
        else:
            # saying "reopen your terminal" here would suggest something
            # changed when the entry was already there
            out.print(f"{expanded} is already on PATH")
            return
    _remind_new_shell()


@app.command("set-path")
def set_path_cmd(
    path: str | None = typer.Argument(
        None, help="directory to add (relative paths are expanded)"
    ),
    remove: bool = typer.Option(
        False, "--remove", "--unset", help="take the directory off PATH"
    ),
    append: bool = typer.Option(
        False, "--append", help="add at the end instead of the front"
    ),
    system: bool = typer.Option(False, "--system", help="for every user (needs admin)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="print the change only"),
    list_values: bool = typer.Option(False, "--list", help="show envxx-managed paths"),
) -> None:
    """Put a directory on the permanent PATH, in front by default."""
    if list_values:
        _print_backups("path")
        return
    _edit_path(
        path,
        remove=remove,
        append=append,
        system=system,
        dry_run=dry_run,
        command="set-path",
    )


@app.command("unset-path")
def unset_path_cmd(
    path: str | None = typer.Argument(None, help="directory to take off PATH"),
    system: bool = typer.Option(False, "--system", help="for every user (needs admin)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="print the change only"),
) -> None:
    """Take a directory off the permanent PATH.

    The counterpart of set-path, so the verb matches set-env's --unset rather
    than making the user remember that PATH removal is spelled --remove.
    """
    _edit_path(
        path,
        remove=True,
        append=False,
        system=system,
        dry_run=dry_run,
        command="unset-path",
    )


def _remind_new_shell() -> None:
    """Explain what it takes for the new value to be visible.

    Windows hands every process the environment block of the process that
    started it, and Explorer caches its own copy. A terminal opened from an
    Explorer that has not refreshed yet therefore still sees the old PATH,
    which reads as "the command does not exist" rather than "reopen
    something". A command that works without reopening removes the doubt.
    """
    if os.name == "nt":
        err.print(
            "[dim]already-running terminals keep their old environment. "
            "Open a new one, or refresh this one with:[/dim]"
        )
        err.print(
            '[dim]  powershell: $env:Path = [Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [Environment]::GetEnvironmentVariable("Path","User")[/dim]'
        )
        err.print("[dim]  cmd:        refreshenv   (or just close and reopen)[/dim]")
        return
    err.print("[dim]open a new shell, or run 'source ~/.profile' in this one[/dim]")


def _print_backups(kind: str) -> None:
    entries = [p for p in envvars.backups() if p.name.startswith(f"{kind}-")]
    if not entries:
        err.print(f"[dim]envxx has not set any {kind} values[/dim]")
        return

    table = Table(title=f"{kind} values set by envxx", header_style="bold")
    table.add_column("name")
    table.add_column("value")
    table.add_column("when")
    for path in entries[:20]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        table.add_row(
            str(data.get("name", "")),
            str(data.get("previous", "")) or "[dim](unset)[/dim]",
            str(data.get("at", "")),
        )
    out.print(table)


@app.command("self-update")
def self_update_cmd(
    check: bool = typer.Option(
        False, "--check", help="report whether a newer version exists"
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="print what would happen"),
    force: bool = typer.Option(
        False, "--force", help="reinstall even when already current"
    ),
    yes: bool = typer.Option(False, "--yes", help="let envxx run pipx/uv itself"),
) -> None:
    """Update envxx itself, from GitHub for a binary or from pip for a package."""
    mode = selfupdate.install_mode()

    if mode in ("source", "editable"):
        raise UsageError(
            f"this envxx runs from a working tree ({mode}); update it with "
            f"'git pull' in that checkout"
        )

    manager = selfupdate.manager_command(mode)

    if check:
        latest = selfupdate.latest_for(mode)
        if version_key(latest) > version_key(__version__):
            out.print(f"envxx {latest} is available (you have {__version__})")
        else:
            out.print(f"envxx {__version__} is up to date")
        return

    if manager is not None and not yes:
        # pipx and uv keep records of the environment they own; upgrading
        # behind their back would make those records wrong
        out.print(
            f"envxx was installed by {mode}; upgrade it there:\n"
            f"  {' '.join(manager)}\n"
            f"[dim]re-run with --yes to let envxx do this[/dim]"
        )
        return

    latest = selfupdate.latest_for(mode)
    if version_key(latest) <= version_key(__version__) and not force:
        out.print(f"envxx {__version__} is already the latest")
        return

    if dry_run:
        if mode == "frozen":
            platform = detect_platform()
            out.print(
                f"would download {latest}-{platform.tag}.zip and replace {sys.executable}"
            )
        elif manager is not None:
            out.print(f"would run {' '.join(manager)}")
        else:
            out.print(f"would pip install --upgrade envxx ({__version__} -> {latest})")
        return

    out.print(f"updating envxx {__version__} -> {latest}")
    if mode == "frozen":
        path = selfupdate.upgrade_frozen(latest)
        out.print(f"[green]updated[/green] {path}")
    elif manager is not None:
        selfupdate.run_manager_upgrade(mode)
        out.print(f"[green]updated[/green] envxx via {mode}")
    else:
        installed = selfupdate.upgrade_with_pip()
        if installed and version_key(installed) <= version_key(__version__):
            raise SelfUpdateError(
                f"pip reported success but envxx is still {installed or __version__}"
            )
        out.print(f"[green]updated[/green] envxx to {installed or latest}")


# ---------------------------------------------------------------------------
# store migration
# ---------------------------------------------------------------------------
def _migrate_store(path: Path) -> list[tuple[str, str]]:
    """Move a pre-layout-2 store into runtime/ and app/ once.

    Called from startup, so an existing store is converted the first time it
    is used rather than sitting invisible under the old 'tools/' directory
    that nothing reads any more.
    """
    if not store.store_needs_migration(path):
        return []
    runtime_names = {spec.name for spec in tool_specs() if spec.kind == "runtime"}
    return store.migrate_layout(path, runtime_names)


def _migrate_any_store() -> None:
    _migrate_store(store.global_home())


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------
def _pipe_is_gone(exc: OSError) -> bool:
    """True when the error means the reader went away mid-write.

    A downstream reader that exits early ('envxx --help | head') closes the
    pipe; writing there raises EPIPE on Unix but EINVAL on Windows, and rich
    only recognises BrokenPipeError.
    """
    if exc.errno == errno.EPIPE:
        return True
    return os.name == "nt" and exc.errno == errno.EINVAL


def _silence_streams() -> None:
    """Point stdout/stderr at devnull so the interpreter's exit flush is quiet.

    Without this the final flush of the already-broken stream prints a second
    'Exception ignored in ... OSError' block after we have recovered.
    """
    devnull = os.open(os.devnull, os.O_WRONLY)
    for stream in (sys.stdout, sys.stderr):
        try:
            os.dup2(devnull, stream.fileno())
        except (OSError, ValueError):
            pass


# Commands whose output something else consumes: a hint appended to them
# would be read as part of the answer. 'self-update' is excluded because it
# has just said the same thing, at length.
_NO_NOTICE_COMMANDS = ("--version", "-V", "--help", "-h")
_MACHINE_READ_COMMANDS = ("where", "path", "self-update")


def _print_update_notice(argv: list[str]) -> None:
    """Mention a newer envxx on stderr, when that is welcome.

    On stderr so a redirected stdout still holds exactly the command's own
    output, and after a command that succeeded so the hint never appears
    where the reader is looking for an error.
    """
    if not argv:
        return
    if argv[0] in _NO_NOTICE_COMMANDS or argv[0] in _MACHINE_READ_COMMANDS:
        return
    # '<tool> where' / '<tool> path' produce output that is copied verbatim
    if len(argv) > 1 and argv[1] in _MACHINE_READ_COMMANDS:
        return
    message = selfupdate.notice()
    if message:
        err.print(f"[dim]{message}[/dim]")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    # answered before dispatch: 'envxx --version' must not be mistaken for a
    # flag meant for a tool, and there is no tool named by it anyway
    if argv and argv[0] in ("--version", "-V"):
        typer.echo(f"envxx {__version__}")
        return 0

    # a store made before the runtime/app split would otherwise be invisible
    # to every command below, since nothing reads 'tools/' any more
    try:
        _migrate_any_store()
    except OSError:
        # an unwritable store is a problem for the command that needs it, not
        # for 'envxx --help'
        pass

    # an update that replaced the binary could not delete the old one while
    # its own process was still running; this is the first chance to clear it
    try:
        selfupdate.sweep_stale()
    except OSError:
        pass

    # the same for a version directory an install had to move aside because a
    # process (typically an editor's rust-analyzer) still had its files open
    try:
        store.sweep_all_retired()
    except OSError:
        pass

    # 2.x put launchers in ~/.envxx/bin; that directory and its PATH entry
    # are dead weight now, and the entry would shadow the runtime directories
    # envxx manages. Every start clears it, so an upgrade needs no extra step.
    try:
        envvars.clean_legacy_bin()
    except OSError:
        pass

    try:
        if argv:
            token, rest = argv[0], argv[1:]
            spec = _find_spec(token)
            # 'node -v' passes a flag, so it means "execute", not "manage";
            # bare 'node', 'node list' and 'node --help' belong to envxx.
            flag_run = (
                spec is not None
                and bool(rest)
                and rest[0].startswith("-")
                and rest[0] not in ("-h", "--help")
            )
            bare_app_run = (
                spec is not None
                and spec.kind == "app"
                and not spec.installer
                and not rest
            )
            # an installer has nothing to run; say what to do instead of
            # printing a command list with no runnable entry on it
            if spec is not None and spec.installer and not rest:
                raise UsageError(
                    f"{spec.name} is an installer; run "
                    f"'envxx {spec.name} install' to download it"
                )

            # 'python3.12 install' spells a command and a version in one word.
            # Treat it as 'python install 3.12' rather than as Python being
            # asked to run a script named install. Commands that scope over
            # everything ('list', 'search') only need the version dropped.
            selector = _match_selector(token)
            manage = selector is not None and bool(rest) and rest[0] in MANAGE_COMMANDS
            if manage:
                spec, query = selector
                if rest[0] in VERSIONED_COMMANDS:
                    argv = [spec.name, rest[0], query, *rest[1:]]
                else:
                    argv = [spec.name, *rest]

            should_run = (
                token == "run"
                or (selector is not None and not manage)
                or flag_run
                or bare_app_run
            )
            if should_run:
                return _dispatch_run(token, rest)
        app(args=argv, standalone_mode=False)
        _print_update_notice(argv)
        return 0
    except _ExitCode as exc:
        return exc.code
    except EnvxxError as exc:
        err.print(f"[red]error:[/red] {exc}")
        return 1
    except ClickNoArgsIsHelp:
        # click raises this with 'ctx.get_help()' as the message, but Typer's
        # rich help writes straight to stdout, so the message is empty and
        # only a bare 'error:' would be left over. The help is already on
        # screen; just report the usage status code.
        return 2
    except ClickUsageError as exc:
        err.print(f"[red]error:[/red] {exc.format_message()}")
        return 2
    except ClickExit as exc:
        return exc.exit_code
    except typer.Abort:
        return 130
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        if not _pipe_is_gone(exc):
            raise
        # The reader stopped listening ('envxx --help | head'). The command
        # itself did its job, so report success and leave it at that.
        _silence_streams()
        return 0


if __name__ == "__main__":
    sys.exit(main())
