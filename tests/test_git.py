"""Git for Windows: installers whose version includes the repackaging number."""
from __future__ import annotations

import pytest

from envxx.errors import NetworkError, UnsupportedPlatform
from envxx.platforms import Platform
from envxx.providers.git_provider import GitProvider
from envxx.versions import best_match, version_key


def _tag(name: str) -> dict:
    return {"name": name}


# The catalogue comes from the tags endpoint now, so release candidates are
# filtered by the tag pattern and the arm64 floor does the per-arch work.
_GIT_TAGS = [
    _tag("v2.56.1.windows.1"),
    _tag("v2.56.0.windows.4"),
    _tag("v2.56.0.windows.1"),
    _tag("v2.55.0.windows.2"),
    _tag("v2.57.0-rc0.windows.1"),
    _tag("v2.46.0.windows.1"),
    _tag("not-a-version"),
]


def _git(plat, monkeypatch, tags=None):
    payload = _GIT_TAGS if tags is None else tags
    monkeypatch.setattr(
        "envxx.http.get_json",
        lambda url, *a, **k: payload if "page=1" in url else [],
    )
    return GitProvider(plat)


@pytest.fixture
def win():
    return Platform("windows", "x64")


# -- version numbering -------------------------------------------------------
def test_the_repackaging_number_is_part_of_the_version():
    # four repackagings of one upstream version must not compare equal
    assert version_key("2.56.0.windows.4") > version_key("2.56.0.windows.1")
    assert version_key("2.56.1.windows.1") > version_key("2.56.0.windows.4")


def test_the_repackaging_suffix_does_not_disturb_other_versions():
    # ordinary dotted versions keep their plain keys
    assert version_key("3.11.9") == (3, 11, 9)
    assert version_key("1.25.3131.0") == (1, 25, 3131, 0)


def test_a_query_matches_every_repackaging_of_that_version():
    candidates = ["2.56.1.windows.1", "2.56.0.windows.4", "2.56.0.windows.1"]
    assert best_match(candidates, "2.56.0") == "2.56.0.windows.4"
    assert best_match(candidates, "2.56") == "2.56.1.windows.1"


# -- asset naming ------------------------------------------------------------
def test_the_first_repackaging_ships_the_bare_version():
    # v2.56.0.windows.1 -> Git-2.56.0-64-bit.exe
    provider = GitProvider(Platform("windows", "x64"))
    assert provider._asset_name("2.56.0.windows.1") == "Git-2.56.0-64-bit.exe"


def test_later_repackagings_fold_their_number_in():
    provider = GitProvider(Platform("windows", "x64"))
    assert provider._asset_name("2.56.0.windows.4") == "Git-2.56.0.4-64-bit.exe"


def test_arm64_uses_its_own_installer():
    provider = GitProvider(Platform("windows", "arm64"))
    assert provider._asset_name("2.56.1.windows.1") == "Git-2.56.1-arm64.exe"


# -- catalogue ---------------------------------------------------------------
def test_git_lists_every_repackaging(win, monkeypatch):
    versions = [i.version for i in _git(win, monkeypatch).search()]
    assert versions == [
        "2.56.1.windows.1",
        "2.56.0.windows.4",
        "2.56.0.windows.1",
        "2.55.0.windows.2",
        "2.46.0.windows.1",
    ]


def test_git_hides_release_candidates(win, monkeypatch):
    assert "2.57.0-rc0.windows.1" not in [
        i.version for i in _git(win, monkeypatch).search()
    ]


def test_git_display_collapses_repackagings(win, monkeypatch):
    shown = [i.version for i in _git(win, monkeypatch).display_versions()]
    # one row per upstream version, newest first
    assert shown == ["2.56.1.windows.1", "2.56.0.windows.4", "2.55.0.windows.2", "2.46.0.windows.1"]


def test_git_hides_versions_older_than_the_first_arm64_build(monkeypatch):
    # 2.46.0 has an x64 installer but predates arm64, and the tags endpoint
    # cannot tell, so the floor keeps it off an arm64 machine
    arm = _git(Platform("windows", "arm64"), monkeypatch)
    assert "2.46.0.windows.1" not in [i.version for i in arm.search()]
    assert "2.56.1.windows.1" in [i.version for i in arm.search()]

    # x64 machines keep the whole history
    x64 = _git(Platform("windows", "x64"), monkeypatch)
    assert "2.46.0.windows.1" in [i.version for i in x64.search()]


def test_git_plan_points_at_the_installer(win, monkeypatch):
    plan = _git(win, monkeypatch).plan("2.56.0.windows.4")
    assert plan.asset.filename == "Git-2.56.0.4-64-bit.exe"
    assert plan.asset.url.endswith("/v2.56.0.windows.4/Git-2.56.0.4-64-bit.exe")
    assert plan.asset.format == "exe"
    # an installer is downloaded and handed to the user, never unpacked
    assert plan.download_only is True


def test_git_tells_the_mirror_the_release_name(win, monkeypatch):
    # the mirror indexes the release by its display name, not by the tag
    plan = _git(win, monkeypatch).plan("2.56.1.windows.1")
    assert plan.asset.mirror_ref == "Git for Windows v2.56.1.windows.1"


def test_git_is_an_installer():
    from envxx.providers.git_provider import GIT_SPEC

    assert GIT_SPEC.installer is True
    assert GIT_SPEC.entrypoints == ()


def test_git_refuses_non_windows():
    with pytest.raises(UnsupportedPlatform):
        GitProvider(Platform("linux", "x64"))


def test_git_tags_payload_is_used_not_releases(tmp_path, monkeypatch):
    seen: list[str] = []

    def get_json(url, *a, **k):
        seen.append(url)
        return _GIT_TAGS if "page=1" in url else []

    monkeypatch.setattr("envxx.http.get_json", get_json)
    GitProvider(Platform("windows", "x64")).search()
    assert all("/tags" in url for url in seen)
    assert all("/releases?" not in url for url in seen)


@pytest.mark.parametrize("plat", ["linux", "macos"])
def test_git_is_windows_only(plat, monkeypatch):
    with pytest.raises(UnsupportedPlatform):
        _git(Platform(plat, "x64"), monkeypatch)


def test_git_reports_when_nothing_matches(win, monkeypatch):
    with pytest.raises(NetworkError):
        _git(win, monkeypatch, tags=[]).search()


def test_git_is_registered():
    from envxx.providers import provider_for, tool_specs

    names = [spec.name for spec in tool_specs()]
    assert "git" in names
    assert isinstance(provider_for("git", Platform("windows", "x64")), GitProvider)
