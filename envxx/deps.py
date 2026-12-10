"""Native package-manager orchestration for a project environment.

EnvXX does not resolve package graphs. It detects the manager a repository
already uses, runs that manager against the project runtime, and records the
native lockfile's digest in envxx.lock. That keeps uv/pip/npm/pnpm/yarn/bun,
cargo, go and Maven/Gradle as the source of truth while giving EnvXX a
single sync/status surface across languages.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import project
from .errors import UsageError

# manager -> the file whose digest identifies the resolved dependency set
_NODE_LOCKS = {
    "npm": ("npm-shrinkwrap.json", "package-lock.json"),
    "pnpm": ("pnpm-lock.yaml",),
    "yarn": ("yarn.lock",),
    "bun": ("bun.lock", "bun.lockb"),
}


@dataclass
class PackagePlan:
    tool: str
    manager: str
    lock_file: Path | None
    commands: list[list[str]] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    label: str = ""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _relative(root: Path, path: Path | None) -> str:
    if path is None:
        return ""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _which(name: str, env: dict[str, str]) -> str | None:
    return shutil.which(name, path=env.get("PATH", ""))


def _argv(executable: str, args: list[str]) -> list[str]:
    path = Path(executable)
    if os.name == "nt" and path.suffix.lower() in (".cmd", ".bat"):
        return ["cmd", "/c", str(path), *args]
    return [str(path), *args]


def _run(argv: list[str], *, cwd: Path, env: dict[str, str], label: str) -> None:
    try:
        completed = subprocess.run(argv, cwd=cwd, env=env, check=False)
    except FileNotFoundError as exc:
        raise UsageError(f"{label}: cannot execute {argv[0]}: {exc}") from None
    if completed.returncode != 0:
        raise UsageError(f"{label} failed with exit code {completed.returncode}")


def _runtime_executable(root: Path, tool: str, version: str, name: str) -> Path:
    base = project.runtime_root(root) / "runtime" / tool / version
    candidates = [
        base / name,
        base / f"{name}.exe",
        base / "bin" / name,
        base / "bin" / f"{name}.exe",
        base / "bin" / f"{name}3",
        base / "Scripts" / name,
        base / "Scripts" / f"{name}.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise UsageError(
        f"{tool} {version} is not installed in this project; run 'envxx sync'"
    )


def _python_executable(root: Path, version: str) -> Path:
    return _runtime_executable(root, "python", version, "python")


def _find_uv(root: Path, env: dict[str, str], version: str) -> str:
    try:
        return str(_runtime_executable(root, "python", version, "uv"))
    except UsageError:
        pass
    found = _which("uv", env)
    if found:
        return found
    raise UsageError(
        "uv is needed for this project's Python dependencies but is not in "
        "the project runtime or on PATH; install it with "
        "'envxx python<version> pip install uv'"
    )


# ---------------------------------------------------------------------------
# lock targets (no manager must be run to describe these)
# ---------------------------------------------------------------------------
def _pyproject_has_dependencies(root: Path) -> bool:
    path = root / "pyproject.toml"
    if not path.is_file():
        return False
    data = project._load_toml(path)
    project_table = data.get("project") or {}
    if isinstance(project_table, dict) and project_table.get("dependencies"):
        return True
    groups = data.get("dependency-groups")
    if isinstance(groups, dict) and any(groups.values()):
        return True
    poetry = (data.get("tool") or {}).get("poetry") or {}
    if isinstance(poetry, dict):
        deps = poetry.get("dependencies") or {}
        if isinstance(deps, dict) and set(deps) - {"python"}:
            return True
    return False


def _python_lock(
    root: Path, config: dict[str, object]
) -> tuple[str, Path | None] | None:
    manager = str(config.get("manager") or "auto")
    if manager not in ("auto", "pip", "uv"):
        raise UsageError(f"unknown [python] manager: {manager}")
    requirements = config.get("requirements")
    req = root / str(requirements) if requirements else root / "requirements.txt"
    if not req.is_file():
        req = None
    uv_lock = root / "uv.lock"
    pyproject = root / "pyproject.toml"
    if manager == "auto":
        if uv_lock.is_file():
            manager = "uv"
        elif req:
            manager = "pip"
        elif _pyproject_has_dependencies(root):
            manager = "uv"
        else:
            return None
    if manager == "uv":
        if uv_lock.is_file():
            return "uv", uv_lock
        if req:
            return "uv", req
        if _pyproject_has_dependencies(root):
            return "uv", pyproject
        return None
    if req is None:
        if _pyproject_has_dependencies(root):
            return "pip", pyproject
        raise UsageError("python uses the pip manager but no requirements file exists")
    return "pip", req


def _node_manager(root: Path, config: dict[str, object]) -> str:
    configured = str(config.get("manager") or "auto")
    if configured != "auto":
        if configured not in _NODE_LOCKS:
            raise UsageError(f"unknown [node] manager: {configured}")
        return configured
    package = root / "package.json"
    if package.is_file():
        try:
            import json

            data = json.loads(package.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = {}
        declared = str(data.get("packageManager") or "")
        name = declared.split("@", 1)[0]
        if name in _NODE_LOCKS:
            return name
    for manager, names in _NODE_LOCKS.items():
        if any((root / name).is_file() for name in names):
            return manager
    return "npm"


def _node_lock(root: Path, config: dict[str, object]) -> tuple[str, Path | None] | None:
    if not (root / "package.json").is_file():
        return None
    manager = _node_manager(root, config)
    for name in _NODE_LOCKS[manager]:
        path = root / name
        if path.is_file():
            return manager, path
    try:
        import json

        data = json.loads((root / "package.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        data = {}
    has_deps = any(
        data.get(key)
        for key in (
            "dependencies",
            "devDependencies",
            "optionalDependencies",
            "peerDependencies",
            "bundledDependencies",
        )
    )
    if (
        not has_deps
        and not data.get("packageManager")
        and config.get("manager") is None
    ):
        return None
    return manager, None


def _jdk_manager(root: Path, config: dict[str, object]) -> str:
    configured = str(config.get("manager") or "auto")
    if configured != "auto":
        if configured not in ("maven", "gradle"):
            raise UsageError(f"unknown [jdk] manager: {configured}")
        return configured
    # Maven/Gradle are not bundled with a JDK. Only take over when the repo
    # carries its own wrapper; otherwise leave dependency resolution to the
    # developer's own tool rather than failing a runtime-only sync.
    if (root / "pom.xml").is_file() and any(
        (root / name).is_file() for name in ("mvnw", "mvnw.cmd")
    ):
        return "maven"
    if any(root.glob("build.gradle*")) and any(
        (root / name).is_file() for name in ("gradlew", "gradlew.bat")
    ):
        return "gradle"
    return ""


def _jdk_lock(root: Path, config: dict[str, object]) -> tuple[str, Path | None] | None:
    manager = _jdk_manager(root, config)
    if manager == "maven":
        return "maven", root / "pom.xml"
    if manager == "gradle":
        for name in ("build.gradle", "build.gradle.kts"):
            path = root / name
            if path.is_file():
                return "gradle", path
    return None


def _go_has_requirements(root: Path) -> bool:
    text = project._read_text(root / "go.mod")
    return bool(re.search(r"(?m)^\s*require\b", text))


def _rust_has_dependencies(root: Path) -> bool:
    text = project._read_text(root / "Cargo.toml")
    return bool(re.search(r"(?m)^\s*\[.*dependencies\]", text))


def expected_packages(
    root: Path, manifest: project.Manifest
) -> dict[str, dict[str, str | None]]:
    """The native lock each runtime's ecosystem would use, if any."""
    result: dict[str, dict[str, str | None]] = {}
    runtimes = set(manifest.runtimes)
    if "python" in runtimes:
        found = _python_lock(root, manifest.config.get("python", {}))
        if found:
            manager, path = found
            # pyproject.toml is a manifest, not a resolved lock; it only
            # becomes one once uv writes uv.lock during a sync.
            name = (
                _relative(root, path)
                if path and path.name != "pyproject.toml"
                else None
            )
            result["python"] = {"manager": manager, "file": name}
    if "node" in runtimes:
        found = _node_lock(root, manifest.config.get("node", {}))
        if found:
            manager, path = found
            result["node"] = {
                "manager": manager,
                "file": _relative(root, path) if path else None,
            }
    if "go" in runtimes and (root / "go.mod").is_file() and _go_has_requirements(root):
        path = root / "go.sum"
        result["go"] = {
            "manager": "go",
            "file": _relative(root, path) if path.is_file() else None,
        }
    if (
        "rust" in runtimes
        and (root / "Cargo.toml").is_file()
        and _rust_has_dependencies(root)
    ):
        path = root / "Cargo.lock"
        result["rust"] = {
            "manager": "cargo",
            "file": _relative(root, path) if path.is_file() else None,
        }
    if "jdk" in runtimes:
        found = _jdk_lock(root, manifest.config.get("jdk", {}))
        if found:
            manager, path = found
            result["jdk"] = {
                "manager": manager,
                "file": _relative(root, path) if path else None,
            }
    return result


def lock_packages(root: Path, manifest: project.Manifest) -> dict[str, dict[str, str]]:
    """Describe the native locks that already exist, without running anything."""
    result: dict[str, dict[str, str]] = {}
    for tool, expected in expected_packages(root, manifest).items():
        name = expected["file"]
        if not name:
            continue
        path = root / name
        if path.is_file():
            result[tool] = {
                "manager": str(expected["manager"]),
                "file": name,
                "sha256": _sha256(path),
            }
    return result


def check_locks(
    root: Path,
    manifest: project.Manifest,
    recorded: dict[str, dict[str, str]],
) -> None:
    """Fail when a native lock changed since envxx.lock was written."""
    for tool, expected in expected_packages(root, manifest).items():
        name = expected["file"]
        manager = str(expected["manager"])
        entry = recorded.get(tool)
        if not name:
            raise UsageError(
                f"{tool} has no native lock file; run 'envxx sync' to create one"
            )
        if entry is None:
            raise UsageError(f"{tool} is not recorded in envxx.lock; run 'envxx sync'")
        if entry.get("manager") != manager or entry.get("file") != name:
            raise UsageError(
                f"envxx.lock records {tool} {entry.get('manager')}/"
                f"{entry.get('file')}, but the project now uses {manager}/{name}"
            )
        path = root / name
        if not path.is_file():
            raise UsageError(f"{name} is missing; run 'envxx sync'")
        actual = _sha256(path)
        if entry.get("sha256") != actual:
            raise UsageError(
                f"{name} changed since envxx.lock was written; run 'envxx sync'"
            )


# ---------------------------------------------------------------------------
# plans
# ---------------------------------------------------------------------------
def _python_plan(
    root: Path,
    manifest: project.Manifest,
    versions: dict[str, str],
    *,
    offline: bool,
    locked: bool,
) -> PackagePlan | None:
    config = manifest.config.get("python", {})
    found = _python_lock(root, config)
    if found is None:
        return None
    manager, lock_file = found
    python = _python_executable(root, versions["python"])
    env = project.project_env(root, manifest, versions)
    commands: list[list[str]] = []

    if manager == "pip":
        assert lock_file is not None
        if lock_file.name == "pyproject.toml":
            if locked:
                raise UsageError(
                    "pip needs requirements.txt for 'sync --locked'; "
                    "use uv to generate uv.lock, or run 'envxx sync' without --locked"
                )
            args = [str(python), "-m", "pip", "install", "-e", str(root)]
        else:
            args = [str(python), "-m", "pip", "install", "-r", str(lock_file)]
        if config.get("hashes"):
            args.append("--require-hashes")
        if offline:
            args.append("--no-index")
        commands.append(args)
        return PackagePlan("python", "pip", lock_file, commands, env, "python pip")

    uv = _find_uv(root, env, versions["python"])
    if lock_file is not None and lock_file.name in ("uv.lock", "pyproject.toml"):
        if lock_file.name == "pyproject.toml" and locked:
            raise UsageError(
                "uv.lock is required for 'sync --locked'; run 'envxx sync' once"
            )
        if not locked:
            commands.append([uv, "lock", *(["--offline"] if offline else [])])
        exported = root / ".envxx" / "uv-requirements.txt"
        exported.parent.mkdir(parents=True, exist_ok=True)
        commands.append(
            [
                uv,
                "export",
                "--frozen",
                "--no-emit-project",
                "-o",
                str(exported),
                *(["--offline"] if offline else []),
            ]
        )
        commands.append(
            [
                uv,
                "pip",
                "sync",
                "--python",
                str(python),
                str(exported),
                *(["--offline"] if offline else []),
            ]
        )
        return PackagePlan("python", "uv", lock_file, commands, env, "python uv")

    assert lock_file is not None
    args = [
        uv,
        "pip",
        "install",
        "--python",
        str(python),
        "-r",
        str(lock_file),
    ]
    if config.get("hashes"):
        args.append("--require-hashes")
    if offline:
        args.append("--offline")
    commands.append(args)
    return PackagePlan("python", "uv", lock_file, commands, env, "python uv")


def _node_command(
    root: Path,
    manager: str,
    *,
    lock_file: Path | None,
    offline: bool,
    locked: bool,
    env: dict[str, str],
) -> tuple[list[str], dict[str, str]]:
    local_env = dict(env)
    if manager == "npm":
        npm = _which("npm", local_env)
        if not npm:
            raise UsageError("npm is not in the project's Node installation")
        args = [npm, "ci" if (locked and lock_file) else "install"]
        if offline:
            args.append("--offline")
        return args, local_env
    if manager == "pnpm":
        pnpm = _which("pnpm", local_env)
        if pnpm:
            args = [pnpm, "install"]
        else:
            corepack = _which("corepack", local_env)
            if not corepack:
                raise UsageError(
                    "pnpm is not installed; install it with corepack or put it on PATH"
                )
            args = [corepack, "pnpm", "install"]
        if locked:
            args.append("--frozen-lockfile")
        if offline:
            args.append("--offline")
        return args, local_env
    if manager == "yarn":
        yarn = _which("yarn", local_env)
        prefix: list[str] = []
        if not yarn:
            corepack = _which("corepack", local_env)
            if not corepack:
                raise UsageError(
                    "yarn is not installed; put it on PATH or use corepack"
                )
            prefix = [corepack, "yarn"]
        berry = (root / ".yarnrc.yml").is_file()
        args = [*prefix, "install"]
        if locked:
            args.append("--immutable" if berry else "--frozen-lockfile")
        if offline:
            local_env["YARN_ENABLE_NETWORK"] = "0"
            if not berry:
                args.append("--offline")
        if yarn:
            args = [yarn, *args]
        return args, local_env
    bun = _which("bun", local_env)
    if not bun:
        raise UsageError("bun is not installed")
    args = [bun, "install"]
    if locked:
        args.append("--frozen-lockfile")
    return args, local_env


def _node_plan(
    root: Path,
    manifest: project.Manifest,
    versions: dict[str, str],
    *,
    offline: bool,
    locked: bool,
) -> PackagePlan | None:
    found = _node_lock(root, manifest.config.get("node", {}))
    if found is None:
        return None
    manager, lock_file = found
    if locked and lock_file is None:
        raise UsageError(
            f"{manager} has no lock file; run 'envxx sync' before --locked"
        )
    env = project.project_env(root, manifest, versions)
    args, plan_env = _node_command(
        root,
        manager,
        lock_file=lock_file,
        offline=offline,
        locked=locked,
        env=env,
    )
    return PackagePlan("node", manager, lock_file, [args], plan_env, f"node {manager}")


def _go_plan(
    root: Path,
    manifest: project.Manifest,
    versions: dict[str, str],
    *,
    offline: bool,
    locked: bool,
) -> PackagePlan | None:
    if not (root / "go.mod").is_file():
        return None
    if not _go_has_requirements(root):
        return None
    if locked and not (root / "go.sum").is_file():
        raise UsageError("go.sum is missing; run 'envxx sync' before --locked")
    env = project.project_env(root, manifest, versions)
    env["GOTOOLCHAIN"] = "local"
    if offline:
        env["GOPROXY"] = "off"
    go = _which("go", env)
    if not go:
        raise UsageError("go is not in the project's Go installation")
    return PackagePlan(
        "go",
        "go",
        root / "go.sum",
        [[go, "mod", "download"], [go, "mod", "verify"]],
        env,
        "go modules",
    )


def _rust_plan(
    root: Path,
    manifest: project.Manifest,
    versions: dict[str, str],
    *,
    offline: bool,
    locked: bool,
) -> PackagePlan | None:
    if not (root / "Cargo.toml").is_file():
        return None
    if not _rust_has_dependencies(root):
        return None
    if locked and not (root / "Cargo.lock").is_file():
        raise UsageError("Cargo.lock is missing; run 'envxx sync' before --locked")
    env = project.project_env(root, manifest, versions)
    cargo = _which("cargo", env)
    if not cargo:
        raise UsageError("cargo is not in the project's Rust installation")
    args = [cargo, "fetch"]
    if locked:
        args.append("--locked")
    if offline:
        args.append("--offline")
    return PackagePlan("rust", "cargo", root / "Cargo.lock", [args], env, "cargo fetch")


def _jdk_plan(
    root: Path,
    manifest: project.Manifest,
    versions: dict[str, str],
    *,
    offline: bool,
    locked: bool,
) -> PackagePlan | None:
    found = _jdk_lock(root, manifest.config.get("jdk", {}))
    if found is None:
        return None
    manager, lock_file = found
    env = project.project_env(root, manifest, versions)
    if manager == "maven":
        names = ("mvnw.cmd", "mvnw", "mvn.cmd", "mvn")
        args_tail = ["-q", "-DskipTests"]
        if offline:
            args_tail.append("-o")
        args_tail.append("dependency:go-offline")
    else:
        names = ("gradlew.bat", "gradlew", "gradle.bat", "gradle")
        args_tail = ["--quiet", "dependencies"]
        if offline:
            args_tail.append("--offline")
    executable = next((root / name for name in names if (root / name).is_file()), None)
    if executable is None:
        for name in names:
            found = _which(name, env)
            if found:
                executable = Path(found)
                break
    if executable is None:
        raise UsageError(f"{manager} wrapper or executable is not available")
    return PackagePlan(
        "jdk",
        manager,
        lock_file,
        [[str(executable), *args_tail]],
        env,
        f"jdk {manager}",
    )


def _plans(
    root: Path,
    manifest: project.Manifest,
    versions: dict[str, str],
    *,
    offline: bool,
    locked: bool,
) -> list[PackagePlan]:
    builders = (
        _python_plan,
        _node_plan,
        _go_plan,
        _rust_plan,
        _jdk_plan,
    )
    plans: list[PackagePlan] = []
    for builder in builders:
        plan = builder(root, manifest, versions, offline=offline, locked=locked)
        if plan is not None:
            plans.append(plan)
    return plans


# ---------------------------------------------------------------------------
# public entry points
# ---------------------------------------------------------------------------
def sync_packages(
    root: Path,
    manifest: project.Manifest,
    versions: dict[str, str],
    *,
    locked: bool = False,
    offline: bool = False,
) -> dict[str, dict[str, str]]:
    """Run each native manager and return the lock references to record."""
    before = project.load_packages(root) if locked else {}
    if locked:
        check_locks(root, manifest, before)
    for plan in _plans(root, manifest, versions, offline=offline, locked=locked):
        for command in plan.commands:
            _run(
                _argv(command[0], command[1:]),
                cwd=root,
                env=plan.env,
                label=plan.label,
            )
    # Re-detect after the run: npm install, cargo fetch and go mod download
    # may have just created the lock file that identifies the result.
    recorded: dict[str, dict[str, str]] = {}
    for tool, expected in expected_packages(root, manifest).items():
        name = expected["file"]
        if not name:
            continue
        path = root / name
        if path.is_file():
            recorded[tool] = {
                "manager": str(expected["manager"]),
                "file": name,
                "sha256": _sha256(path),
            }
    if locked:
        for tool, entry in recorded.items():
            old = before.get(tool)
            if old is None or old.get("sha256") != entry["sha256"]:
                raise UsageError(
                    f"{entry['file']} changed during 'sync --locked'; "
                    f"run 'envxx sync' without --locked"
                )
    return recorded


def status(
    root: Path, manifest: project.Manifest, recorded: dict[str, dict[str, str]]
) -> tuple[list[dict[str, str]], bool]:
    rows: list[dict[str, str]] = []
    ok = True
    for tool, expected in expected_packages(root, manifest).items():
        manager = str(expected["manager"])
        name = expected["file"]
        entry = recorded.get(tool)
        if not name:
            state = "no native lock"
        elif not (root / name).is_file():
            state = "missing"
        elif entry is None:
            state = "not synced"
        elif entry.get("manager") != manager or entry.get("file") != name:
            state = "lock changed"
        elif entry.get("sha256") != _sha256(root / name):
            state = "changed"
        else:
            state = "ok"
        if state != "ok":
            ok = False
        rows.append(
            {
                "tool": tool,
                "manager": manager,
                "file": name or "-",
                "state": state,
            }
        )
    return rows, ok
