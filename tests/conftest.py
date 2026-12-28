"""Shared test setup: no test may reach the real Binance API."""

import pytest

import src.layer1_connectivity.binance_rest as binance_rest


@pytest.fixture(autouse=True)
def no_binance_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail fast instead of calling fapi.binance.com; tests patch the fetchers they need."""

    def blocked(path: str, **params: object) -> object:
        raise OSError(f"network disabled in tests: {path}")

    monkeypatch.setattr(binance_rest, "_get", blocked)
