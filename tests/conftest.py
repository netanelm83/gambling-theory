from __future__ import annotations

from pathlib import Path

import pytest

from arbscanner.config import load_settings

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"


@pytest.fixture
def repo_settings():
    return load_settings(ROOT / "config.yaml")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Tests never touch the network: any real httpx transport call fails loudly."""
    import httpx

    def boom(self, request):
        raise RuntimeError(f"network access in tests: {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", boom)
