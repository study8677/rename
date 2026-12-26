"""Keep every adapter, config lookup and namer scratch directory in the fixture."""

import os
import socket

import pytest

from rename import util
from rename.adapters import antigravity, continue_dev


@pytest.fixture
def make_symlink():
    def create(link, target):
        try:
            link.symlink_to(target)
        except OSError as exc:
            if os.name == "nt" and exc.winerror == 1314:
                pytest.skip("Windows symlink privilege unavailable")
            raise

    return create


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    for key in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "CODEX_HOME", "APPDATA",
                "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(util, "_VERBOSE", False)
    monkeypatch.setattr(continue_dev, "_SESSIONS_DIR", home / ".continue/sessions")
    root = home / ".gemini/antigravity"
    monkeypatch.setattr(antigravity, "_NATIVE_DB", root / "conversation_summaries.db")
    monkeypatch.setattr(antigravity, "_COMPANION_PB", root / "agyhub_summaries_proto.pb")
    monkeypatch.setattr(antigravity, "_BRAIN_DIR", root / "brain")

    def offline(*args, **kwargs):
        pytest.fail("unexpected network access")

    monkeypatch.setattr(socket, "create_connection", offline)
    return home
