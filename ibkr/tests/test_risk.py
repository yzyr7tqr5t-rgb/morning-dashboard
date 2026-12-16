import pytest

from ibkr.risk import AtrTrailingStop, Bar, atr, atr_series, size_position, true_ranges


def bar(h, l, c, o=None, d="2026-01-01"):
    return Bar(d, o if o is not None else c, h, l, c)


def test_true_range_uses_previous_close_gap():
    bars = [bar(10, 9, 9.5), bar(12, 11, 11.5)]  # gap omhoog
    assert true_ranges(bars) == [1, 2.5]


def test_atr_wilder_smoothing():
    bars = [bar(11, 10, 10.5)] * 3 + [bar(13, 10, 12)]
    s = atr_series(bars, period=3)
    assert s[:2] == [None, None]
    assert s[2] == pytest.approx(1.0)
    # TR laatste = max(3, |13-10.5|, |10-10.5|) = 3 -> (1*2 + 3)/3
    assert s[3] == pytest.approx(5 / 3)
    assert atr(bars, 3) == pytest.approx(5 / 3)


def test_atr_needs_enough_bars():
    with pytest.raises(ValueError):
        atr([bar(1, 0.5, 0.8)], 14)


def test_size_limited_by_risk():
    # 100k vermogen, 1% = 1000 risico; stop 2 x 4 = 8 -> 125 aandelen
    s = size_position(100_000, 100, 4, risk_pct=0.01, atr_multiplier=2, max_position_pct=0.5)
    assert s.shares == 125
    assert s.stop_price == 92
    assert s.risk_at_stop == pytest.approx(1000)
    assert s.limited_by == "risk"


def test_size_limited_by_max_position():
    # lage ATR -> veel aandelen volgens risico, maar max 20% = 20k / 100 = 200
    s = size_position(100_000, 100, 0.5, risk_pct=0.01, atr_multiplier=2, max_position_pct=0.2)
    assert s.shares == 200
    assert s.limited_by == "max_position"
    assert s.risk_at_stop < s.risk_budget


def test_size_limited_by_cash_and_lot():
    s = size_position(100_000, 100, 4, risk_pct=0.01, atr_multiplier=2,
                      available_cash=5_050, lot_size=10)
    assert s.shares == 50
    assert s.limited_by == "cash"


def test_size_zero_when_atr_too_large():
    s = size_position(1_000, 100, 40, risk_pct=0.01, atr_multiplier=1)
    assert s.shares == 0


def test_trailing_stop_only_moves_up():
    t = AtrTrailingStop(entry_price=100, initial_stop=90, multiplier=2, breakeven_after_r=None)
    assert t.update(bar(105, 101, 104), atr_value=2) == 101   # 105 - 4
    assert t.update(bar(104, 102, 103), atr_value=3) == 101   # 105 - 6 = 99 < 101: blijft
    assert t.update(bar(110, 104, 109), atr_value=2) == 106
    assert not t.stopped_out


def test_trailing_stop_hit_and_gap():
    t = AtrTrailingStop(entry_price=100, initial_stop=95, multiplier=2, breakeven_after_r=None)
    t.update(bar(104, 100, 103), 1)                # stop -> 102
    t.update(bar(101, 97, 98, o=99), 1)            # opent onder 102 -> gap
    assert t.stopped_out
    assert t.exit_price == 99


def test_breakeven_rule():
    # risico 10; na +15 (1,5R) minstens naar instap, ook al zegt ATR iets lagers
    t = AtrTrailingStop(entry_price=100, initial_stop=90, multiplier=5, breakeven_after_r=1.5)
    assert t.update(bar(115, 108, 114), atr_value=4) == 100    # 115 - 20 = 95 -> 100


def test_short_side():
    t = AtrTrailingStop(entry_price=100, initial_stop=110, multiplier=2, side="short",
                        breakeven_after_r=None)
    assert t.update(bar(99, 94, 95), 2) == 98
    assert t.update(bar(97, 95, 96), 3) == 98
    t.update(bar(99, 96, 98.5), 2)
    assert t.stopped_out


def test_replay_skips_bars_without_atr():
    t = AtrTrailingStop(entry_price=100, initial_stop=90, multiplier=2, breakeven_after_r=None)
    stop = t.replay([bar(120, 101, 119), bar(108, 102, 107)], [None, 2])
    assert stop == 104  # alleen tweede balk telt: extreme 108 - 4
