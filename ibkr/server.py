"""Lokale webserver die de WDC-UI met echte IBKR-data voedt (alleen lezen).

    python -m ibkr.server                 # TWS paper (7497), UI op http://127.0.0.1:8765
    python -m ibkr.server --ib-port 4002  # IB Gateway paper

De verbinding met IBKR is read-only: via deze server kan geen order vertrekken.
Orders plaatsen en de stop opschuiven blijft het werk van `ibkr.wdc_trader`.
De server luistert alleen op 127.0.0.1, dus niet bereikbaar vanaf andere toestellen.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse

from .wdc_trader import ORDER_REF_STOP, Config, load_state

log = logging.getLogger("wdc_server")
UI_FILE = Path(__file__).parent / "ui" / "index.html"
BAR_CACHE_SECONDS = 300  # IBKR beperkt het aantal historische aanvragen


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f > 0 else None


class Feed:
    """Haalt de gegevens voor de UI op bij TWS / IB Gateway."""

    def __init__(self, cfg: Config, ib=None):
        if ib is None:
            from ib_async import IB
            ib = IB()
        self.cfg, self.ib = cfg, ib
        self.contract = None
        self._bars: tuple[float, list[dict]] = (0.0, [])
        self._lock = asyncio.Lock()

    async def ensure_connected(self) -> None:
        if self.ib.isConnected():
            return
        from ib_async import Stock

        c = self.cfg
        await self.ib.connectAsync(c.host, c.port, clientId=c.client_id, readonly=True, timeout=10)
        self.ib.reqMarketDataType(3)  # vertraagde data als er geen realtime abonnement is
        stock = Stock(c.symbol, c.exchange, c.currency, primaryExchange=c.primary_exchange)
        await self.ib.qualifyContractsAsync(stock)
        self.contract = stock
        log.info("Verbonden met IBKR op %s:%s (read-only)", c.host, c.port)

    async def price(self, contract) -> float | None:
        tickers = await asyncio.wait_for(self.ib.reqTickersAsync(contract), timeout=15)
        if not tickers:
            return None
        t = tickers[0]
        for v in (t.marketPrice(), t.last, t.close):
            if _num(v):
                return float(v)
        return None

    async def bars(self) -> list[dict]:
        ts, cached = self._bars
        if cached and time.time() - ts < BAR_CACHE_SECONDS:
            return cached
        raw = await self.ib.reqHistoricalDataAsync(
            self.contract, endDateTime="", durationStr="1 Y", barSizeSetting="1 day",
            whatToShow="TRADES", useRTH=True, formatDate=1,
        )
        if not raw:
            raise RuntimeError("Geen historische data ontvangen (marktdata-abonnement?)")
        out = [{"d": str(b.date)[:10], "o": b.open, "h": b.high, "l": b.low, "c": b.close} for b in raw]
        self._bars = (time.time(), out)
        return out

    async def account(self) -> dict:
        values = await self.ib.accountSummaryAsync()
        tags = {}
        for v in values:
            if v.tag in ("NetLiquidation", "AvailableFunds") and v.currency not in ("", "BASE"):
                tags[v.tag] = (_num(v.value) or 0.0, v.currency)
        if "NetLiquidation" not in tags:
            raise RuntimeError("Geen NetLiquidation in de accountgegevens")
        net, base = tags["NetLiquidation"]
        avail = tags.get("AvailableFunds", (net, base))[0]

        fx, fx_source = 1.0, "zelfde valuta"
        if base != self.cfg.currency:
            fx, fx_source = self.cfg.fx_override, "vaste koers (--fx)"
            if fx is None:
                from ib_async import Forex

                pair = Forex(f"{base}{self.cfg.currency}")
                await self.ib.qualifyContractsAsync(pair)
                fx, fx_source = await self.price(pair), f"IBKR {base}.{self.cfg.currency}"
        return {"base": base, "net_liquidation": net, "available": avail,
                "fx": fx, "fx_source": fx_source}

    async def position_and_stop(self) -> tuple[dict | None, dict | None]:
        pos = next((p for p in self.ib.positions()
                    if p.contract.symbol == self.cfg.symbol and p.contract.secType == "STK"
                    and float(p.position) != 0), None)
        trades = await asyncio.wait_for(self.ib.reqAllOpenOrdersAsync(), timeout=10)
        stop = next((t for t in trades if t.order.orderRef == ORDER_REF_STOP), None)
        position = {"shares": float(pos.position), "avg_cost": float(pos.avgCost)} if pos else None
        stop_info = None
        if stop:
            o = stop.order
            stop_info = {"type": o.orderType, "stop": _num(o.auxPrice) if o.orderType == "STP" else _num(o.trailStopPrice),
                         "trail_amount": _num(o.auxPrice) if o.orderType == "TRAIL" else None,
                         "quantity": float(o.totalQuantity), "status": stop.orderStatus.status}
        return position, stop_info

    async def snapshot(self) -> dict:
        async with self._lock:  # één aanvraag tegelijk naar IBKR
            await self.ensure_connected()
            bars = await self.bars()
            last = await self.price(self.contract) or bars[-1]["c"]
            account = await self.account()
            position, stop = await self.position_and_stop()
        state = load_state(self.cfg)
        c = self.cfg
        return {
            "source": "ibkr",
            "symbol": c.symbol,
            "port": c.port,
            "paper": c.port in (7497, 4002),
            "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "bars": bars,
            "last": last,
            "account": account,
            "position": position,
            "stop_order": stop,
            "trade": asdict(state) if state else None,
            "config": {
                "risk": c.risk_pct * 100, "smult": c.sizing_atr_mult, "tmult": c.trail_atr_mult,
                "anchor": c.trail_anchor, "be": c.breakeven_after_r or 0,
                "maxpos": c.max_position_pct * 100, "mode": c.stop_mode,
            },
        }


def create_app(feed: Feed) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        yield
        if feed.ib.isConnected():
            feed.ib.disconnect()

    app = FastAPI(title="WDC IBKR-feed", lifespan=lifespan)

    @app.get("/")
    async def index():
        return FileResponse(UI_FILE, headers={"Cache-Control": "no-store"})

    @app.get("/api/snapshot")
    async def snapshot():
        try:
            return await feed.snapshot()
        except Exception as e:  # toon de reden in de UI in plaats van een kale 500
            log.exception("Snapshot mislukt")
            if feed.ib.isConnected():
                feed.ib.disconnect()  # volgende poging verbindt opnieuw
            return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=503)

    return app


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    ap = argparse.ArgumentParser(description="Lokale UI met echte IBKR-data (read-only)")
    ap.add_argument("--ib-port", type=int, default=Config.port, help="7497 TWS paper, 4002 Gateway paper")
    ap.add_argument("--client-id", type=int, default=18, help="anders dan wdc_trader (17)")
    ap.add_argument("--port", type=int, default=8765, help="poort van de webserver")
    ap.add_argument("--fx", type=float, default=None, help="vaste wisselkoers basisvaluta->USD")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config(port=args.ib_port, client_id=args.client_id, fx_override=args.fx)
    print(f"Open http://127.0.0.1:{args.port} in je browser")
    uvicorn.run(create_app(Feed(cfg)), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
