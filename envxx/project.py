"""Project-level environment manifests and lock files.

EnvXX has always been able to keep a runtime copy inside a checkout; this
module makes that copy *declared*. A project carries an ``envxx.toml`` with
the versions it wants and an ``envxx.lock`` with the exact versions a machine
resolved. ``sync`` installs the lock into the project store, ``exec`` runs a
command with that store's launchers first on PATH, and ``status`` reports the
three states that matter: requested, locked, installed.

The lock deliberately contains runtime versions only. Package graphs stay in
the native lockfiles (uv.lock, package-lock.json, Cargo.lock, go.sum), which
EnvXX does not try to reimplement.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:  # Python 3.11+
    import tomllib as _toml
except ModuleNotFoundError:  # pragma: no cover - exercised on 3.10
    import tomli as _toml  # type: ignore[no-redef]

from . import __version__, store
from . import install as installer
from .errors import UsageError
from .platforms import detect_platform
from .providers import provider_types, tool_specs
from .providers.spec import ToolSpec
from .versions import best_match, version_key

MANIFEST_NAME = "envxx.toml"
LOCK_NAME = "envxx.lock"
LOCK_SCHEMA = 1

_VERSION_TOKEN = re.compile(r"\d+(?:\.\d+)*(?:[a-z]+\d+)?")
_LATEST = {"", "*", "latest", "any"}


@dataclass(frozen=True)
class Manifest:
    root: Path
    name: str
    runtimes: dict[str, str]
    env: dict[str, str]
    config: dict[str, dict[str, Any]]
    tasks: dict[str, dict[str, Any]]


# ---------------------------------------------------------------------------
# files and discovery
# ---------------------------------------------------------------------------
def find_project(start: Path | None = None) -> Path | None:
    """The nearest directory carrying envxx.toml, at or above start.

    The walk stops where store.project_store() stops: the home directory and
    the first repository root. A manifest above a checkout would otherwise
    govern every repository below it.
    """
    current = (start or Path.cwd()).resolve()
    stop = Path.home().resolve()
    for candidate in (current, *current.parents):
        if candidate == stop:
            return None
        if (candidate / MANIFEST_NAME).is_file():
            return candidate
        if (candidate / ".git").exists():
            return None
    return None


def import_root(start: Path | None = None) -> Path:
    """Where 'sync --import' writes a manifest: the repository root, or cwd."""
    current = (start or Path.cwd()).resolve()
    stop = Path.home().resolve()
    for candidate in (current, *current.parents):
        if candidate == stop:
            break
        if (candidate / ".git").exists():
            return candidate
    return current


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        # utf-8-sig tolerates the BOM Windows editors like to add
        data = _toml.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise UsageError(f"cannot read {path}: {exc}") from None
    except ValueError as exc:
        raise UsageError(f"{path} is not valid TOML: {exc}") from None
    if not isinstance(data, dict):
        raise UsageError(f"{path} must contain a TOML table")
    return data


def _quoted(value: object) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _key(value: str) -> str:
    return value if re.fullmatch(r"[A-Za-z0-9_-]+", value) else _quoted(value)


def load_manifest(root: Path) -> Manifest:
    path = root / MANIFEST_NAME
    data = _load_toml(path)

    table = data.get("runtime") or {}
    if not isinstance(table, dict):
        raise UsageError(f"[runtime] in {path} must be a table")
    runtimes: dict[str, str] = {}
    for raw_name, raw_value in table.items():
        spec = runtime_spec(str(raw_name))
        if isinstance(raw_value, dict):
            raw_value = raw_value.get("version")
        if raw_value is None:
            raise UsageError(f"runtime {raw_name} in {path} has no version")
        value = str(raw_value).strip()
        if not value:
            raise UsageError(f"runtime {raw_name} in {path} has an empty version")
        runtimes[spec.name] = value

    env_table = data.get("env") or {}
    if not isinstance(env_table, dict):
        raise UsageError(f"[env] in {path} must be a table")
    env: dict[str, str] = {}
    for key, value in env_table.items():
        if str(key).upper() == "PATH":
            raise UsageError(
                f"PATH cannot be set in {path}; envxx prepends the project "
                f"runtime directories itself"
            )
        if not isinstance(value, str):
            raise UsageError(f"environment variable {key} in {path} must be a string")
        env[str(key)] = value

    project = data.get("project") or {}
    name = ""
    if isinstance(project, dict):
        name = str(project.get("name") or "")

    config: dict[str, dict[str, Any]] = {}
    for section in ("python", "node", "go", "rust", "jdk"):
        table = data.get(section)
        if table is None:
            continue
        if not isinstance(table, dict):
            raise UsageError(f"[{section}] in {path} must be a table")
        config[section] = {str(key): value for key, value in table.items()}

    tasks: dict[str, dict[str, Any]] = {}
    task_table = data.get("tasks") or {}
    if not isinstance(task_table, dict):
        raise UsageError(f"[tasks] in {path} must be a table")
    for task_name, value in task_table.items():
        if isinstance(value, str):
            tasks[str(task_name)] = {"cmd": value, "env": {}}
            continue
        if not isinstance(value, dict) or not isinstance(value.get("cmd"), str):
            raise UsageError(f"task {task_name} in {path} needs a cmd string")
        task_env = value.get("env") or {}
        if not isinstance(task_env, dict):
            raise UsageError(f"task {task_name} env in {path} must be a table")
        for key, item in task_env.items():
            if not isinstance(item, str):
                raise UsageError(f"task {task_name} env {key} must be a string")
        tasks[str(task_name)] = {
            "cmd": value["cmd"],
            "env": {str(k): v for k, v in task_env.items()},
        }

    return Manifest(
        root=root,
        name=name,
        runtimes=runtimes,
        env=env,
        config=config,
        tasks=tasks,
    )


def write_manifest(
    root: Path,
    runtimes: dict[str, str],
    *,
    name: str = "",
    env: dict[str, str] | None = None,
) -> Path:
    lines: list[str] = []
    if name:
        lines.extend(["[project]", f"name = {_quoted(name)}", ""])
    lines.append("[runtime]")
    for tool in sorted(runtimes):
        lines.append(f"{_key(tool)} = {_quoted(runtimes[tool])}")
    if env:
        lines.extend(["", "[env]"])
        for key in sorted(env):
            lines.append(f"{_key(key)} = {_quoted(env[key])}")
    path = root / MANIFEST_NAME
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return path


def load_lock(root: Path) -> dict[str, str] | None:
    path = root / LOCK_NAME
    if not path.is_file():
        return None
    data = _load_toml(path)
    schema = data.get("schema")
    if schema != LOCK_SCHEMA:
        raise UsageError(
            f"{path} has schema {schema!r}; this envxx understands {LOCK_SCHEMA}"
        )
    table = data.get("runtimes") or {}
    if not isinstance(table, dict):
        raise UsageError(f"[runtimes] in {path} must be a table")
    versions: dict[str, str] = {}
    for raw_name, raw_value in table.items():
        spec = runtime_spec(str(raw_name))
        if isinstance(raw_value, dict):
            raw_value = raw_value.get("version")
        if not isinstance(raw_value, str) or not raw_value:
            raise UsageError(f"runtime {raw_name} in {path} has no version")
        versions[spec.name] = raw_value
    return versions


def load_packages(root: Path) -> dict[str, dict[str, str]]:
    """Native package-manager lock references recorded in envxx.lock."""
    path = root / LOCK_NAME
    if not path.is_file():
        return {}
    data = _load_toml(path)
    table = data.get("packages") or {}
    if not isinstance(table, dict):
        raise UsageError(f"[packages] in {path} must be a table")
    packages: dict[str, dict[str, str]] = {}
    for raw_tool, entry in table.items():
        if not isinstance(entry, dict):
            raise UsageError(f"packages.{raw_tool} in {path} must be a table")
        manager = entry.get("manager")
        file = entry.get("file")
        digest = entry.get("sha256")
        if not isinstance(manager, str) or not isinstance(file, str):
            raise UsageError(
                f"packages.{raw_tool} in {path} needs manager and file strings"
            )
        packages[str(raw_tool)] = {
            "manager": manager,
            "file": file,
            "sha256": digest if isinstance(digest, str) else "",
        }
    return packages


def write_lock(
    root: Path,
    versions: dict[str, str],
    *,
    packages: dict[str, dict[str, str]] | None = None,
) -> Path:
    lines = [
        f"schema = {LOCK_SCHEMA}",
        f"generated_by = {_quoted('envxx ' + __version__)}",
        "",
    ]
    for tool in sorted(versions):
        lines.extend(
            [f"[runtimes.{_key(tool)}]", f"version = {_quoted(versions[tool])}", ""]
        )
    for tool in sorted(packages or {}):
        entry = packages[tool]
        lines.extend(
            [
                f"[packages.{_key(tool)}]",
                f"manager = {_quoted(entry['manager'])}",
                f"file = {_quoted(entry['file'])}",
                f"sha256 = {_quoted(entry.get('sha256', ''))}",
                "",
            ]
        )
    path = root / LOCK_NAME
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return path


def lock_is_current(manifest: Manifest, lock: dict[str, str] | None) -> bool:
    if lock is None:
        return False
    if set(lock) != set(manifest.runtimes):
        return False
    return all(
        _matches(lock[name], constraint)
        for name, constraint in manifest.runtimes.items()
    )


# ---------------------------------------------------------------------------
# version resolution
# ---------------------------------------------------------------------------
def runtime_spec(name: str) -> ToolSpec:
    for spec in tool_specs():
        if spec.kind != "runtime":
            continue
        if name == spec.name or name in spec.selector_prefixes:
            return spec
    raise UsageError(f"unknown runtime in {MANIFEST_NAME}: {name}")


def _provider(spec: ToolSpec):
    return provider_types()[spec.name](detect_platform())


def _query(constraint: str) -> str:
    match = _VERSION_TOKEN.search(str(constraint))
    return match.group(0) if match else str(constraint).strip()


def _is_latest(constraint: str) -> bool:
    return str(constraint).strip().lower() in _LATEST


def _pick(candidates: list[str], constraint: str) -> str | None:
    if _is_latest(constraint):
        return max(candidates, key=version_key) if candidates else None
    return best_match(candidates, _query(constraint))


def _matches(version: str, constraint: str) -> bool:
    if _is_latest(constraint):
        return True
    return best_match([version], _query(constraint)) == version


def _resolve_remote(provider, constraint: str) -> str:
    if _is_latest(constraint):
        return provider.default_version()
    return provider.resolve(_query(constraint))


def resolve_versions(
    root: Path,
    runtimes: dict[str, str],
    *,
    update: bool = False,
    offline: bool = False,
) -> dict[str, str]:
    """Exact versions for a manifest, preferring what is already local.

    The project store comes first: a version already installed there is the
    environment this checkout actually has, and locking an older cached
    archive beside it would silently downgrade a run. Then downloads/, then
    the catalogue. 'update' skips both local sources and asks the catalogue;
    'offline' never asks, so a missing archive is an error.
    """
    resolved: dict[str, str] = {}
    store_root = runtime_root(root)
    for raw_name, constraint in runtimes.items():
        spec = runtime_spec(raw_name)
        version = None
        if not update:
            installed = store.versions_in(store_root, spec.name, "runtime")
            version = _pick(installed, constraint)
        if version is None and not update:
            version = _pick(installer.cached_versions(_provider(spec)), constraint)
        if version is None:
            if offline:
                raise UsageError(
                    f"{spec.name} {constraint}: no complete cached archive "
                    f"matches, and --offline forbids the catalogue"
                )
            version = _resolve_remote(_provider(spec), constraint)
        resolved[spec.name] = version
    return resolved


def runtime_root(root: Path) -> Path:
    """The store a project's runtimes live in for this process."""
    if os.environ.get(store.HOME_ENV):
        return store.global_home()
    return store.project_target(root)


def install_versions(
    root: Path, versions: dict[str, str], *, offline: bool = False
) -> None:
    store_root = runtime_root(root)
    for name in sorted(versions):
        spec = runtime_spec(name)
        version = versions[name]
        if version in store.versions_in(store_root, spec.name, "runtime"):
            continue
        provider = _provider(spec)
        if offline and version not in installer.cached_versions(provider):
            raise UsageError(
                f"{spec.name} {version} is not installed and has no complete "
                f"cached archive; --offline cannot continue"
            )
        installer.install(provider, version, scope="project", project_root=root)


# ---------------------------------------------------------------------------
# sync and status
# ---------------------------------------------------------------------------
def lock_project(
    root: Path, *, update: bool = False, offline: bool = False
) -> dict[str, str]:
    """Resolve the manifest and record the exact runtime versions."""
    manifest = load_manifest(root)
    if not manifest.runtimes:
        raise UsageError(f"{root / MANIFEST_NAME} declares no runtimes")
    versions = resolve_versions(root, manifest.runtimes, update=update, offline=offline)
    from . import deps

    packages = deps.lock_packages(root, manifest)
    write_lock(root, versions, packages=packages)
    return versions


def sync(
    root: Path, *, locked: bool = False, offline: bool = False, update: bool = False
) -> dict[str, str]:
    manifest = load_manifest(root)
    if not manifest.runtimes:
        raise UsageError(f"{root / MANIFEST_NAME} declares no runtimes")
    if locked and update:
        raise UsageError("--locked and --update cannot be combined")
    if update and offline:
        raise UsageError("--update and --offline cannot be combined")

    lock = load_lock(root)
    if locked:
        if lock is None:
            raise UsageError("envxx.lock is missing; run 'envxx sync' or 'envxx lock'")
        if not lock_is_current(manifest, lock):
            raise UsageError(
                "envxx.lock is out of date with envxx.toml; run 'envxx sync'"
            )
        versions = lock
    elif update or lock is None or not lock_is_current(manifest, lock):
        versions = resolve_versions(
            root, manifest.runtimes, update=update, offline=offline
        )
    else:
        versions = lock

    install_versions(root, versions, offline=offline)
    from . import deps

    packages = deps.sync_packages(
        root, manifest, versions, locked=locked, offline=offline
    )
    previous_packages = load_packages(root)
    if not locked and (
        lock is None or versions != lock or packages != previous_packages
    ):
        write_lock(root, versions, packages=packages)
    return versions


def status(root: Path) -> tuple[list[dict[str, Any]], bool]:
    manifest = load_manifest(root)
    lock = load_lock(root)
    current = lock_is_current(manifest, lock)
    project_root = runtime_root(root)
    rows: list[dict[str, Any]] = []
    ok = True
    for name in sorted(manifest.runtimes):
        spec = runtime_spec(name)
        locked = lock.get(spec.name) if lock else None
        project_versions = store.versions_in(project_root, spec.name, "runtime")
        global_versions = store.versions_in(store.global_home(), spec.name, "runtime")
        if lock is None:
            state = "no lock"
        elif not current:
            state = "lock stale"
        elif locked not in project_versions:
            state = "not installed"
        else:
            state = "ok"
        if state != "ok":
            ok = False
        rows.append(
            {
                "tool": spec.name,
                "requested": manifest.runtimes[name],
                "locked": locked or "-",
                "project": ", ".join(project_versions) or "-",
                "global": ", ".join(global_versions) or "-",
                "state": state,
            }
        )
    return rows, ok


# ---------------------------------------------------------------------------
# execution
# ---------------------------------------------------------------------------
def project_env(
    root: Path, manifest: Manifest, versions: dict[str, str]
) -> dict[str, str]:
    """The child environment a project command runs in.

    Only the project store is put in front. A global copy with the same
    version is deliberately not consulted: a manifest means this checkout's
    environment, not whatever happens to be on the machine.
    """
    env = dict(os.environ)
    store_root = runtime_root(root)
    prefixes: list[str] = []
    for name in sorted(versions):
        spec = runtime_spec(name)
        base = store_root / "runtime" / spec.name / versions[name]
        for sub in ("Contents/Home/bin", "Contents/Home", "Scripts", "bin"):
            path = base / sub
            if path.is_dir():
                prefixes.append(str(path))
        prefixes.append(str(base))
        if spec.name == "jdk":
            env["JAVA_HOME"] = str(
                base / "Contents/Home" if (base / "Contents/Home").is_dir() else base
            )
        elif spec.name == "go":
            env["GOROOT"] = str(base)
            # the manifest pins Go; never let the go command fetch another one
            env["GOTOOLCHAIN"] = "local"

    node_bin = root / "node_modules" / ".bin"
    if node_bin.is_dir():
        prefixes.append(str(node_bin))

    seen: set[str] = set()
    ordered = [p for p in prefixes if not (p in seen or seen.add(p))]
    existing = env.get("PATH", "")
    env["PATH"] = os.pathsep.join(ordered + [existing])
    env.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    env.update(manifest.env)
    return env


def ensure_ready(
    root: Path, *, offline: bool = False
) -> tuple[Manifest, dict[str, str]]:
    manifest = load_manifest(root)
    lock = load_lock(root)
    if lock is None:
        raise UsageError("envxx.lock is missing; run 'envxx sync' first")
    if not lock_is_current(manifest, lock):
        raise UsageError("envxx.lock is out of date with envxx.toml; run 'envxx sync'")
    install_versions(root, lock, offline=offline)
    return manifest, lock


def _command_argv(executable: str, args: list[str]) -> list[str]:
    path = Path(executable)
    if os.name == "nt" and path.suffix.lower() in (".cmd", ".bat"):
        return ["cmd", "/c", str(path), *args]
    return [str(path), *args]


def run_in_project(root: Path, args: list[str], *, offline: bool = False) -> int:
    manifest, versions = ensure_ready(root, offline=offline)
    env = project_env(root, manifest, versions)
    executable = shutil.which(args[0], path=env.get("PATH", ""))
    if executable is None:
        if Path(args[0]).is_file():
            executable = args[0]
        else:
            raise UsageError(f"command not found: {args[0]}")
    try:
        completed = subprocess.run(
            _command_argv(executable, args[1:]), env=env, check=False
        )
    except FileNotFoundError as exc:
        raise UsageError(f"cannot execute {executable}: {exc}") from None
    except KeyboardInterrupt:
        return 130
    return completed.returncode


def run_task(root: Path, name: str, *, offline: bool = False) -> int:
    """Run one [tasks] entry at the project root with the project env."""
    manifest, versions = ensure_ready(root, offline=offline)
    task = manifest.tasks.get(name)
    if task is None:
        known = ", ".join(sorted(manifest.tasks)) or "none"
        raise UsageError(f"no task {name!r} in envxx.toml (known: {known})")
    env = project_env(root, manifest, versions)
    env.update(task["env"])
    command = task["cmd"]
    argv = (
        ["cmd", "/c", command]
        if os.name == "nt"
        else [os.environ.get("SHELL", "/bin/sh"), "-c", command]
    )
    try:
        completed = subprocess.run(argv, cwd=root, env=env, check=False)
    except FileNotFoundError as exc:
        raise UsageError(f"cannot run task {name}: {exc}") from None
    except KeyboardInterrupt:
        return 130
    return completed.returncode


def run_shell(root: Path, *, offline: bool = False) -> int:
    """Start an interactive shell in the project environment."""
    manifest, versions = ensure_ready(root, offline=offline)
    env = project_env(root, manifest, versions)
    if os.name == "nt":
        shell = os.environ.get("COMSPEC") or "cmd.exe"
    else:
        shell = os.environ.get("SHELL") or "/bin/sh"
    try:
        completed = subprocess.run([shell], cwd=root, env=env, check=False)
    except FileNotFoundError as exc:
        raise UsageError(f"cannot start shell {shell}: {exc}") from None
    except KeyboardInterrupt:
        return 130
    return completed.returncode


# ---------------------------------------------------------------------------
# importing existing version files
# ---------------------------------------------------------------------------
def _version_token(text: str) -> str | None:
    match = _VERSION_TOKEN.search(str(text))
    return match.group(0) if match else None


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""


def _tool_versions(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in _read_text(root / ".tool-versions").splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[0].startswith("#"):
            continue
        token = _version_token(parts[1])
        if token:
            result[parts[0].lower()] = token
    return result


def _python_from_pyproject(root: Path) -> str | None:
    path = root / "pyproject.toml"
    if not path.is_file():
        return None
    data = _load_toml(path)
    project = data.get("project") or {}
    if isinstance(project, dict):
        token = _version_token(str(project.get("requires-python") or ""))
        if token:
            return token
    poetry = (data.get("tool") or {}).get("poetry") or {}
    if isinstance(poetry, dict):
        deps = poetry.get("dependencies") or {}
        if isinstance(deps, dict):
            token = _version_token(str(deps.get("python") or ""))
            if token:
                return token
    return None


def _node_from_package_json(root: Path) -> str | None:
    path = root / "package.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    engines = data.get("engines") or {}
    if isinstance(engines, dict):
        token = _version_token(str(engines.get("node") or ""))
        if token:
            return token
    volta = data.get("volta") or {}
    if isinstance(volta, dict):
        token = _version_token(str(volta.get("node") or ""))
        if token:
            return token
    return None


def _go_from_mod(root: Path) -> str | None:
    text = _read_text(root / "go.mod")
    toolchain = re.search(r"^toolchain\s+go(\S+)", text, re.MULTILINE)
    if toolchain:
        return toolchain.group(1)
    go = re.search(r"^go\s+(\S+)", text, re.MULTILINE)
    return go.group(1) if go else None


def _rust_from_toolchain(root: Path) -> str | None:
    path = root / "rust-toolchain.toml"
    if path.is_file():
        data = _load_toml(path)
        toolchain = data.get("toolchain") or {}
        if isinstance(toolchain, dict):
            channel = str(toolchain.get("channel") or "")
            token = _version_token(channel)
            if token and channel.strip()[0].isdigit():
                return token
            if channel.strip() == "stable":
                return "latest"
    plain = _read_text(root / "rust-toolchain").strip()
    token = _version_token(plain)
    if token and plain and plain[0].isdigit():
        return token
    if plain == "stable":
        return "latest"
    return None


def _jdk_from_files(root: Path) -> str | None:
    for candidate in (".java-version", ".sdkmanrc"):
        text = _read_text(root / candidate)
        if not text:
            continue
        if candidate == ".sdkmanrc":
            match = re.search(r"^java\s*=\s*(\S+)", text, re.MULTILINE)
            if not match:
                continue
            text = match.group(1)
        token = _version_token(text)
        if token:
            return token
    return None


def detect_manifest(root: Path) -> dict[str, str]:
    """Runtime constraints inferred from the files a repository already has."""
    tools = _tool_versions(root)
    detected: dict[str, str] = {}

    python = _read_text(root / ".python-version").strip().splitlines()
    if python:
        token = _version_token(python[0])
        if token:
            detected["python"] = token
    if "python" not in detected and tools.get("python"):
        detected["python"] = tools["python"]
    if "python" not in detected:
        token = _python_from_pyproject(root)
        if token:
            detected["python"] = token

    for name in (".nvmrc", ".node-version"):
        text = _read_text(root / name).strip()
        if text:
            token = _version_token(text)
            if token:
                detected["node"] = token
                break
    if "node" not in detected and tools.get("node"):
        detected["node"] = tools["node"]
    if "node" not in detected and tools.get("nodejs"):
        detected["node"] = tools["nodejs"]
    if "node" not in detected:
        token = _node_from_package_json(root)
        if token:
            detected["node"] = token

    go = _go_from_mod(root)
    if go:
        detected["go"] = go
    elif tools.get("go"):
        detected["go"] = tools["go"]
    elif tools.get("golang"):
        detected["go"] = tools["golang"]

    rust = _rust_from_toolchain(root)
    if rust:
        detected["rust"] = rust
    elif tools.get("rust"):
        detected["rust"] = tools["rust"]

    jdk = _jdk_from_files(root)
    if jdk:
        detected["jdk"] = jdk
    elif tools.get("java"):
        detected["jdk"] = tools["java"]

    if not detected:
        raise UsageError(
            "no runtime versions found; add a [runtime] table to envxx.toml "
            "or one of .python-version, .nvmrc, go.mod, rust-toolchain.toml"
        )
    return detected


def _canonical_runtimes(values: dict[str, str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_name, raw_value in values.items():
        value = str(raw_value).strip()
        if not value:
            raise UsageError(f"runtime {raw_name} has an empty version")
        if not _is_latest(value) and not _VERSION_TOKEN.search(value):
            raise UsageError(f"runtime {raw_name} version {value!r} has no number")
        result[runtime_spec(raw_name).name] = value
    return result


def import_manifest(
    root: Path,
    *,
    force: bool = False,
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    path = root / MANIFEST_NAME
    if path.exists() and not force:
        raise UsageError(f"{path} already exists; use --force to overwrite it")
    try:
        detected = detect_manifest(root)
    except UsageError:
        if not overrides:
            raise
        detected = {}
    if overrides:
        detected.update(_canonical_runtimes(overrides))
    if not detected:
        raise UsageError(
            "no runtime versions found; pass --python, --node, --go, --jdk "
            "or --rust, or create envxx.toml by hand"
        )
    write_manifest(root, detected, name=root.name)
    return detected
