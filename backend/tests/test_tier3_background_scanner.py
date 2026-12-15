import threading

from app.services import tier_3_background_scanner as scanner


def test_full_pass_checks_usability_with_the_cached_quote(monkeypatch):
    quote = {
        'final_score': 73.0,
        'last_price': 101.5,
        'previous_close': 100.0,
        'averageVolume': 1200.0,
    }
    checked_quotes = []
    saved_summaries = []
    monkeypatch.setattr(scanner, '_stop_event', threading.Event())
    monkeypatch.setattr(scanner, '_total_rescored', 0)
    monkeypatch.setattr(scanner.tier_manager, 'get_tier_symbols', lambda tier: ['AAPL'])
    monkeypatch.setattr(scanner.tier_manager, 'update_composite_score', lambda *args: None)
    monkeypatch.setattr(scanner.tier_manager, 'check_volume_spike', lambda *args: None)
    monkeypatch.setattr(scanner.tier_manager, 'check_price_gap', lambda *args: None)
    monkeypatch.setattr(scanner.tier_manager, 'rebalance', lambda market: {})
    monkeypatch.setattr(scanner.time, 'sleep', lambda seconds: None)

    def cached_quote_is_usable(cached):
        checked_quotes.append(cached)
        return True

    def batch_compute_scores(rows):
        assert rows[0]['last_price'] == 101.5
        return [73.0]

    scanner._run_full_pass(
        load_universe=lambda: [],
        get_cached_quote=lambda symbol: quote,
        cached_quote_is_usable=cached_quote_is_usable,
        quote_age_seconds=lambda cached: 1,
        batch_compute_scores=batch_compute_scores,
        save_tier3_summary=lambda symbol, summary: saved_summaries.append((symbol, summary)),
        get_tier3_summary=lambda symbol: None,
    )

    assert checked_quotes == [quote]
    assert saved_summaries[0][1]['final_score'] == 73.0
