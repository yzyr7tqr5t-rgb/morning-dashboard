"""Pure risicologica: ATR, positiegrootte op basis van volatiliteit en een ATR-trailing stop.

Deze module heeft geen afhankelijkheden van IBKR, zodat alles los te testen is.
Alle bedragen staan in de handelsvaluta van het instrument (voor WDC: USD).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable, Literal, Sequence


@dataclass(frozen=True)
class Bar:
    """Eén koersbalk (bv. een dagcandle)."""

    date: str
    open: float
    high: float
    low: float
    close: float


# ---------------------------------------------------------------------------
# ATR
# ---------------------------------------------------------------------------

def true_ranges(bars: Sequence[Bar]) -> list[float]:
    """True Range per balk. De eerste balk heeft geen vorige slotkoers: TR = high - low."""
    trs: list[float] = []
    prev_close: float | None = None
    for b in bars:
        if b.high < b.low:
            raise ValueError(f"Ongeldige balk op {b.date}: high < low")
        if prev_close is None:
            tr = b.high - b.low
        else:
            tr = max(b.high - b.low, abs(b.high - prev_close), abs(b.low - prev_close))
        trs.append(tr)
        prev_close = b.close
    return trs


def atr_series(bars: Sequence[Bar], period: int = 14) -> list[float | None]:
    """ATR volgens Wilder per balk. Waarden vóór er `period` balken zijn, zijn None."""
    if period < 1:
        raise ValueError("period moet >= 1 zijn")
    trs = true_ranges(bars)
    out: list[float | None] = [None] * len(trs)
    if len(trs) < period:
        return out
    atr = sum(trs[:period]) / period
    out[period - 1] = atr
    for i in range(period, len(trs)):
        atr = (atr * (period - 1) + trs[i]) / period
        out[i] = atr
    return out


def atr(bars: Sequence[Bar], period: int = 14) -> float:
    """Meest recente ATR (Wilder)."""
    series = atr_series(bars, period)
    if not series or series[-1] is None:
        raise ValueError(f"Minstens {period} balken nodig voor ATR({period}), kreeg {len(bars)}")
    return series[-1]


# ---------------------------------------------------------------------------
# Positiegrootte
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SizingResult:
    shares: int
    stop_price: float
    stop_distance: float
    risk_budget: float          # wat je maximaal wilt verliezen
    risk_at_stop: float         # wat je effectief verliest als de stop raakt
    position_value: float
    limited_by: Literal["risk", "max_position", "cash"]

    @property
    def risk_per_share(self) -> float:
        return self.stop_distance


def size_position(
    equity: float,
    entry_price: float,
    atr_value: float,
    *,
    risk_pct: float = 0.01,
    atr_multiplier: float = 2.5,
    max_position_pct: float = 0.20,
    available_cash: float | None = None,
    lot_size: int = 1,
    side: Literal["long", "short"] = "long",
) -> SizingResult:
    """Bepaal het aantal aandelen zodat een stop op `atr_multiplier` x ATR
    hooguit `risk_pct` van het vermogen kost.

    aantal = floor(equity * risk_pct / (atr_multiplier * ATR))

    begrensd door:
      * max_position_pct: maximale positiewaarde als fractie van het vermogen;
      * available_cash: beschikbare koopkracht (optioneel);
      * lot_size: afronden naar beneden op veelvouden.
    """
    if equity <= 0:
        raise ValueError("equity moet positief zijn")
    if entry_price <= 0 or atr_value <= 0:
        raise ValueError("entry_price en atr_value moeten positief zijn")
    if not 0 < risk_pct <= 0.05:
        raise ValueError("risk_pct moet tussen 0 en 0.05 (5%) liggen")
    if atr_multiplier <= 0:
        raise ValueError("atr_multiplier moet positief zijn")

    stop_distance = atr_multiplier * atr_value
    if side == "long":
        stop_price = entry_price - stop_distance
        if stop_price <= 0:
            raise ValueError("Stop zou onder 0 liggen: ATR-multiplier te groot")
    else:
        stop_price = entry_price + stop_distance

    risk_budget = equity * risk_pct
    by_risk = math.floor(risk_budget / stop_distance)
    candidates = {"risk": by_risk,
                  "max_position": math.floor(equity * max_position_pct / entry_price)}
    if available_cash is not None:
        candidates["cash"] = math.floor(max(available_cash, 0) / entry_price)

    # Bij gelijkstand wint "risk" (eerste sleutel), zodat de reden leesbaar blijft.
    limited_by = min(candidates, key=lambda k: candidates[k])
    shares = max(candidates[limited_by], 0)
    shares = (shares // lot_size) * lot_size

    return SizingResult(
        shares=shares,
        stop_price=round(stop_price, 2),
        stop_distance=stop_distance,
        risk_budget=risk_budget,
        risk_at_stop=shares * stop_distance,
        position_value=shares * entry_price,
        limited_by=limited_by,
    )


# ---------------------------------------------------------------------------
# Trailing stop
# ---------------------------------------------------------------------------

@dataclass
class AtrTrailingStop:
    """ATR-trailing stop (Chandelier-stijl) die alleen in je voordeel beweegt.

    Long:  stop = max(vorige stop, anker - multiplier * ATR)
    Short: stop = min(vorige stop, anker + multiplier * ATR)

    anchor="high":  anker = hoogste high (long) / laagste low (short) sinds instap
    anchor="close": anker = slotkoers van de laatste balk

    breakeven_after_r: zodra de koers `x` keer het initiële risico (R) in de
    winst staat, gaat de stop minstens naar de instapprijs. None = uit.
    """

    entry_price: float
    initial_stop: float
    multiplier: float = 3.0
    anchor: Literal["high", "close"] = "high"
    side: Literal["long", "short"] = "long"
    breakeven_after_r: float | None = 1.5
    tick_size: float = 0.01

    stop: float = field(init=False)
    extreme: float = field(init=False)
    stopped_out: bool = field(default=False, init=False)
    exit_price: float | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if self.side == "long" and self.initial_stop >= self.entry_price:
            raise ValueError("Bij long moet de initiële stop onder de instapprijs liggen")
        if self.side == "short" and self.initial_stop <= self.entry_price:
            raise ValueError("Bij short moet de initiële stop boven de instapprijs liggen")
        self.stop = self.initial_stop
        self.extreme = self.entry_price

    @property
    def initial_risk(self) -> float:
        return abs(self.entry_price - self.initial_stop)

    def _round(self, price: float) -> float:
        # Long-stop naar beneden afronden, short-stop naar boven: nooit krapper dan berekend.
        steps = price / self.tick_size
        steps = math.floor(steps + 1e-9) if self.side == "long" else math.ceil(steps - 1e-9)
        return round(steps * self.tick_size, 10)

    def update(self, bar: Bar, atr_value: float) -> float:
        """Verwerk een afgesloten balk en geef de nieuwe stop terug.

        Eerst wordt gecontroleerd of de bestaande stop geraakt werd tijdens de
        balk; pas daarna wordt de stop voor de volgende balk opgeschoven.
        """
        if self.stopped_out:
            return self.stop

        long = self.side == "long"
        hit = bar.low <= self.stop if long else bar.high >= self.stop
        if hit:
            self.stopped_out = True
            # Gap door de stop heen: je wordt aan de openingskoers uitgevoerd.
            gapped = bar.open < self.stop if long else bar.open > self.stop
            self.exit_price = bar.open if gapped else self.stop
            return self.stop

        if long:
            self.extreme = max(self.extreme, bar.high)
        else:
            self.extreme = min(self.extreme, bar.low)

        ref = (self.extreme if self.anchor == "high" else bar.close)
        candidate = ref - self.multiplier * atr_value if long else ref + self.multiplier * atr_value

        if self.breakeven_after_r is not None:
            gain = (self.extreme - self.entry_price) if long else (self.entry_price - self.extreme)
            if gain >= self.breakeven_after_r * self.initial_risk:
                candidate = max(candidate, self.entry_price) if long else min(candidate, self.entry_price)

        candidate = self._round(candidate)
        self.stop = max(self.stop, candidate) if long else min(self.stop, candidate)
        return self.stop

    def replay(self, bars: Iterable[Bar], atrs: Iterable[float | None]) -> float:
        """Speel een reeks balken (sinds instap) af. Balken zonder ATR worden overgeslagen."""
        for bar, a in zip(bars, atrs):
            if a is None:
                continue
            self.update(bar, a)
            if self.stopped_out:
                break
        return self.stop
