"""Manual refresh endpoints serialize non-finite values as JSON null."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.routes import future_mode, phase5


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(phase5.router)
    app.include_router(future_mode.router)
    return TestClient(app)


def test_stock_refresh_replaces_nan_with_null(monkeypatch):
    payload = {'symbol': 'ABC', 'factor_breakdown': {'bad_metric': float('nan')}}
    monkeypatch.setattr(phase5, 'invalidate_daily_history', lambda symbol: None)
    monkeypatch.setattr(phase5, 'get_symbol_detail', lambda *args, **kwargs: dict(payload))
    monkeypatch.setattr('app.services.market_activity_service.stamp_active', lambda market: None)
    monkeypatch.setattr('app.services.snapshot_store.upsert_rows', lambda *args, **kwargs: None)

    response = phase5.refresh_stock('ABC', market='stocks')

    assert response['factor_breakdown']['bad_metric'] is None


def test_future_mode_refresh_replaces_nan_with_null(client, monkeypatch):
    payload = {'symbol': 'ABC', 'factor_breakdown': {'bad_metric': float('nan')}}
    monkeypatch.setattr('app.services.market_activity_service.stamp_active', lambda market: None)
    monkeypatch.setattr('app.services.daily_history_service.invalidate', lambda symbol: None)
    monkeypatch.setattr('app.services.daily_history_service.get_daily_history', lambda *a, **k: None)
    monkeypatch.setattr('app.services.quote_cache.invalidate_quote', lambda *a, **k: None)
    monkeypatch.setattr('app.services.detail_service.get_symbol_detail', lambda *a, **k: dict(payload))
    monkeypatch.setattr('app.services.scoring_service.score_symbol_rows', lambda *a, **k: [])
    monkeypatch.setattr('app.services.future_mode_service.attach_forward_metrics_garch', lambda *a, **k: None)
    monkeypatch.setattr('app.services.snapshot_store.upsert_rows', lambda *args, **kwargs: None)

    response = client.post('/api/future_mode/refresh/ABC')

    assert response.status_code == 200
    assert response.json()['factor_breakdown']['bad_metric'] is None
