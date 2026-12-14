from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from envxx import store
from envxx.errors import LockTimeout
from envxx.store import install_lock


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    return tmp_path / "home"


def test_installed_versions_ignores_hidden():
    store.ensure_dirs()
    store.version_dir("python", "3.11.9", kind="runtime").mkdir(parents=True)
    (store.tool_dir("python", kind="runtime") / ".tmp-deadbeef").mkdir()

    assert store.installed_versions("python", kind="runtime") == ["3.11.9"]


def test_remove_version():
    store.ensure_dirs()
    store.version_dir("node", "22.14.0", kind="runtime").mkdir(parents=True)
    store.remove_version("node", "22.14.0", kind="runtime")
    assert not store.version_dir("node", "22.14.0", kind="runtime").exists()
    assert store.installed_versions("node", kind="runtime") == []


def test_install_lock_is_exclusive():
    store.ensure_dirs()
    with install_lock("node", "22.14.0", timeout=0.3, poll=0.05):
        with pytest.raises(LockTimeout):
            with install_lock("node", "22.14.0", timeout=0.1, poll=0.02):
                pass
    # released afterwards
    with install_lock("node", "22.14.0", timeout=1.0):
        pass


def test_install_lock_reclaims_dead_owner():
    store.ensure_dirs()
    lock_path = store.locks_dir() / "node-22.14.0.lock"
    lock_path.write_text("999999999", encoding="utf-8")  # no such process

    with install_lock("node", "22.14.0", timeout=1.0, poll=0.02):
        assert lock_path.is_file()
    assert not lock_path.exists()


def test_install_lock_reclaims_ancient_lock():
    store.ensure_dirs()
    lock_path = store.locks_dir() / "node-22.14.0.lock"
    lock_path.write_text("", encoding="utf-8")
    old = time.time() - 7 * 60 * 60
    os.utime(lock_path, (old, old))

    with install_lock("node", "22.14.0", timeout=1.0, poll=0.02):
        pass


def test_home_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "custom"))
    assert store.global_home() == tmp_path / "custom"


def test_display_path_names_the_store(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setenv(store.HOME_ENV, str(home))
    assert store.display_path(home / "runtime" / "uv") == (
        str(home / "runtime" / "uv")
    )


def test_display_path_uses_a_tilde_without_an_override(monkeypatch, tmp_path):
    monkeypatch.delenv(store.HOME_ENV, raising=False)
    monkeypatch.setattr(store.Path, "home", classmethod(lambda cls: tmp_path / "user"))
    home = tmp_path / "user" / ".envxx"
    assert store.display_path(home / "runtime" / "uv") == "~/.envxx/runtime/uv"


# -- kind routing ------------------------------------------------------------
def test_runtimes_and_apps_live_in_separate_directories(tmp_path, monkeypatch):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))

    runtime = store.version_dir("python", "3.12.16", kind="runtime")
    app = store.version_dir("claude", "2.1.328", kind="app")

    assert runtime.parent.parent.name == "runtime"
    assert app.parent.parent.name == "app"


def test_downloads_are_machine_wide(tmp_path, monkeypatch):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    store.ensure_dirs()
    assert store.downloads_dir() == tmp_path / "home" / "downloads"
    assert store.cache_dir() == tmp_path / "home" / "cache"
    assert store.locks_dir() == tmp_path / "home" / ".locks"


def test_assets_are_hidden_from_version_listings(monkeypatch, tmp_path):
    monkeypatch.setenv(store.HOME_ENV, str(tmp_path / "home"))
    assets = store.assets_dir("dufs")
    assets.mkdir(parents=True)
    store.version_dir("dufs", "0.47.0").mkdir(parents=True)
    assert store.installed_versions("dufs") == ["0.47.0"]


# -- migrating layout 1 ------------------------------------------------------
def _layout1_store(tmp_path, tools: list[str]) -> Path:
    store_dir = tmp_path / ".envxx"
    (store_dir / "tools").mkdir(parents=True)
    for tool in tools:
        (store_dir / "tools" / tool / "1.0").mkdir(parents=True)
    return store_dir


def test_migration_moves_runtimes_and_apps_apart(tmp_path):
    store_dir = _layout1_store(tmp_path, ["python", "claude"])

    assert store.store_needs_migration(store_dir)
    moved = store.migrate_layout(store_dir, {"python"})

    assert sorted(moved) == [("claude", "app"), ("python", "runtime")]
    assert (store_dir / "runtime" / "python" / "1.0").is_dir()
    assert (store_dir / "app" / "claude" / "1.0").is_dir()
    assert not (store_dir / "tools").exists()


def test_migration_runs_only_once(tmp_path):
    store_dir = _layout1_store(tmp_path, ["python"])

    store.migrate_layout(store_dir, {"python"})

    assert not store.store_needs_migration(store_dir)
    assert store.migrate_layout(store_dir, {"python"}) == []


def test_migration_does_not_need_a_marker_file(tmp_path):
    """A store made before 2.3 never wrote one; it must still be migrated."""
    store_dir = _layout1_store(tmp_path, ["python"])
    assert not (store_dir / ".project").exists()

    store.migrate_layout(store_dir, {"python"})

    assert (store_dir / "runtime" / "python" / "1.0").is_dir()


def test_migration_keeps_a_newer_copy(tmp_path):
    store_dir = _layout1_store(tmp_path, ["python"])
    (store_dir / "runtime" / "python" / "1.0").mkdir(parents=True)

    assert store.migrate_layout(store_dir, {"python"}) == []
    assert (store_dir / "runtime" / "python" / "1.0").is_dir()
