"""Suite-wide isolation.

ADR-044's usage ledger lives next to the user config. Every test gets its own
XDG_CONFIG_HOME (tests that need a specific one still set it themselves, which
wins), so no test can append to the developer's real ledger or read their
real user config. BATONAI_ACTIVE is cleared too: when baton's own tester runs
this suite, the variable would otherwise make the guard tests stand down.
"""

import pytest


@pytest.fixture(autouse=True)
def _isolated_user_dirs(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg-home")))
    monkeypatch.delenv("BATONAI_ACTIVE", raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)  # the guard prefers it over cwd
