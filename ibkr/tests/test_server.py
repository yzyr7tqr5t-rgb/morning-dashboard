"""Test van de lokale server met een nagebootste IBKR-verbinding."""

import datetime as dt
import json
import math
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("ib_async")
from fastapi.testclient import TestClient  # noqa: E402

from ibkr.server import Feed, create_app  # noqa: E402
from ibkr.wdc_trader import ORDER_REF_STOP, Config  # noqa: E402


def make_bars(n=250, start=80.0):
    bars, p, d = [], start, dt.date(2026, 1, 2)
    for i in range(n):
        while d.weekday() >= 5:
            d += dt.timedelta(days=1)
        o = p
        p = p * (1.004 if i > n - 40 else 1.0005) + math.sin(i / 3) * 0.6
        bars.append(NS(date=d, open=o, high=max(o, p) + 0.9, low=min(o, p) - 0.9, close=p))
        d += dt.timedelta(days=1)
    return bars


class FakeIB:
    def __init__(self, with_trade=True, entry_date=None):
        self.bars = make_bars()
        self._connected = False
        self.with_trade = with_trade
        self.calls = 0

    def isConnected(self):
        return self._connected

    async def connectAsync(self, host, port, clientId, readonly, timeout):
        assert readonly is True  # de server mag nooit orders kunnen plaatsen
        self._connected = True

    def disconnect(self):
        self._connected = False

    def reqMarketDataType(self, t):
        pass

    async def qualifyContractsAsync(self, *c):
        return list(c)

    async def reqTickersAsync(self, c):
        px = 1.0825 if c.secType == "CASH" else self.bars[-1].close + 0.3
        return [NS(marketPrice=lambda: px, last=px, close=px)]

    async def reqHistoricalDataAsync(self, *a, **k):
        self.calls += 1
        return self.bars

    async def accountSummaryAsync(self):
        return [NS(tag="NetLiquidation", value="80000", currency="EUR"),
                NS(tag="AvailableFunds", value="50000", currency="EUR"),
                NS(tag="NetLiquidation", value="80000", currency="BASE"),
                NS(tag="BuyingPower", value="abc", currency="EUR")]

    def positions(self):
        if not self.with_trade:
            return []
        return [NS(contract=NS(symbol="WDC", secType="STK"), position=150.0, avgCost=self.entry_price)]

    @property
    def entry_price(self):
        return self.bars[-41].close

    async def reqAllOpenOrdersAsync(self):
        if not self.with_trade:
            return []
        order = NS(orderRef=ORDER_REF_STOP, orderType="STP", auxPrice=self.entry_price - 6,
                   trailStopPrice=None, totalQuantity=150)
        return [NS(order=order, orderStatus=NS(status="PreSubmitted"))]


def write_state(path, ib):
    entry_bar = ib.bars[-41]
    path.write_text(json.dumps({
        "entry_date": entry_bar.date.isoformat(), "entry_price": ib.entry_price, "shares": 150,
        "initial_stop": round(ib.entry_price - 6, 2), "current_stop": round(ib.entry_price - 6, 2),
        "stop_mode": "managed"}))


def test_snapshot_with_open_trade(tmp_path):
    ib = FakeIB()
    state = tmp_path / "state.json"
    write_state(state, ib)
    client = TestClient(create_app(Feed(Config(state_file=str(state)), ib=ib)))

    r = client.get("/api/snapshot")
    assert r.status_code == 200
    j = r.json()
    assert j["source"] == "ibkr" and j["paper"] is True
    assert len(j["bars"]) == 250 and j["bars"][0]["d"] == "2026-01-02"
    assert j["account"] == {"base": "EUR", "net_liquidation": 80000.0, "available": 50000.0,
                            "fx": 1.0825, "fx_source": "IBKR EUR.USD"}
    assert j["position"]["shares"] == 150
    assert j["stop_order"]["type"] == "STP" and j["stop_order"]["status"] == "PreSubmitted"
    assert j["trade"]["shares"] == 150
    assert j["config"]["risk"] == 1.0

    client.get("/api/snapshot")
    assert ib.calls == 1  # historische data wordt gecachet


def test_snapshot_without_trade_and_ui(tmp_path):
    ib = FakeIB(with_trade=False)
    client = TestClient(create_app(Feed(Config(state_file=str(tmp_path / "none.json")), ib=ib)))
    j = client.get("/api/snapshot").json()
    assert j["position"] is None and j["stop_order"] is None and j["trade"] is None
    r = client.get("/")
    assert r.status_code == 200 and "api/snapshot" in r.text


def test_error_is_reported(tmp_path):
    ib = FakeIB()

    async def boom(*a, **k):
        raise ConnectionRefusedError("TWS draait niet")

    ib.connectAsync = boom
    client = TestClient(create_app(Feed(Config(state_file=str(tmp_path / "s.json")), ib=ib)))
    r = client.get("/api/snapshot")
    assert r.status_code == 503
    assert "TWS draait niet" in r.json()["error"]
