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

from . import __version__, deps, envvars, project, selfupdate, shims, store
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
PANEL_PROJECT = "Project environment"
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
            if name in (
                "init",
                "sync",
                "lock",
                "status",
                "exec",
                "task",
                "shell",
            ):
                command.rich_help_panel = PANEL_PROJECT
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
        "envxx python3.10 set-path    # afterwards just 'python3.10'"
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
def _scope(spec: ToolSpec, global_: bool) -> str:
    """Which store this command addresses: 'project' or 'global'.

    A runtime belongs to the project unless --global says otherwise; an
    application only ever has a global form, so the flag is accepted and
    irrelevant. ENVXX_HOME pins the process to one store, project stores
    included, and wins over both.
    """
    if spec.kind != "runtime":
        return "global"
    return "global" if global_ else "project"


def _installed_versions(provider: Provider) -> list[str]:
    """Versions already on disk for this tool, project store first.

    A runtime can be installed in a project store or the global one, and a
    run should use whichever has the version asked for. Applications only
    ever live in the global store, so there is one place to look.
    """
    spec = provider.spec
    project = store.project_store() if spec.kind == "runtime" else None
    if project is None:
        return store.installed_versions(spec.name, kind=spec.kind)

    # project versions win on a tie: a checkout that installed its own copy
    # did so deliberately, and pip-installed packages live there
    seen: list[str] = []
    for root in (project, store.global_home()):
        for version in store.versions_in(root, spec.name, spec.kind):
            if version not in seen:
                seen.append(version)
    return seen


def _ensure_installed(
    provider: Provider, query: str | None, *, global_: bool = False
) -> tuple[str, str]:
    """(version, scope) to run; installs into that scope when nothing fits.

    An installed match wins over downloading another copy: a global runtime
    already on the machine serves a run from inside a project, and the caller
    is told which one it got. Explicit installs never consult the other store;
    a run does, because the user asked to execute something, not to place it.
    """
    spec = provider.spec
    scope = _scope(spec, global_)
    manifest_project = (
        spec.kind == "runtime" and not global_ and project.find_project() is not None
    )

    if scope == "project" and store.project_store() is not None:
        local = store.versions_in(store.project_store(), spec.name, spec.kind)
        match = (
            best_match(local, query)
            if query
            else (max(local, key=version_key) if local else None)
        )
        if match:
            return match, "project"

    # A manifest says this checkout is the environment. A global copy must
    # not capture a run (and especially a pip install) that belongs here.
    if not manifest_project:
        global_versions = store.installed_versions(spec.name, kind=spec.kind)
        match = (
            best_match(global_versions, query)
            if query
            else (max(global_versions, key=version_key) if global_versions else None)
        )
        if match:
            return match, "global"

    # Nothing installed: a complete archive already in downloads/ is enough.
    # Resolving the catalogue here would pick a newer patch and fetch it,
    # which is exactly the download the cache was meant to avoid.
    cached = installer.cached_versions(provider)
    match = (
        best_match(cached, query)
        if query
        else (max(cached, key=version_key) if cached else None)
    )
    if match:
        installer.install(provider, match, scope=scope)
        return match, scope

    version = provider.resolve(query)
    installer.install(provider, version, scope=scope)
    return version, scope


def _split_entrypoint(
    provider: Provider,
    version: str,
    args: list[str],
    *,
    scope: str | None = None,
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
    if (
        spec.script_dirs
        and provider.script_path(version, head, scope=scope) is not None
    ):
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


def _dispatch_run(token: str, rest: list[str], *, global_: bool = False) -> int:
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
        version, scope = _ensure_installed(provider, query, global_=global_)
        return runner.run(provider, version, args, entrypoint=entry, scope=scope)

    matched = _match_selector(token)
    if matched:
        spec, query = matched
        provider = _provider(spec)
        version, scope = _ensure_installed(provider, query, global_=global_)
        entry, args = _split_entrypoint(provider, version, rest, scope=scope)
        return runner.run(provider, version, args, entrypoint=entry, scope=scope)

    spec = _find_spec(token)
    if spec is not None:
        provider = _provider(spec)
        version, scope = _ensure_installed(provider, None, global_=global_)
        entry, args = _split_entrypoint(provider, version, rest, scope=scope)
        return runner.run(provider, version, args, entrypoint=entry, scope=scope)

    raise UsageError(f"unknown command: {token}")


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

    An installer never lands in tools/, so 'installed' would always be false.
    What the user wants to know is which installers are sitting in downloads/
    waiting to be run.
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
    """Show paths inside the store relative to whichever root is in use."""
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
    "set-path",
)

# Of those, the ones that take a version argument. 'list' and 'search' scope
# over every installed or published version, so a selector in front of them
# carries no meaning and is simply dropped.
VERSIONED_COMMANDS = ("install", "uninstall", "where", "rm", "set-path")

# Of those, the ones that accept --global/-g. 'set-path' is deliberately
# absent: a shim must point at a global install, so there is no project form
# to choose. The flag is forwarded to Typer because these commands are parsed
# there, not by the manual dispatch that handles a bare run.
GLOBAL_COMMANDS = ("list", "install", "uninstall", "rm", "where")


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
    def list_cmd(
        global_: bool = typer.Option(
            False, "--global", "-g", help="show only the global store"
        ),
    ) -> None:
        """Versions already downloaded."""
        if spec.installer:
            _list_installers(spec)
            return
        # a runtime can sit in both stores, and which one runs depends on the
        # directory: show both and name the origin, or a project copy would be
        # invisible from the project root and the global one from anywhere
        rows: list[tuple[str, Path]] = []
        project = (
            store.project_store() if spec.kind == "runtime" and not global_ else None
        )
        if project is not None:
            for version in store.versions_in(project, spec.name, spec.kind):
                rows.append((version, project / spec.kind / spec.name / version))
        for version in store.installed_versions(spec.name, kind=spec.kind):
            rows.append(
                (
                    version,
                    store.global_home() / spec.kind / spec.name / version,
                )
            )
        if not rows:
            err.print(f"[dim]no {spec.name} versions installed[/dim]")
            return
        table = Table(title=f"{spec.name} installed", header_style="bold")
        table.add_column("version")
        table.add_column("store")
        table.add_column("path")
        table.add_column("size", justify="right")
        for version, path in sorted(
            rows, key=lambda row: version_key(row[0]), reverse=True
        ):
            located = store.project_store()
            origin = (
                "project"
                if located is not None and path.is_relative_to(located)
                else "global"
            )
            table.add_row(
                version, origin, _display_path(path), _fmt_size(_dir_size(path))
            )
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
        global_: bool = typer.Option(
            False,
            "--global",
            "-g",
            help=(
                "install into the global store"
                if spec.kind == "runtime"
                else "ignored: this tool is always global"
            ),
        ),
    ) -> None:
        """Download and install a version.

        A runtime installs into this directory's project store, creating
        .envxx when there is none; --global puts it in ~/.envxx instead. An
        application has no project form, so it always goes to ~/.envxx.
        """
        provider = _provider(spec)
        scope = _scope(spec, global_)
        root = store.store_for(spec.kind, scope)
        resolved = None
        if not update and spec.kind == "runtime":
            # Prefer what is already installed, then a complete archive in
            # downloads/. Both keep a repeat install offline; -U is the
            # explicit request to look at the published catalogue instead.
            # Applications keep asking the catalogue: their 'install' with no
            # version means 'the latest', not 'whatever is here'.
            installed = store.versions_in(root, spec.name, spec.kind)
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
        if force and store.is_installed_at(spec.name, resolved, spec.kind, scope):
            store.remove_path(
                store.version_dir(spec.name, resolved, kind=spec.kind, scope=scope)
            )
        installer.install(provider, resolved, scope=scope, update=update)

    # apps get an 'rm' shorthand below; listing both with the same description
    # is just noise, so keep 'uninstall' working but out of the help
    @group.command("uninstall", hidden=spec.kind == "app")
    def uninstall_cmd(
        version: str | None = typer.Argument(None, help="version to remove"),
        yes: bool = typer.Option(False, "--yes", "-y", help="skip confirmation"),
        global_: bool = typer.Option(
            False, "--global", "-g", help="remove from the global store"
        ),
    ) -> None:
        """Remove an installed version."""
        scope = _scope(spec, global_)
        root = store.store_for(spec.kind, scope)
        versions = store.versions_in(root, spec.name, spec.kind)
        if not versions:
            hint = (
                "; it may be installed globally, retry with -g"
                if scope == "project"
                else ""
            )
            raise UsageError(f"no {spec.name} versions installed{hint}")
        target = (
            best_match(versions, version) if version else max(versions, key=version_key)
        )
        if not target:
            raise UsageError(f"{spec.name} {version} is not installed")
        if not yes and not typer.confirm(
            f"remove {spec.name} {target}?", default=False
        ):
            raise typer.Abort()
        store.remove_path(
            store.version_dir(spec.name, target, kind=spec.kind, scope=scope)
        )
        out.print(f"removed {spec.name} {target}")

    if spec.kind == "app":
        # 'rm' is the usual shorthand for an app-style tool
        group.command("rm", help="Remove an installed version.")(uninstall_cmd)

        @group.command("update")
        def update_cmd() -> None:
            """Install the newest version and point the default at it."""
            provider = _provider(spec)
            latest = provider.default_version()
            # only applications get 'update', and an application is always global
            installed = store.installed_versions(
                spec.name, kind=spec.kind, scoped=False
            )
            if latest in installed:
                out.print(f"{spec.name} {latest} is already the latest")
            else:
                installer.install(provider, latest, scope="global")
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
        global_: bool = typer.Option(
            False, "--global", "-g", help="resolve against the global store"
        ),
    ) -> None:
        """Print the absolute path of an installed launcher."""
        provider = _provider(spec)
        if spec.installer:
            typer.echo(_installer_path_of(provider, version))
            return
        scope = _scope(spec, global_)
        root = store.store_for(spec.kind, scope)
        installed = store.versions_in(root, spec.name, spec.kind)
        resolved = (
            best_match(installed, version)
            if version
            else (max(installed, key=version_key) if installed else None)
        )
        if not resolved:
            raise UsageError(f"{spec.name} {version or ''} is not installed".strip())
        # a path is meant to be copied into an editor or a script, so no rich
        # wrapping: at 80 columns it would break the path across two lines
        typer.echo(runner.which(provider, resolved, scope=scope))

    # an installer has no binary to point a shim at, so the command would
    # only ever fail; hiding it keeps the help honest
    @group.command("set-path", hidden=spec.installer)
    def set_path_shim(
        version: str | None = typer.Argument(
            None, help="version to point at (default: the newest installed)"
        ),
        remove: bool = typer.Option(False, "--remove", help="delete the shim"),
    ) -> None:
        """Create a launcher in the bin directory so the tool can be called by name."""
        if spec.installer:
            raise UsageError(
                f"{spec.name} is an installer; it has no command to put on PATH"
            )
        provider = _provider(spec)

        # A shim is a PATH entry, and PATH is machine-wide. A runtime that
        # only exists inside this project would produce a command that breaks
        # the moment the checkout is removed, so a project copy is never
        # pointed at: the user has to install it globally first.
        if spec.kind == "runtime":
            globally_installed = store.installed_versions(spec.name, kind=spec.kind)
            if not globally_installed:
                raise UsageError(
                    f"{spec.name} has no global install; a PATH shim must point "
                    f"at one.\nrun 'envxx {spec.name} install -g' first"
                )

        if remove:
            target = version
            removed = []
            for installed_version in _installed_versions(provider):
                if target and not best_match([installed_version], target):
                    continue
                label = target or _default_label(provider, installed_version)
                removed.extend(shims.remove(spec.name, label))
            if not removed:
                raise UsageError(f"no {spec.name} shim to remove")
            for path in removed:
                out.print(f"removed {_display_path(path)}")
            return

        resolved = shims.require_installed(provider, version)
        # the command is named after what the user asked for ('python3.10'),
        # not the resolved patch, so a patch upgrade does not orphan it
        label = version or _default_label(provider, resolved)
        written = shims.create(provider, resolved, label=label)
        name = shims.shim_name(spec.name, label)
        for path in written:
            out.print(f"created {_display_path(path)}")

        folder = shims.shim_dir()
        if _ensure_bin_on_path(folder):
            _remind_new_shell()
            out.print(f"[dim]run '{name}' once the terminal is reopened[/dim]")


def _ensure_bin_on_path(folder: Path) -> bool:
    """Put the shim directory on PATH when it is missing. True when on PATH.

    The command exists to make a launcher callable by name, and a launcher in
    a directory nothing searches cannot be called by name. Leaving the user to
    notice the warning and run a second command splits one intention across
    two steps, so the directory is added here; set_path is idempotent, so a
    directory already on PATH is left untouched.

    A failed PATH write is reported rather than raised: the launcher has
    already been created, and turning that success into an error over the
    second half of the job would only be confusing.
    """
    on_path = any(
        Path(entry).expanduser() == folder
        for entry in envvars.read_path().split(os.pathsep)
        if entry
    )
    if on_path:
        return True

    try:
        expanded, changed = envvars.set_path(str(folder))
    except OSError as exc:
        err.print(f"[yellow]could not add {folder} to PATH: {exc}[/yellow]")
        err.print(f"[dim]run 'envxx set-path {folder}' to add it[/dim]")
        return False

    if changed:
        out.print(f"added {expanded} to PATH")
    return True


def _default_label(provider: Provider, resolved: str) -> str:
    """Shim name when the user gave no version: the minor line for runtimes.

    'envxx python3.10 set-path' and 'envxx python set-path' both end up with a
    label that survives the next patch release.
    """
    if provider.spec.kind != "runtime":
        return ""
    parts = resolved.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else resolved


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
    return store.migrate_layout(path, runtime_names, global_store=store.global_home())


def _migrate_any_store() -> None:
    """Convert whichever stores this invocation can see.

    A runtime install may target the project store or the global one, so both
    are checked; each one records that it is done in its marker file.
    """
    seen: set[Path] = set()
    for candidate in (store.project_store(), store.global_home()):
        if candidate is None or candidate in seen:
            continue
        seen.add(candidate)
        _migrate_store(candidate)


# ---------------------------------------------------------------------------
# project environment
# ---------------------------------------------------------------------------
def _display_from_cwd(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


@app.command("init")
def init_cmd(
    python: str | None = typer.Option(
        None, "--python", help="pin the Python version, e.g. 3.11"
    ),
    node: str | None = typer.Option(
        None, "--node", help="pin the Node version, e.g. 22"
    ),
    go: str | None = typer.Option(None, "--go", help="pin the Go version, e.g. 1.27"),
    jdk: str | None = typer.Option(None, "--jdk", help="pin the JDK version, e.g. 21"),
    rust: str | None = typer.Option(
        None, "--rust", help="pin the Rust version, e.g. 1.91"
    ),
    force: bool = typer.Option(
        False, "--force", help="overwrite an existing envxx.toml"
    ),
) -> None:
    """Create envxx.toml from version files or explicit --<runtime> flags."""
    root = project.import_root()
    overrides = {
        name: value
        for name, value in (
            ("python", python),
            ("node", node),
            ("go", go),
            ("jdk", jdk),
            ("rust", rust),
        )
        if value is not None
    }
    detected = project.import_manifest(root, force=force, overrides=overrides or None)
    out.print(f"wrote {_display_from_cwd(root / project.MANIFEST_NAME)}")
    for name in sorted(detected):
        out.print(f"[dim]{name} {detected[name]}[/dim]")
    out.print("[dim]next: envxx sync[/dim]")


@app.command("sync")
def sync_cmd(
    locked: bool = typer.Option(
        False, "--locked", help="use envxx.lock exactly and fail on drift"
    ),
    offline: bool = typer.Option(
        False, "--offline", help="use only archives already in downloads/"
    ),
    update: bool = typer.Option(
        False, "--update", "-U", help="resolve the newest matching runtimes"
    ),
    import_: bool = typer.Option(
        False,
        "--import",
        help="create envxx.toml from .python-version, .nvmrc, go.mod and friends",
    ),
    force: bool = typer.Option(
        False, "--force", help="overwrite envxx.toml when used with --import"
    ),
) -> None:
    """Install the runtimes and native dependencies declared in envxx.toml."""
    if locked and update:
        raise UsageError("--locked and --update cannot be combined")
    root = project.find_project()
    if import_:
        if root is None:
            root = project.import_root()
        detected = project.import_manifest(root, force=force)
        out.print(f"wrote {_display_from_cwd(root / project.MANIFEST_NAME)}")
        for name in sorted(detected):
            out.print(f"[dim]{name} {detected[name]}[/dim]")
    elif root is None:
        raise UsageError("no envxx.toml found; run 'envxx sync --import' or create one")

    versions = project.sync(root, locked=locked, offline=offline, update=update)
    for name in sorted(versions):
        out.print(f"{name} {versions[name]}")
    out.print("[dim]project environment ready[/dim]")


@app.command("lock")
def lock_cmd(
    update: bool = typer.Option(
        False, "--update", "-U", help="ask the catalogue instead of cached archives"
    ),
    offline: bool = typer.Option(
        False, "--offline", help="use only archives already in downloads/"
    ),
) -> None:
    """Resolve envxx.toml and write runtime and native-lock references."""
    if update and offline:
        raise UsageError("--update and --offline cannot be combined")
    root = project.find_project()
    if root is None:
        raise UsageError("no envxx.toml found")
    versions = project.lock_project(root, update=update, offline=offline)
    out.print(f"wrote {_display_from_cwd(root / project.LOCK_NAME)}")
    for name in sorted(versions):
        out.print(f"{name} {versions[name]}")


@app.command("status")
def status_cmd(
    json_output: bool = typer.Option(
        False, "--json", help="print a machine-readable summary"
    ),
) -> None:
    """Show requested, locked and installed runtimes and dependencies."""
    root = project.find_project()
    if root is None:
        raise UsageError("no envxx.toml found")
    manifest = project.load_manifest(root)
    rows, ok = project.status(root)
    package_rows, packages_ok = deps.status(root, manifest, project.load_packages(root))
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "root": str(root),
                    "runtimes": rows,
                    "dependencies": package_rows,
                    "ok": ok and packages_ok,
                },
                ensure_ascii=False,
            )
        )
        if not ok or not packages_ok:
            raise _ExitCode(1)
        return

    table = Table(title=f"{root.name} environment", header_style="bold")
    for column in ("tool", "requested", "locked", "project", "global", "state"):
        table.add_column(column)
    for row in rows:
        table.add_row(
            row["tool"],
            row["requested"],
            row["locked"],
            row["project"],
            row["global"],
            row["state"],
        )
    out.print(table)

    if package_rows:
        package_table = Table(title="dependencies", header_style="bold")
        for column in ("tool", "manager", "file", "state"):
            package_table.add_column(column)
        for row in package_rows:
            package_table.add_row(
                row["tool"], row["manager"], row["file"], row["state"]
            )
        out.print(package_table)

    if not ok or not packages_ok:
        raise _ExitCode(1)


@app.command(
    "exec",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def exec_cmd(
    ctx: typer.Context,
    offline: bool = typer.Option(
        False, "--offline", help="use only installed or downloaded runtimes"
    ),
) -> None:
    """Run a command with the project's runtimes first on PATH."""
    args = list(ctx.args)
    if args and args[0] == "--":
        args = args[1:]
    if not args:
        raise UsageError("usage: envxx exec [--] <command> [args...]")
    root = project.find_project()
    if root is None:
        raise UsageError("no envxx.toml found")
    raise _ExitCode(project.run_in_project(root, args, offline=offline))


@app.command("task")
def task_cmd(
    name: str | None = typer.Argument(None, help="task name; omit to list them"),
    offline: bool = typer.Option(
        False, "--offline", help="use only installed or downloaded runtimes"
    ),
) -> None:
    """Run a declared task, or list the tasks when no name is given."""
    root = project.find_project()
    if root is None:
        raise UsageError("no envxx.toml found")
    if name is None:
        manifest = project.load_manifest(root)
        if not manifest.tasks:
            out.print("[dim]no tasks declared in envxx.toml[/dim]")
            return
        table = Table(title=f"{root.name} tasks", header_style="bold")
        table.add_column("task")
        table.add_column("command")
        for task_name in sorted(manifest.tasks):
            table.add_row(task_name, manifest.tasks[task_name]["cmd"])
        out.print(table)
        return
    raise _ExitCode(project.run_task(root, name, offline=offline))


@app.command("shell")
def shell_cmd(
    offline: bool = typer.Option(
        False, "--offline", help="use only installed or downloaded runtimes"
    ),
) -> None:
    """Start an interactive shell in this project's environment."""
    root = project.find_project()
    if root is None:
        raise UsageError("no envxx.toml found")
    raise _ExitCode(project.run_shell(root, offline=offline))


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


def _shim_target(path: Path) -> str:
    """The executable a shim points at, as an absolute path.

    The stored value is relative so the store can move; what the user needs
    to see is the file the command will actually run.
    """
    relative = shims.target_of(path)
    if not relative:
        return ""
    return str((path.parent / relative).resolve())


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


@app.command("bin")
def bin_cmd() -> None:
    """List the launcher shims in the bin directory and how to put them on PATH."""
    found = shims.existing()
    folder = shims.shim_dir()

    if not found:
        err.print("[dim]no shims yet; 'envxx <tool> set-path' creates one[/dim]")
        return

    # a command has one file per platform convention (bat and cmd on
    # Windows); listing both rows would read as two separate commands
    grouped: dict[str, list[Path]] = {}
    for path in found:
        grouped.setdefault(path.stem, []).append(path)

    # Plain lines, not a rich table: a table is laid out to the terminal
    # width and truncates a long path, which is the one thing the reader
    # needs whole. Two aligned columns still read fine.
    table = Table(title="envxx bin", header_style="bold", box=None, pad_edge=False)
    table.add_column("command", no_wrap=True)
    table.add_column("runs", no_wrap=True)
    for name in sorted(grouped):
        table.add_row(name, _shim_target(grouped[name][0]))
    # a Console wider than any terminal: rich shrinks a table to the output
    # width, and a path cut in half is exactly what the reader cannot use
    wide = Console(width=max(200, shutil.get_terminal_size().columns))
    wide.print(table)

    on_path = any(
        Path(entry).expanduser() == folder
        for entry in envvars.read_path().split(os.pathsep)
        if entry
    )
    if not on_path:
        err.print(
            f"[dim]{folder} is not on PATH; "
            f"run 'envxx set-path {folder}' to add it[/dim]"
        )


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
_MACHINE_READ_COMMANDS = ("where", "bin", "self-update")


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

    try:
        if argv:
            # 'envxx -g node22 x.js' and 'envxx node22 -g x.js' both mean "use
            # the global copy". Only the first argument position is checked:
            # past it, '-g' belongs to the tool (node -g, python -g are real
            # flags), and rewriting arguments the user meant to pass through
            # would break those.
            global_ = False
            if argv[0] in ("-g", "--global"):
                global_ = True
                argv = argv[1:]
            if not argv:
                raise UsageError("usage: envxx [-g] <tool>[@version] [args...]")

            token, rest = argv[0], argv[1:]
            if rest and rest[0] in ("-g", "--global"):
                global_ = True
                rest = rest[1:]
                argv = [token, *rest]
            spec = _find_spec(token)
            # 'node -v' passes a flag, so it means "execute", not "manage";
            # bare 'node', 'node list' and 'node --help' belong to envxx.
            flag_run = (
                spec is not None
                and bool(rest)
                and rest[0].startswith("-")
                and rest[0] not in ("-h", "--help")
            )
            bare_app_run = spec is not None and spec.kind == "app" and not rest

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
                return _dispatch_run(token, rest, global_=global_)
            # A manage command is parsed by Typer, not here, so the flag has
            # to be put back into argv: '-g node list' must reach
            # 'node list -g' instead of being silently dropped.
            if global_ and spec is not None and rest and rest[0] in GLOBAL_COMMANDS:
                argv = [argv[0], argv[1], "-g", *argv[2:]]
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
