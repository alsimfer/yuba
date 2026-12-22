"""Keep tests away from the user's real `~/.cache/yuba`."""

from __future__ import annotations

from pathlib import Path

import pytest

from yuba import remote


@pytest.fixture(autouse=True)
def _private_cache(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache = tmp_path_factory.mktemp("yuba-cache")
    monkeypatch.setenv("YUBA_CACHE_DIR", str(cache))
    monkeypatch.delenv("CI", raising=False)  # CI=true turns the recent list off
    monkeypatch.setattr(remote, "CACHE_DIR", cache)
    return cache
