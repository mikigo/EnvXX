from __future__ import annotations

import os
import subprocess
from pathlib import Path

from . import store
from .errors import InstallError
from .providers import Provider

# npm.cmd cannot be exec'd directly by subprocess on Windows; it needs cmd /c.
_CMD_INTERPRETERS = ("cmd", "/c")


def _prepare_argv(exe: Path, args: list[str]) -> list[str]:
    if os.name == "nt" and exe.suffix.lower() in (".cmd", ".bat"):
        return [*_CMD_INTERPRETERS, str(exe), *args]
    return [str(exe), *args]


def env_for(provider: Provider, version: str, *, scope: str | None = None) -> dict[str, str]:
    """Child env with the version's launcher dirs prepended to PATH."""
    env = dict(os.environ)
    root = store.version_dir(
        provider.spec.name, version, kind=provider.spec.kind, scope=scope
    )
    prefixes = []
    for sub in ("Scripts", "bin"):
        path = root / sub
        if path.is_dir():
            prefixes.append(path)
    prefixes.append(root)

    existing = env.get("PATH", "")
    env["PATH"] = os.pathsep.join([str(p) for p in prefixes] + [existing])
    env.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    return env


def resolve_command(
    provider: Provider,
    version: str,
    entrypoint: str | None = None,
    *,
    scope: str | None = None,
) -> tuple[Path, list[str]]:
    """Return (executable, leading args) for an entrypoint.

    Order: a declared entrypoint, then a console script a package manager left
    in the version dir ('pip install -e .' then 'envxx python3.11 envxx'),
    then '<default launcher> -m <module>' when the tool ships no launcher file
    at all (pip in python-build-standalone install_only archives).

    'scope' says which store holds this version. It is passed in because the
    caller already picked one -- run() prefers the project copy and falls back
    to the global one -- and searching the other store would report a present
    executable as missing.
    """
    name = entrypoint or provider.spec.default_entrypoint

    if provider.spec.declared_entrypoint(name) is not None:
        exe = provider.entrypoint_path(version, name, scope=scope)
        if exe.exists():
            return exe, []

        fallback = provider.module_fallback(name)
        if fallback:
            launcher_name, module = fallback
            launcher = provider.entrypoint_path(version, launcher_name, scope=scope)
            if launcher.exists():
                return launcher, ["-m", module]

        raise InstallError(f"{provider.spec.name} {version} has no {name} at {exe}")

    script = provider.script_path(version, name, scope=scope)
    if script is not None:
        return script, []

    hint = ""
    if provider.spec.script_dirs:
        tool = provider.spec.name
        hint = (
            f"; install it first, e.g. "
            f"envxx run {tool}@{version}:pip install {name}"
        )
    raise InstallError(f"{provider.spec.name} {version} has no {name}{hint}")


def run(
    provider: Provider,
    version: str,
    args: list[str],
    entrypoint: str | None = None,
    *,
    scope: str | None = None,
) -> int:
    exe, leading = resolve_command(provider, version, entrypoint, scope=scope)
    args = provider.augment_args(version, args)

    try:
        completed = subprocess.run(
            _prepare_argv(exe, [*leading, *args]),
            env=env_for(provider, version, scope=scope),
        )
    except KeyboardInterrupt:
        return 130
    except FileNotFoundError as exc:
        raise InstallError(f"cannot execute {exe}: {exc}") from None
    return completed.returncode


def which(
    provider: Provider,
    version: str,
    entrypoint: str | None = None,
    *,
    scope: str | None = None,
) -> str:
    exe, leading = resolve_command(provider, version, entrypoint, scope=scope)
    return " ".join([str(exe), *leading])
