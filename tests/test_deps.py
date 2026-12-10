from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from envxx import deps, project, store
from envxx.errors import UsageError


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.setattr(store.Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv(store.HOME_ENV, raising=False)
    monkeypatch.chdir(tmp_path)


def _manifest(
    root: Path,
    runtimes: dict[str, str],
    config: dict[str, dict[str, Any]] | None = None,
) -> project.Manifest:
    return project.Manifest(
        root=root,
        name="proj",
        runtimes=runtimes,
        env={},
        config=config or {},
        tasks={},
    )


def _capture(monkeypatch):
    calls: list[tuple[list[str], dict[str, str], str]] = []

    def fake_run(argv, *, cwd, env, label):
        calls.append((list(argv), dict(env), label))

    monkeypatch.setattr(deps, "_run", fake_run)
    return calls


def _tools(monkeypatch, root: Path, *names: str):
    def fake_which(name, env):
        return str(root / "fake" / name) if name in names else None

    monkeypatch.setattr(deps, "_which", fake_which)
    monkeypatch.setattr(
        deps,
        "_runtime_executable",
        lambda root_, tool, version, name: root_ / "fake" / name,
    )


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# -- python ------------------------------------------------------------------
def test_python_pip_sync_installs_requirements_into_the_project(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    requirements = root / "requirements.txt"
    requirements.write_text("requests==2.32.0\n", encoding="utf-8")
    manifest = _manifest(root, {"python": "3.11"}, {"python": {"manager": "pip"}})
    _tools(monkeypatch, root)
    calls = _capture(monkeypatch)

    recorded = deps.sync_packages(root, manifest, {"python": "3.11.18"})

    assert calls[0][0] == [
        str(root / "fake" / "python"),
        "-m",
        "pip",
        "install",
        "-r",
        str(requirements),
    ]
    assert recorded["python"] == {
        "manager": "pip",
        "file": "requirements.txt",
        "sha256": _sha(requirements),
    }


def test_python_offline_and_hashes_are_forwarded(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    requirements = root / "requirements.txt"
    requirements.write_text("requests==2.32.0\n", encoding="utf-8")
    manifest = _manifest(
        root,
        {"python": "3.11"},
        {"python": {"manager": "pip", "hashes": True}},
    )
    _tools(monkeypatch, root)
    calls = _capture(monkeypatch)

    deps.sync_packages(root, manifest, {"python": "3.11.18"}, offline=True)

    command = calls[0][0]
    assert "--require-hashes" in command
    assert "--no-index" in command


def test_python_uv_exports_and_syncs_the_lock(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    uv_lock = root / "uv.lock"
    uv_lock.write_text("version = 1\n", encoding="utf-8")
    manifest = _manifest(root, {"python": "3.11"}, {"python": {"manager": "uv"}})
    _tools(monkeypatch, root)
    calls = _capture(monkeypatch)

    recorded = deps.sync_packages(root, manifest, {"python": "3.11.18"})

    commands = [call[0] for call in calls]
    assert commands[0][:2] == [str(root / "fake" / "uv"), "lock"]
    assert commands[1][:3] == [
        str(root / "fake" / "uv"),
        "export",
        "--frozen",
    ]
    assert commands[2][:4] == [
        str(root / "fake" / "uv"),
        "pip",
        "sync",
        "--python",
    ]
    assert recorded["python"]["file"] == "uv.lock"


def test_python_pyproject_without_a_lock_is_resolved_by_uv(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nname = "app"\ndependencies = ["requests>=2"]\n',
        encoding="utf-8",
    )
    manifest = _manifest(root, {"python": "3.11"})
    _tools(monkeypatch, root)
    calls: list[list[str]] = []

    def fake_run(argv, *, cwd, env, label):
        calls.append(list(argv))
        if len(argv) > 1 and argv[1] == "lock":
            (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    monkeypatch.setattr(deps, "_run", fake_run)

    recorded = deps.sync_packages(root, manifest, {"python": "3.11.18"})

    assert calls[0][:2] == [str(root / "fake" / "uv"), "lock"]
    assert calls[1][:2] == [str(root / "fake" / "uv"), "export"]
    assert recorded["python"]["file"] == "uv.lock"


# -- node --------------------------------------------------------------------
def test_node_npm_install_updates_the_project_lock(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package.json").write_text("{}", encoding="utf-8")
    package_lock = root / "package-lock.json"
    package_lock.write_text("{}", encoding="utf-8")
    manifest = _manifest(root, {"node": "22"}, {"node": {"manager": "npm"}})
    _tools(monkeypatch, root, "npm")
    calls = _capture(monkeypatch)

    recorded = deps.sync_packages(root, manifest, {"node": "22.14.0"})

    assert calls[0][0] == [str(root / "fake" / "npm"), "install"]
    assert recorded["node"] == {
        "manager": "npm",
        "file": "package-lock.json",
        "sha256": _sha(package_lock),
    }


def test_node_npm_locked_uses_npm_ci(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package.json").write_text("{}", encoding="utf-8")
    (root / "package-lock.json").write_text("{}", encoding="utf-8")
    manifest = _manifest(root, {"node": "22"}, {"node": {"manager": "npm"}})
    _tools(monkeypatch, root, "npm")
    calls = _capture(monkeypatch)
    packages = deps.lock_packages(root, manifest)
    project.write_lock(root, {"node": "22.14.0"}, packages=packages)

    deps.sync_packages(root, manifest, {"node": "22.14.0"}, locked=True)

    assert calls[0][0] == [str(root / "fake" / "npm"), "ci"]


def test_node_pnpm_locked_requires_a_lockfile(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package.json").write_text(
        json.dumps({"packageManager": "pnpm@9.0.0"}), encoding="utf-8"
    )
    manifest = _manifest(root, {"node": "22"})
    _tools(monkeypatch, root, "pnpm")
    _capture(monkeypatch)

    with pytest.raises(UsageError, match="lock file"):
        deps.sync_packages(root, manifest, {"node": "22.14.0"}, locked=True)


def test_node_pnpm_frozen_install(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "package.json").write_text(
        json.dumps({"packageManager": "pnpm@9.0.0"}), encoding="utf-8"
    )
    lock = root / "pnpm-lock.yaml"
    lock.write_text("lockfileVersion: '9'\n", encoding="utf-8")
    manifest = _manifest(root, {"node": "22"})
    _tools(monkeypatch, root, "pnpm")
    calls = _capture(monkeypatch)
    packages = deps.lock_packages(root, manifest)
    project.write_lock(root, {"node": "22.14.0"}, packages=packages)

    deps.sync_packages(root, manifest, {"node": "22.14.0"}, locked=True)

    assert calls[0][0] == [
        str(root / "fake" / "pnpm"),
        "install",
        "--frozen-lockfile",
    ]


# -- go / rust / jdk ---------------------------------------------------------
def test_go_download_verify_and_lock(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "go.mod").write_text(
        "module app\n\ngo 1.27.4\n\nrequire example.com/mod v1.0.0\n",
        encoding="utf-8",
    )
    go_sum = root / "go.sum"
    go_sum.write_text("example  h1:abc\n", encoding="utf-8")
    manifest = _manifest(root, {"go": "1.27"})
    _tools(monkeypatch, root, "go")
    calls = _capture(monkeypatch)

    recorded = deps.sync_packages(root, manifest, {"go": "1.27.4"})

    commands = [call[0] for call in calls]
    assert commands == [
        [str(root / "fake" / "go"), "mod", "download"],
        [str(root / "fake" / "go"), "mod", "verify"],
    ]
    assert calls[0][1]["GOTOOLCHAIN"] == "local"
    assert recorded["go"]["file"] == "go.sum"


def test_go_offline_disables_the_proxy(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "go.mod").write_text(
        "module app\n\ngo 1.27.4\n\nrequire example.com/mod v1.0.0\n",
        encoding="utf-8",
    )
    (root / "go.sum").write_text("", encoding="utf-8")
    manifest = _manifest(root, {"go": "1.27"})
    _tools(monkeypatch, root, "go")
    calls = _capture(monkeypatch)

    deps.sync_packages(root, manifest, {"go": "1.27.4"}, offline=True)

    assert calls[0][1]["GOPROXY"] == "off"


def test_rust_fetch_passes_locked_and_records_cargo_lock(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "Cargo.toml").write_text(
        '[package]\nname = "app"\n\n[dependencies]\nserde = "1"\n',
        encoding="utf-8",
    )
    cargo_lock = root / "Cargo.lock"
    cargo_lock.write_text("version = 3\n", encoding="utf-8")
    manifest = _manifest(root, {"rust": "1.91"})
    _tools(monkeypatch, root, "cargo")
    calls = _capture(monkeypatch)
    packages = deps.lock_packages(root, manifest)
    project.write_lock(root, {"rust": "1.91.0"}, packages=packages)

    recorded = deps.sync_packages(
        root, manifest, {"rust": "1.91.0"}, locked=True, offline=True
    )

    assert calls[0][0] == [
        str(root / "fake" / "cargo"),
        "fetch",
        "--locked",
        "--offline",
    ]
    assert recorded["rust"]["file"] == "Cargo.lock"


def test_maven_dependency_resolution_uses_the_wrapper(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    pom = root / "pom.xml"
    pom.write_text("<project/>", encoding="utf-8")
    (root / "mvnw").write_text("#!/bin/sh\n", encoding="utf-8")
    manifest = _manifest(root, {"jdk": "21"})
    _tools(monkeypatch, root)
    calls = _capture(monkeypatch)

    recorded = deps.sync_packages(root, manifest, {"jdk": "21.0.5"})

    assert calls[0][0] == [
        str(root / "mvnw"),
        "-q",
        "-DskipTests",
        "dependency:go-offline",
    ]
    assert recorded["jdk"]["file"] == "pom.xml"


# -- lock checks and status --------------------------------------------------
def test_check_locks_detects_a_changed_native_lock(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    requirements = root / "requirements.txt"
    requirements.write_text("requests==2.32.0\n", encoding="utf-8")
    manifest = _manifest(root, {"python": "3.11"})
    _tools(monkeypatch, root)
    packages = deps.lock_packages(root, manifest)
    project.write_lock(root, {"python": "3.11.18"}, packages=packages)

    requirements.write_text("requests==2.33.0\n", encoding="utf-8")

    with pytest.raises(UsageError, match="changed since"):
        deps.check_locks(root, manifest, project.load_packages(root))


def test_locked_sync_rejects_a_manager_that_changes_the_lock(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    requirements = root / "requirements.txt"
    requirements.write_text("requests==2.32.0\n", encoding="utf-8")
    manifest = _manifest(root, {"python": "3.11"})
    _tools(monkeypatch, root)
    packages = deps.lock_packages(root, manifest)
    project.write_lock(root, {"python": "3.11.18"}, packages=packages)

    def mutating_run(argv, *, cwd, env, label):
        requirements.write_text("requests==2.33.0\n", encoding="utf-8")

    monkeypatch.setattr(deps, "_run", mutating_run)

    with pytest.raises(UsageError, match="changed during"):
        deps.sync_packages(root, manifest, {"python": "3.11.18"}, locked=True)


def test_status_reports_changed_and_ok(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    requirements = root / "requirements.txt"
    requirements.write_text("requests==2.32.0\n", encoding="utf-8")
    manifest = _manifest(root, {"python": "3.11"})
    _tools(monkeypatch, root)
    packages = deps.lock_packages(root, manifest)

    rows, ok = deps.status(root, manifest, packages)
    assert ok
    assert rows[0]["state"] == "ok"

    requirements.write_text("requests==2.33.0\n", encoding="utf-8")
    rows, ok = deps.status(root, manifest, packages)
    assert not ok
    assert rows[0]["state"] == "changed"


def test_no_package_files_means_no_dependency_rows(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    manifest = _manifest(root, {"python": "3.11"})

    assert deps.expected_packages(root, manifest) == {}
    assert deps.status(root, manifest, {}) == ([], True)
