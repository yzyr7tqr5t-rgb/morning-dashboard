# IBKR: WDC met ATR-positiegrootte en trailing stop

- `risk.py`: pure logica (ATR volgens Wilder, positiegrootte, ATR-trailing stop). Heeft geen IBKR nodig.
- `wdc_trader.py`: koppeling met TWS/IB Gateway via `ib_async`.

## Installatie
```bash
pip install -r ibkr/requirements.txt
python -m pytest ibkr -q
```
Zet in TWS de API-toegang aan: *Configure → API → Settings → Enable ActiveX and Socket Clients*.

## Gebruik
Standaard gebruikt het script **paper trading (poort 7497)** en een **dry-run**: zonder `--live` gaat er niets naar IBKR.
```bash
python -m ibkr.wdc_trader plan            # grootte, stop en risico bekijken
python -m ibkr.wdc_trader enter --live    # koop (limietorder) + GTC-stop als bracket
python -m ibkr.wdc_trader update --live   # trailing stop opschuiven, 1x per dag na het slot
python -m ibkr.wdc_trader status
```
Voorbeeld van een cron-regel (de Amerikaanse markt sluit om 22:00 Belgische tijd):
```
30 22 * * 1-5  cd ~/morning-dashboard && python -m ibkr.wdc_trader update --live >> ~/wdc.log 2>&1
```

## Regels (instelbaar in `Config`)
| Parameter | Standaard | Betekenis |
|---|---|---|
| `risk_pct` | 1 % | max. verlies per trade, als deel van je vermogen |
| `sizing_atr_mult` | 2,5 | initiële stop = instap − 2,5 × ATR(14) |
| `trail_atr_mult` | 3,0 | trailing stop = hoogste high sinds instap − 3 × ATR |
| `breakeven_after_r` | 1,5 | vanaf +1,5R gaat de stop minstens naar de instapprijs |
| `max_position_pct` | 20 % | maximale positiewaarde als deel van je vermogen |
| `stop_mode` | managed | `managed` = STP-order die het script opschuift, `native` = IBKR TRAIL-order |

Aantal aandelen = ⌊vermogen × risk_pct / (2,5 × ATR)⌋, begrensd door de maximale positie en de beschikbare middelen.
Een rekening in EUR wordt met de EUR.USD-koers omgerekend naar USD (of geef een vaste koers mee met `--fx 1.05`).
