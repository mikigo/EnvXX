from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from envxx import project, store
from envxx.errors import UsageError
from envxx.providers import tool_specs


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.setattr(store.Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv(store.HOME_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    return home


class FakeProvider:
    def __init__(self, spec, cached=(), remote=None):
        self.spec = spec
        self.cached = list(cached)
        self.remote = remote or (self.cached[-1] if self.cached else "9.9.9")

    def resolve(self, query):
        return self.remote

    def default_version(self):
        return self.remote


@pytest.fixture
def runtime_environment(monkeypatch):
    installed: list[tuple[str, str]] = []
    fakes = {
        spec.name: FakeProvider(
            spec,
            cached={
                "python": ["3.11.18"],
                "node": ["22.14.0"],
                "go": ["1.27.4"],
                "jdk": ["21.0.5"],
                "rust": ["1.91.0"],
            }.get(spec.name, ()),
            remote={
                "python": "3.11.20",
                "node": "22.15.0",
                "go": "1.27.5",
                "jdk": "21.0.6",
                "rust": "1.92.0",
            }.get(spec.name, "9.9.9"),
        )
        for spec in tool_specs()
        if spec.kind == "runtime"
    }

    def fake_install(
        provider,
        version,
        *,
        quiet=False,
        scope=None,
        update=False,
        project_root=None,
    ):
        root = project_root or Path.cwd()
        target = project.runtime_root(root) / "runtime" / provider.spec.name / version
        target.mkdir(parents=True, exist_ok=True)
        installed.append((provider.spec.name, version))
        return target

    monkeypatch.setattr(project, "_provider", lambda spec: fakes[spec.name])
    monkeypatch.setattr(
        project.installer, "cached_versions", lambda provider: provider.cached
    )
    monkeypatch.setattr(project.installer, "install", fake_install)
    return SimpleNamespace(fakes=fakes, installed=installed)


def _write(root: Path, runtimes: dict[str, str]) -> None:
    project.write_manifest(root, runtimes, name=root.name)


def test_manifest_and_lock_round_trip(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    project.write_manifest(
        root, {"python": "3.11", "jdk": "21"}, name="demo", env={"FOO": "bar"}
    )
    manifest = project.load_manifest(root)
    assert manifest.name == "demo"
    assert manifest.runtimes == {"python": "3.11", "jdk": "21"}
    assert manifest.env == {"FOO": "bar"}

    lock = {"python": "3.11.18", "jdk": "21.0.5"}
    project.write_lock(root, lock)
    assert project.load_lock(root) == lock
    assert project.lock_is_current(manifest, lock)

    project.write_lock(root, {"python": "3.11.18"})
    assert not project.lock_is_current(manifest, project.load_lock(root))


def test_find_project_walks_up_but_stops_at_a_repository_root(tmp_path):
    outer = tmp_path / "work"
    outer.mkdir()
    (outer / project.MANIFEST_NAME).write_text('[runtime]\npython = "3.11"\n')
    repo = outer / "repo"
    (repo / "src" / "deep").mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / project.MANIFEST_NAME).write_text('[runtime]\npython = "3.12"\n')

    assert project.find_project(repo / "src" / "deep") == repo
    (repo / project.MANIFEST_NAME).unlink()
    assert project.find_project(repo / "src" / "deep") is None


def test_sync_resolves_from_cache_then_installs(tmp_path, runtime_environment):
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, {"python": "3.11", "node": "22"})

    versions = project.sync(root)

    assert versions == {"python": "3.11.18", "node": "22.14.0"}
    assert project.load_lock(root) == versions
    assert runtime_environment.installed == [
        ("node", "22.14.0"),
        ("python", "3.11.18"),
    ]
    rows, ok = project.status(root)
    assert ok
    assert {row["state"] for row in rows} == {"ok"}


def test_sync_records_native_package_locks(tmp_path, runtime_environment, monkeypatch):
    from envxx import deps

    root = tmp_path / "proj"
    root.mkdir()
    _write(root, {"python": "3.11"})
    packages = {
        "python": {"manager": "pip", "file": "requirements.txt", "sha256": "abc"}
    }
    monkeypatch.setattr(
        deps,
        "sync_packages",
        lambda root, manifest, versions, locked=False, offline=False: packages,
    )

    project.sync(root)

    assert project.load_packages(root) == packages


def test_lock_records_existing_native_package_locks(
    tmp_path, runtime_environment, monkeypatch
):
    from envxx import deps

    root = tmp_path / "proj"
    root.mkdir()
    _write(root, {"python": "3.11"})
    packages = {
        "python": {"manager": "pip", "file": "requirements.txt", "sha256": "abc"}
    }
    monkeypatch.setattr(deps, "lock_packages", lambda root, manifest: packages)

    project.lock_project(root)

    assert project.load_packages(root) == packages


def test_lock_records_versions_without_installing(tmp_path, runtime_environment):
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, {"python": "3.11"})

    assert project.lock_project(root) == {"python": "3.11.18"}
    assert project.load_lock(root) == {"python": "3.11.18"}
    assert runtime_environment.installed == []


def test_sync_update_asks_the_catalogue(tmp_path, runtime_environment):
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, {"python": "3.11"})

    assert project.sync(root, update=True) == {"python": "3.11.20"}
    assert project.load_lock(root) == {"python": "3.11.20"}


def test_sync_prefers_a_version_already_in_the_project(tmp_path, runtime_environment):
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, {"python": "3.11"})
    installed = project.runtime_root(root) / "runtime" / "python" / "3.11.20"
    installed.mkdir(parents=True)

    assert project.sync(root) == {"python": "3.11.20"}
    assert runtime_environment.installed == []


def test_sync_locked_fails_on_a_stale_lock(tmp_path, runtime_environment):
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, {"python": "3.12"})
    project.write_lock(root, {"python": "3.11.18"})

    with pytest.raises(UsageError, match="out of date"):
        project.sync(root, locked=True)
    assert runtime_environment.installed == []


def test_sync_locked_installs_the_locked_version(tmp_path, runtime_environment):
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, {"python": "3.11"})
    project.write_lock(root, {"python": "3.11.18"})

    assert project.sync(root, locked=True) == {"python": "3.11.18"}
    assert runtime_environment.installed == [("python", "3.11.18")]


def test_sync_offline_rejects_a_version_without_a_cached_archive(
    tmp_path, runtime_environment
):
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, {"python": "3.12"})

    with pytest.raises(UsageError, match="offline"):
        project.sync(root, offline=True)


def test_status_reports_a_missing_runtime(tmp_path, runtime_environment):
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, {"python": "3.11"})
    project.write_lock(root, {"python": "3.11.18"})

    rows, ok = project.status(root)
    assert not ok
    assert rows[0]["state"] == "not installed"


def test_status_reports_no_lock(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, {"python": "3.11"})

    rows, ok = project.status(root)
    assert not ok
    assert rows[0]["state"] == "no lock"


def test_exec_puts_the_project_runtime_first(
    tmp_path, monkeypatch, runtime_environment
):
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, {"python": "3.11"})
    project.write_lock(root, {"python": "3.11.18"})
    python_bin = (
        project.runtime_root(root) / "runtime" / "python" / "3.11.18" / "Scripts"
    )
    python_bin.mkdir(parents=True)

    seen: dict[str, object] = {}

    def fake_run(argv, env=None, **kwargs):
        seen["argv"] = argv
        seen["env"] = env
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(
        project.shutil, "which", lambda name, path=None: str(python_bin / "python.exe")
    )
    monkeypatch.setattr(project.subprocess, "run", fake_run)

    assert project.run_in_project(root, ["python", "-V"]) == 0
    assert seen["argv"][0] == str(python_bin / "python.exe")
    assert str(python_bin) in str(seen["env"]["PATH"]).split(os.pathsep)


def test_project_env_adds_manifest_variables(tmp_path, runtime_environment):
    root = tmp_path / "proj"
    root.mkdir()
    project.write_manifest(root, {"python": "3.11"}, env={"APP_ENV": "test"})
    manifest = project.load_manifest(root)

    env = project.project_env(root, manifest, {"python": "3.11.18"})
    assert env["APP_ENV"] == "test"


def test_import_detects_the_usual_version_files(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".python-version").write_text("3.11.9\n", encoding="utf-8")
    (root / ".nvmrc").write_text("v22.14.0\n", encoding="utf-8")
    (root / "go.mod").write_text(
        "module example.com/app\n\ngo 1.27.4\n\ntoolchain go1.27.4\n",
        encoding="utf-8",
    )
    (root / "rust-toolchain.toml").write_text(
        '[toolchain]\nchannel = "1.91.0"\n', encoding="utf-8"
    )
    (root / ".java-version").write_text("21.0.5\n", encoding="utf-8")

    detected = project.detect_manifest(root)
    assert detected == {
        "python": "3.11.9",
        "node": "22.14.0",
        "go": "1.27.4",
        "rust": "1.91.0",
        "jdk": "21.0.5",
    }

    project.import_manifest(root)
    assert project.load_manifest(root).runtimes == detected


def test_import_uses_tool_versions_as_a_fallback(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".tool-versions").write_text(
        "python 3.10.22\nnodejs 20.19.0\njava 21.0.5\n", encoding="utf-8"
    )

    assert project.detect_manifest(root) == {
        "python": "3.10.22",
        "node": "20.19.0",
        "jdk": "21.0.5",
    }


def test_import_maps_rust_stable_to_latest(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "rust-toolchain.toml").write_text(
        '[toolchain]\nchannel = "stable"\n', encoding="utf-8"
    )

    assert project.detect_manifest(root) == {"rust": "latest"}


def test_import_refuses_to_overwrite_without_force(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    _write(root, {"python": "3.11"})
    (root / ".nvmrc").write_text("22.14.0\n", encoding="utf-8")

    with pytest.raises(UsageError, match="already exists"):
        project.import_manifest(root)
