"""Keep agent tests out of the developer's chat database."""

import pytest

from app.agents.storage import reset_chat_history_store


@pytest.fixture(autouse=True)
def isolated_chat_history(tmp_path, monkeypatch):
    # Use a real file so recreating the orchestrator/store within one test still
    # exercises SQLite recovery. Individual fixtures may override this location.
    monkeypatch.setenv("CHAT_HISTORY_DB_PATH", str(tmp_path / "chat-history.db"))
    reset_chat_history_store()
    try:
        yield
    finally:
        reset_chat_history_store()
