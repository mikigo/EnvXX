from __future__ import annotations

import pytest

from envxx import envvars, http, store


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Every test gets its own ENVXX_HOME."""
    home = tmp_path / "home"
    monkeypatch.setenv(store.HOME_ENV, str(home))
    return home


@pytest.fixture(autouse=True)
def never_touch_the_real_store(tmp_path, request):
    """Catch a test that lost its sandbox.

    ENVXX_HOME is set for every test, so a command must never resolve the
    store to the developer's own ~/.envxx.
    """
    yield
    if request.node.get_closest_marker("real_store"):
        return
    home = store.global_home()
    assert str(home).startswith(str(tmp_path)), (
        f"test resolved the store to {home}, outside its tmp_path"
    )


@pytest.fixture(autouse=True)
def no_network(request, monkeypatch):
    """Fail fast if a test reaches the network without @pytest.mark.network.

    Only the client factory is patched, so tests that install their own
    MockTransport client still work (their patch is applied later).
    """
    if request.node.get_closest_marker("network"):
        return

    def blocked(*args, **kwargs):
        raise AssertionError("network access in a unit test")

    monkeypatch.setattr(http, "client", blocked)


@pytest.fixture(autouse=True)
def no_real_path_writes(tmp_path, monkeypatch):
    """Keep every test away from the developer's real PATH and environment.

    An install now activates the runtime on PATH, and set-env writes a
    startup file; without this a test run would edit the machine it runs on.
    Both platform layers are substituted whatever the host is, because the
    cross-platform plugin flips the platform inside the same session. The
    public functions stay real, so the decisions under test are unchanged.
    """
    saved: dict[str, str | None] = {}

    monkeypatch.setattr(envvars, "_win_read", lambda name, system=False: saved.get(name))
    monkeypatch.setattr(
        envvars,
        "_win_write",
        lambda name, value, system: saved.__setitem__(name, value),
    )
    monkeypatch.setattr(
        envvars, "_win_delete", lambda name, system: saved.pop(name, None) is not None
    )
    monkeypatch.setattr(envvars, "_win_broadcast", lambda: None)

    rc = tmp_path / "shellrc"
    monkeypatch.setattr(envvars, "_shell_rc_files", lambda: [rc])
    monkeypatch.setattr(envvars, "_rc_file_for_write", lambda: rc)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_store: test exercises store discovery outside its own tmp_path",
    )
