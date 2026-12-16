"""IBKR-koppeling voor WDC: ATR-positiegrootte + trailing stop.

Gebruik (standaard paper trading op poort 7497 en dry-run, er wordt dan NIETS verstuurd):

    python -m ibkr.wdc_trader plan                 # toon grootte, stop en risico
    python -m ibkr.wdc_trader enter --live         # plaats instap + stop (bracket)
    python -m ibkr.wdc_trader update --live        # schuif trailing stop op (dagelijks na slot)
    python -m ibkr.wdc_trader status

Twee stopmodi:
  * managed (standaard): een gewone STP-order bij IBKR die dit script na elke
    dagcandle opschuift volgens de ATR-trailing stop. De stop staat altijd
    server-side bij IBKR, ook als je pc uit staat; alleen het opschuiven
    vereist dat `update` draait (bv. via cron om 22:30 Belgische tijd).
  * native: een IBKR TRAIL-order met een vaste afstand = multiplier x ATR op
    het moment van instap. Volledig server-side, maar past zich niet aan als
    de volatiliteit verandert.

Vereist: `pip install ib_async`, en TWS of IB Gateway met API-toegang aan.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Literal

from .risk import AtrTrailingStop, Bar, atr_series, size_position

log = logging.getLogger("wdc_trader")

ORDER_REF_ENTRY = "WDC-ATR-ENTRY"
ORDER_REF_STOP = "WDC-ATR-STOP"


@dataclass
class Config:
    symbol: str = "WDC"
    exchange: str = "SMART"
    primary_exchange: str = "NASDAQ"
    currency: str = "USD"

    host: str = "127.0.0.1"
    port: int = 7497            # 7497 = TWS paper, 7496 = TWS live, 4002/4001 = Gateway
    client_id: int = 17

    atr_period: int = 14
    sizing_atr_mult: float = 2.5   # initiële stop = instap - 2,5 x ATR
    trail_atr_mult: float = 3.0    # trailing stop = hoogste high - 3 x ATR
    trail_anchor: Literal["high", "close"] = "high"
    breakeven_after_r: float | None = 1.5
    risk_pct: float = 0.01         # 1% van het vermogen per trade
    max_position_pct: float = 0.20 # max 20% van het vermogen in WDC
    stop_mode: Literal["managed", "native"] = "managed"
    entry_limit_offset_pct: float = 0.002  # limiet 0,2% boven laatste koers
    fx_override: float | None = None       # vaste koers basisvaluta->USD (bv. 1.05)

    state_file: str = str(Path.home() / ".wdc_trader_state.json")


@dataclass
class TradeState:
    entry_date: str
    entry_price: float
    shares: int
    initial_stop: float
    current_stop: float
    stop_mode: str


# ---------------------------------------------------------------------------
# Status bewaren (instapdatum/prijs zijn nodig om de stop te reconstrueren)
# ---------------------------------------------------------------------------

def load_state(cfg: Config) -> TradeState | None:
    p = Path(cfg.state_file)
    if not p.exists():
        return None
    return TradeState(**json.loads(p.read_text()))


def save_state(cfg: Config, state: TradeState | None) -> None:
    p = Path(cfg.state_file)
    if state is None:
        p.unlink(missing_ok=True)
    else:
        p.write_text(json.dumps(asdict(state), indent=2))


# ---------------------------------------------------------------------------
# IBKR-hulpfuncties
# ---------------------------------------------------------------------------

def connect(cfg: Config):
    from ib_async import IB  # lazy import: risk.py blijft testbaar zonder ib_async

    ib = IB()
    ib.connect(cfg.host, cfg.port, clientId=cfg.client_id, timeout=10)
    if cfg.port in (7496, 4001):
        log.warning("Verbonden met een LIVE-poort (%s).", cfg.port)
    return ib


def contract(ib, cfg: Config):
    from ib_async import Stock

    c = Stock(cfg.symbol, cfg.exchange, cfg.currency, primaryExchange=cfg.primary_exchange)
    ib.qualifyContracts(c)
    return c


def daily_bars(ib, c, duration: str = "1 Y") -> list[Bar]:
    raw = ib.reqHistoricalData(
        c, endDateTime="", durationStr=duration, barSizeSetting="1 day",
        whatToShow="TRADES", useRTH=True, formatDate=1,
    )
    if not raw:
        raise RuntimeError("Geen historische data ontvangen (marktdata-abonnement?)")
    return [Bar(str(b.date), b.open, b.high, b.low, b.close) for b in raw]


def last_price(ib, c) -> float:
    ib.reqMarketDataType(3)  # val terug op vertraagde data als je geen realtime abonnement hebt
    t = ib.reqMktData(c, "", False, False)
    ib.sleep(2)
    price = t.marketPrice()
    ib.cancelMktData(c)
    if price is None or math.isnan(price) or price <= 0:
        price = t.close
    if price is None or math.isnan(price) or price <= 0:
        raise RuntimeError("Geen bruikbare koers voor WDC")
    return float(price)


def equity_in_usd(ib, cfg: Config) -> tuple[float, float]:
    """NetLiquidation en AvailableFunds, omgerekend naar USD (rekening in EUR)."""
    values = {(v.tag, v.currency): float(v.value) for v in ib.accountSummary()
              if v.tag in ("NetLiquidation", "AvailableFunds") and v.currency != ""}
    base = next(cur for (tag, cur) in values if tag == "NetLiquidation")
    net, avail = values[("NetLiquidation", base)], values[("AvailableFunds", base)]
    if base == cfg.currency:
        return net, avail

    fx = cfg.fx_override
    if fx is None:
        from ib_async import Forex

        pair = Forex(f"{base}{cfg.currency}")
        ib.qualifyContracts(pair)
        fx = last_price(ib, pair)
    log.info("Rekening in %s, omgerekend aan %s%s = %.4f", base, base, cfg.currency, fx)
    return net * fx, avail * fx


def find_stop_trade(ib):
    for t in ib.openTrades():
        if t.order.orderRef == ORDER_REF_STOP:
            return t
    return None


def round_tick(price: float, tick: float = 0.01, down: bool = True) -> float:
    steps = price / tick
    steps = math.floor(steps + 1e-9) if down else math.ceil(steps - 1e-9)
    return round(steps * tick, 2)


# ---------------------------------------------------------------------------
# Commando's
# ---------------------------------------------------------------------------

def make_plan(ib, cfg: Config):
    c = contract(ib, cfg)
    bars = daily_bars(ib, c)
    atr_now = atr_series(bars, cfg.atr_period)[-1]
    price = last_price(ib, c)
    equity, avail = equity_in_usd(ib, cfg)
    sizing = size_position(
        equity, price, atr_now,
        risk_pct=cfg.risk_pct, atr_multiplier=cfg.sizing_atr_mult,
        max_position_pct=cfg.max_position_pct, available_cash=avail,
    )
    return c, price, atr_now, equity, sizing


def cmd_plan(ib, cfg: Config) -> None:
    _, price, atr_now, equity, s = make_plan(ib, cfg)
    print(f"WDC laatste koers     : ${price:,.2f}")
    print(f"ATR({cfg.atr_period})              : ${atr_now:,.2f}  ({atr_now / price:.2%} van de koers)")
    print(f"Vermogen (USD)        : ${equity:,.0f}")
    print(f"Risicobudget          : ${s.risk_budget:,.0f}  ({cfg.risk_pct:.2%})")
    print(f"Initiële stop         : ${s.stop_price:,.2f}  ({cfg.sizing_atr_mult} x ATR = ${s.stop_distance:,.2f})")
    print(f"Aantal aandelen       : {s.shares}  (begrensd door: {s.limited_by})")
    print(f"Positiewaarde         : ${s.position_value:,.0f}  ({s.position_value / equity:.1%} van vermogen)")
    print(f"Verlies bij stop      : ${s.risk_at_stop:,.0f}")
    if cfg.stop_mode == "native":
        print(f"Native trail-afstand  : ${cfg.trail_atr_mult * atr_now:,.2f}")


def cmd_enter(ib, cfg: Config, live: bool) -> None:
    from ib_async import LimitOrder, Order

    if load_state(cfg) or any(p.contract.symbol == cfg.symbol and p.position != 0
                              for p in ib.positions()):
        raise SystemExit("Er is al een WDC-positie of opgeslagen trade; eerst afsluiten.")

    c, price, atr_now, _, s = make_plan(ib, cfg)
    if s.shares <= 0:
        raise SystemExit("Positiegrootte is 0: risicobudget te klein voor de huidige ATR.")

    limit = round_tick(price * (1 + cfg.entry_limit_offset_pct), down=False)
    parent = LimitOrder("BUY", s.shares, limit, tif="DAY", orderRef=ORDER_REF_ENTRY,
                        transmit=False)
    parent.orderId = ib.client.getReqId()

    if cfg.stop_mode == "native":
        stop = Order(action="SELL", totalQuantity=s.shares, orderType="TRAIL",
                     auxPrice=round_tick(cfg.trail_atr_mult * atr_now),
                     trailStopPrice=s.stop_price)
    else:
        stop = Order(action="SELL", totalQuantity=s.shares, orderType="STP",
                     auxPrice=s.stop_price)
    stop.parentId, stop.tif, stop.orderRef, stop.transmit = parent.orderId, "GTC", ORDER_REF_STOP, True

    print(f"KOOP {s.shares} WDC limiet ${limit:.2f} | {stop.orderType}-stop ${s.stop_price:.2f}")
    if not live:
        print("Dry-run: niets verstuurd. Voeg --live toe om te plaatsen.")
        return

    ib.placeOrder(c, parent)
    ib.placeOrder(c, stop)
    ib.sleep(2)
    save_state(cfg, TradeState(date.today().isoformat(), limit, s.shares,
                               s.stop_price, s.stop_price, cfg.stop_mode))
    print("Orders geplaatst. Instapprijs wordt bij de eerste `update` gecorrigeerd naar de fill.")


def cmd_update(ib, cfg: Config, live: bool) -> None:
    state = load_state(cfg)
    if state is None:
        raise SystemExit("Geen opgeslagen trade gevonden.")

    pos = next((p for p in ib.positions() if p.contract.symbol == cfg.symbol), None)
    stop_trade = find_stop_trade(ib)
    if pos is None or pos.position == 0:
        if stop_trade is None:
            print("Positie is gesloten (stop uitgevoerd?). Status gewist.")
            if live:
                save_state(cfg, None)
            return
        print("Instap nog niet gevuld; niets te doen.")
        return

    # Corrigeer de instapprijs naar de werkelijke gemiddelde fill.
    state.entry_price = round(float(pos.avgCost), 4)
    state.shares = int(float(pos.position))

    if state.stop_mode == "native":
        print(f"Native TRAIL-order, beheerd door IBKR. Positie {state.shares} @ ${state.entry_price:.2f}")
        return

    c = contract(ib, cfg)
    bars = daily_bars(ib, c)
    atrs = atr_series(bars, cfg.atr_period)
    since = [(b, a) for b, a in zip(bars, atrs) if b.date[:10] > state.entry_date]

    trail = AtrTrailingStop(
        entry_price=state.entry_price, initial_stop=state.initial_stop,
        multiplier=cfg.trail_atr_mult, anchor=cfg.trail_anchor,
        breakeven_after_r=cfg.breakeven_after_r,
    )
    new_stop = trail.replay([b for b, _ in since], [a for _, a in since])
    new_stop = max(new_stop, state.current_stop)  # nooit terugzetten

    if stop_trade is None:
        raise SystemExit("LET OP: positie zonder stop-order bij IBKR! Plaats handmatig een stop.")

    current = float(stop_trade.order.auxPrice)  # ib_async kan Decimal teruggeven
    print(f"Positie {state.shares} WDC @ ${state.entry_price:.2f} | "
          f"stop nu ${current:.2f} -> berekend ${new_stop:.2f}")
    if new_stop <= current + 1e-9:
        print("Stop blijft staan.")
        return
    if trail.stopped_out or new_stop >= bars[-1].close:
        raise SystemExit(f"LET OP: berekende stop ${new_stop:.2f} ligt op/boven de laatste koers "
                         f"${bars[-1].close:.2f}; aanpassen zou meteen verkopen. Controleer handmatig.")
    if not live:
        print("Dry-run: stop niet aangepast. Voeg --live toe.")
        return

    stop_trade.order.auxPrice = new_stop
    stop_trade.order.totalQuantity = state.shares
    ib.placeOrder(stop_trade.contract, stop_trade.order)  # zelfde orderId = wijziging
    ib.sleep(2)
    state.current_stop = new_stop
    save_state(cfg, state)
    print(f"Stop opgeschoven naar ${new_stop:.2f}.")


def cmd_status(ib, cfg: Config) -> None:
    print("Opgeslagen trade:", load_state(cfg))
    for p in ib.positions():
        if p.contract.symbol == cfg.symbol:
            print(f"Positie: {p.position} @ ${p.avgCost:.2f}")
    t = find_stop_trade(ib)
    print("Stop-order:", f"{t.order.orderType} ${t.order.auxPrice:.2f} ({t.orderStatus.status})" if t else "geen")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="WDC ATR-sizing en trailing stop voor IBKR")
    ap.add_argument("command", choices=["plan", "enter", "update", "status"])
    ap.add_argument("--live", action="store_true", help="orders echt versturen (anders dry-run)")
    ap.add_argument("--port", type=int, default=Config.port)
    ap.add_argument("--risk-pct", type=float, default=Config.risk_pct)
    ap.add_argument("--stop-mode", choices=["managed", "native"], default=Config.stop_mode)
    ap.add_argument("--fx", type=float, default=None, help="vaste wisselkoers basisvaluta->USD")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config(port=args.port, risk_pct=args.risk_pct, stop_mode=args.stop_mode,
                 fx_override=args.fx)

    ib = connect(cfg)
    try:
        if args.command == "plan":
            cmd_plan(ib, cfg)
        elif args.command == "enter":
            cmd_enter(ib, cfg, args.live)
        elif args.command == "update":
            cmd_update(ib, cfg, args.live)
        else:
            cmd_status(ib, cfg)
    finally:
        ib.disconnect()


if __name__ == "__main__":
    main()
