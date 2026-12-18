"""Resetting runtime caches must preserve user prediction history."""
from __future__ import annotations

import sqlite3
import sys

from scripts import reset_caches


def test_confirmed_cache_reset_leaves_predictions_database_in_place(tmp_path, monkeypatch):
    data = tmp_path / 'data'
    data.mkdir()
    predictions = data / 'saved_predictions.db'
    with sqlite3.connect(predictions) as conn:
        conn.execute('CREATE TABLE saved_predictions (symbol TEXT)')
        conn.execute("INSERT INTO saved_predictions VALUES ('AAPL')")
    wal = data / 'saved_predictions.db-wal'
    shm = data / 'saved_predictions.db-shm'
    wal.write_text('wal sentinel')
    shm.write_text('shm sentinel')
    monkeypatch.setattr(
        sys, 'argv', ['reset_caches.py', '--confirm', '--data-dir', str(data)],
    )

    assert reset_caches.main() == 0

    assert predictions.exists()
    assert wal.read_text() == 'wal sentinel'
    assert shm.exists()
    with sqlite3.connect(predictions) as conn:
        assert conn.execute('SELECT symbol FROM saved_predictions').fetchone() == ('AAPL',)
