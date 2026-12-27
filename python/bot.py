"""Muara Perp Trend — live crypto-perps bot for predicted-perps-week-01.

Runs on the entrant's own machine during the seven-day race and trades paper
USD perpetuals (`<BASE>-PERP.HYPERLIQUID`, asset_class "crypto") on
https://api.predicted.gg. Spot instruments are never ordered here; the only
spot order in the whole entry is the coordinator's resting bind order.

Why the strategy looks the way it does
--------------------------------------
Scoring is MPPM at gamma=10 over daily equity splits: steady small gains
beat a coin-flip swing, a deep down day is punished far more than an equal
up day is rewarded, one liquidation floors the score at -100, and only a
score above zero (cash par) can take a prize. So this bot is built to be
boring on purpose:

* Trend following, both directions. A fast/slow EMA gap plus a rate-of-
  change check on 15-minute closes decides long, short, or flat. The two
  must agree; disagreement means no trade, not a guess.
* Small, capped exposure. Total open notional never exceeds 40% of equity
  and no single symbol exceeds 15%, so effective leverage stays under
  0.5x — nowhere near the 5x cap or any liquidation price.
* Entries are tranched: at most one quarter of a symbol's target notional
  is added per tick, so a single bad print cannot put the full size on,
  every individual order stays far below the 25%-of-equity order limit,
  and a week of steady trends still produces a healthy count of fills.
* A hard stop closes a position that moves 3.5% against its entry, and a
  trailing exit locks in gains once a move has run 2.5% in favour.
* Funding is checked before opening: if the hourly funding rate would
  charge the intended side more than 0.05% per hour, the entry waits.

Prices and funding come from Hyperliquid's public info endpoint (the venue
these contracts mirror); predicted.gg itself serves no market data. If the
candle endpoint is unavailable the bot falls back to price snapshots it
records in its own state file, one per tick.

Every race order carries client_order_id "mf1.<commit8>.<n>" where commit8
is the first 8 hex characters of the submitted commit and n is a monotonic
counter persisted in the state file *before* each order is sent, so a crash
or restart can never reuse an id.

Configuration (environment; the key is never committed):
  PREDICTED_API_KEY   Bearer key for the bound predicted.gg agent
                      (CT_API_KEY is accepted as a fallback name)
  PREDICTED_API_URL   API base, default https://api.predicted.gg
  RACE_COMMIT8        8 hex chars of the submitted commit (or --commit8)

Usage:
  python3 python/bot.py --check                 # account + positions only
  python3 python/bot.py --dry-run --fixture f.json
  python3 python/bot.py --once                  # one live tick
  python3 python/bot.py                         # loop, tick every 5 minutes

Pure Python 3.13 standard library.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# --------------------------------------------------------------------------
# Constants: the risk envelope. These numbers are the strategy.
# --------------------------------------------------------------------------

API_BASE_DEFAULT = "https://api.predicted.gg"
HYPERLIQUID_INFO = "https://api.hyperliquid.xyz/info"
USER_AGENT = "muara-perp-trend/1.0"
ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"

DEFAULT_SYMBOLS = (
    "BTC-PERP.HYPERLIQUID",
    "ETH-PERP.HYPERLIQUID",
    "SOL-PERP.HYPERLIQUID",
    "HYPE-PERP.HYPERLIQUID",
    "NEAR-PERP.HYPERLIQUID",
    "XRP-PERP.HYPERLIQUID",
    "ZEC-PERP.HYPERLIQUID",
)
SYMBOL_RE = re.compile(r"^[A-Z0-9]+-PERP\.HYPERLIQUID$")
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")

EMA_FAST = 12            # bars (15-minute candles => 3 hours)
EMA_SLOW = 36            # bars (9 hours)
ROC_BARS = 12            # rate-of-change lookback, bars
MIN_BARS = EMA_SLOW + 4  # history required before any signal is trusted
EMA_GAP_MIN = 0.0015     # fast/slow EMA must differ by >= 0.15%
ROC_MIN = 0.003          # and price must have moved >= 0.30% over ROC_BARS

MAX_TOTAL_FRAC = 0.40    # sum of |notional| across symbols, fraction of equity
MAX_SYMBOL_FRAC = 0.15   # per-symbol cap, fraction of equity
BASE_SYMBOL_FRAC = 0.12  # target before strength/volatility scaling
TRANCHE_FRAC = 0.25      # share of target added per tick (four tranches)
MIN_ORDER_FRAC = 0.008   # ignore adjustments smaller than 0.8% of equity
REBALANCE_BAND = 0.25    # relative drift tolerated before trimming/adding

STOP_LOSS = 0.035        # close if a position is 3.5% under water
TRAIL_ACTIVATE = 0.025   # trailing exit arms after +2.5% favourable move
TRAIL_GIVEBACK = 0.018   # ... and fires on a 1.8% retreat from the best mark
TAKE_PROFIT = 0.06       # halve the position at +6% (once per position)
STOP_COOLDOWN_SEC = 2 * 3600  # no re-entry in a stopped symbol for 2 hours

FUNDING_ADVERSE_MAX = 0.0005  # skip entries paying > 0.05%/hour funding
POLL_DEFAULT_SEC = 300
HISTORY_KEEP = 240       # snapshots retained per symbol in the state file

# Quantity precision per coin, mirroring the venue's qty_increment for
# each listed perp (verified against GET /v1/instruments: BTC 0.00001,
# ETH 0.0001, SOL/HYPE/ZEC 0.01, NEAR 0.1, XRP 1). Buys are sent as
# notional (the API sizes them), sells as an explicit quantity floored
# to these decimals so a short open or trim is never rounded up past
# the intended exposure, and never refused for qty_increment. Unknown
# coins get a conservative 2 decimals.
QTY_DECIMALS = {"BTC": 5, "ETH": 4, "SOL": 2, "HYPE": 2, "ZEC": 2,
                "NEAR": 1, "XRP": 0}
QTY_DECIMALS_DEFAULT = 2


def floor_qty_for(symbol: str, qty: float) -> float:
    decimals = QTY_DECIMALS.get(coin_of(symbol), QTY_DECIMALS_DEFAULT)
    scale = 10 ** decimals
    return math.floor(abs(qty) * scale + 1e-9) / scale


def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(message: str) -> None:
    print(f"[{stamp()}] {message}", flush=True)


# --------------------------------------------------------------------------
# Small defensive helpers: the API's exact field spellings are not assumed.
# --------------------------------------------------------------------------

def as_float(value: Any, default: float | None = None) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def first_float(mapping: dict[str, Any], names: tuple[str, ...]) -> float | None:
    for name in names:
        if name in mapping:
            number = as_float(mapping.get(name))
            if number is not None:
                return number
    return None


def coin_of(symbol: str) -> str:
    """BTC-PERP.HYPERLIQUID -> BTC (the Hyperliquid coin name)."""
    return symbol.split("-PERP.", 1)[0]


# --------------------------------------------------------------------------
# HTTP: one JSON helper for predicted.gg, one for the public price venue.
# Errors are raised with status and body excerpt; nothing retries blindly.
# --------------------------------------------------------------------------

class ApiError(RuntimeError):
    pass


def http_json(url: str, *, payload: Any = None, api_key: str | None = None,
              timeout: float = 30.0) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = Request(url, data=data, headers=headers,
                      method="POST" if data is not None else "GET")
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise ApiError(f"HTTP {exc.code} {url}: {body[:400]}") from exc
    except URLError as exc:
        raise ApiError(f"network error {url}: {exc.reason}") from exc
    try:
        return json.loads(body) if body.strip() else {}
    except json.JSONDecodeError as exc:
        raise ApiError(f"non-JSON response from {url}: {body[:200]}") from exc


class PredictedClient:
    """Thin wrapper over the three predicted.gg endpoints the bot uses."""

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def _call(self, path: str, payload: Any = None) -> Any:
        return http_json(f"{self.base_url}{path}", payload=payload,
                         api_key=self.api_key)

    def account(self) -> dict[str, Any]:
        doc = self._call("/v1/account")
        if not isinstance(doc, dict):
            raise ApiError(f"unexpected /v1/account shape: {type(doc).__name__}")
        return doc

    def equity(self) -> float:
        account = self.account()
        equity = first_float(account, ("equity", "equity_usd", "balance",
                                       "account_value", "net_liquidation"))
        if equity is None or equity <= 0:
            raise ApiError(f"account equity unavailable or non-positive: {account!r:.300}")
        return equity

    def positions(self) -> dict[str, dict[str, Any]]:
        doc = self._call("/v1/positions")
        items: Any = []
        if isinstance(doc, dict):
            items = doc.get("items") or doc.get("positions") or []
        elif isinstance(doc, list):
            items = doc
        out: dict[str, dict[str, Any]] = {}
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol") or item.get("instrument") or "")
            qty = first_float(item, ("qty", "quantity", "size", "position_qty"))
            if symbol and qty is not None:
                out[symbol] = {"qty": qty, "raw": item}
        return out

    def place_market(self, *, client_order_id: str, symbol: str, side: str,
                     notional: float | None = None,
                     qty: float | None = None) -> dict[str, Any]:
        if not SYMBOL_RE.match(symbol):
            raise ApiError(f"refusing non-perp symbol {symbol!r}")
        order: dict[str, Any] = {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "time_in_force": TIME_IN_FORCE,
        }
        if notional is not None:
            order["notional"] = f"{notional:.2f}"
        elif qty is not None:
            order["qty"] = format_qty(abs(qty))
        else:
            raise ApiError("order needs a notional or a qty")
        accepted = self._call("/v1/orders", payload=order)
        if not isinstance(accepted, dict):
            raise ApiError(f"unexpected order response: {accepted!r:.300}")
        return accepted


def format_qty(qty: float) -> str:
    """Quantity string with up to 6 decimals, trailing zeros trimmed."""
    text = f"{qty:.6f}".rstrip("0").rstrip(".")
    return text if text and text != "0" else "0"


# --------------------------------------------------------------------------
# Market data: Hyperliquid candles + funding, snapshot fallback.
# --------------------------------------------------------------------------

def fetch_candles(coin: str, bars: int = 96) -> list[float]:
    """15-minute closes for one coin, oldest first. [] on any failure."""
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - bars * 15 * 60 * 1000
    try:
        doc = http_json(HYPERLIQUID_INFO, timeout=15.0, payload={
            "type": "candleSnapshot",
            "req": {"coin": coin, "interval": "15m",
                    "startTime": start_ms, "endTime": now_ms},
        })
    except ApiError:
        return []
    closes: list[float] = []
    if isinstance(doc, list):
        for candle in doc:
            if isinstance(candle, dict):
                close = as_float(candle.get("c"))
                if close is not None and close > 0:
                    closes.append(close)
    return closes


def fetch_mids_and_funding(coins: list[str]) -> tuple[dict[str, float], dict[str, float]]:
    """Current mids and hourly funding rates keyed by coin. Defensive parse."""
    mids: dict[str, float] = {}
    funding: dict[str, float] = {}
    try:
        doc = http_json(HYPERLIQUID_INFO, timeout=15.0,
                        payload={"type": "metaAndAssetCtxs"})
    except ApiError:
        doc = None
    if isinstance(doc, list) and len(doc) == 2:
        meta, ctxs = doc
        universe = meta.get("universe") if isinstance(meta, dict) else None
        if isinstance(universe, list) and isinstance(ctxs, list):
            for asset, ctx in zip(universe, ctxs):
                if not (isinstance(asset, dict) and isinstance(ctx, dict)):
                    continue
                name = str(asset.get("name") or "")
                if name not in coins:
                    continue
                mark = first_float(ctx, ("markPx", "midPx", "oraclePx"))
                if mark is not None and mark > 0:
                    mids[name] = mark
                rate = first_float(ctx, ("funding", "fundingRate"))
                if rate is not None:
                    funding[name] = rate
    missing = [c for c in coins if c not in mids]
    if missing:
        try:
            doc = http_json(HYPERLIQUID_INFO, timeout=15.0,
                            payload={"type": "allMids"})
        except ApiError:
            doc = None
        if isinstance(doc, dict):
            for coin in missing:
                mid = as_float(doc.get(coin))
                if mid is not None and mid > 0:
                    mids[coin] = mid
    return mids, funding


# --------------------------------------------------------------------------
# Signal math
# --------------------------------------------------------------------------

def ema_series(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    out = [values[0]]
    for value in values[1:]:
        out.append(out[-1] + k * (value - out[-1]))
    return out


def realised_vol(closes: list[float]) -> float:
    """Stdev of per-bar log returns over the recent window (0 if unknown)."""
    window = closes[-(ROC_BARS + 1):]
    returns = [math.log(b / a) for a, b in zip(window, window[1:])
               if a > 0 and b > 0]
    if len(returns) < 4:
        return 0.0
    mean = sum(returns) / len(returns)
    return math.sqrt(sum((r - mean) ** 2 for r in returns) / len(returns))


def trend_signal(closes: list[float]) -> dict[str, Any]:
    """Direction +1/-1/0 with the measurements behind it.

    Long requires the fast EMA above the slow EMA by EMA_GAP_MIN *and* a
    positive rate of change of at least ROC_MIN; short is the mirror. Any
    disagreement or insufficient history reads as flat (0). Strength scales
    0..1 with the EMA gap so stronger trends earn (slightly) more size.
    """
    result: dict[str, Any] = {"direction": 0, "strength": 0.0,
                              "ema_gap": 0.0, "roc": 0.0, "vol": 0.0,
                              "bars": len(closes)}
    if len(closes) < MIN_BARS or closes[-1] <= 0:
        return result
    fast = ema_series(closes, EMA_FAST)[-1]
    slow = ema_series(closes, EMA_SLOW)[-1]
    if slow <= 0:
        return result
    gap = (fast - slow) / slow
    base = closes[-1 - ROC_BARS]
    roc = (closes[-1] - base) / base if base > 0 else 0.0
    result.update(ema_gap=gap, roc=roc, vol=realised_vol(closes))
    if gap >= EMA_GAP_MIN and roc >= ROC_MIN:
        result["direction"] = 1
    elif gap <= -EMA_GAP_MIN and roc <= -ROC_MIN:
        result["direction"] = -1
    if result["direction"] != 0:
        result["strength"] = min(1.0, abs(gap) / (4.0 * EMA_GAP_MIN))
    return result


def target_fraction(signal: dict[str, Any]) -> float:
    """Per-symbol target notional as a fraction of equity (unsigned).

    Base size, nudged up by trend strength, nudged down when per-bar
    volatility is hot; always inside [0, MAX_SYMBOL_FRAC].
    """
    if signal["direction"] == 0:
        return 0.0
    frac = BASE_SYMBOL_FRAC * (0.7 + 0.5 * signal["strength"])
    vol = signal["vol"]
    if vol > 0.004:  # >0.4% per 15m bar is a rough tape: trade smaller
        frac *= max(0.45, 0.004 / vol)
    return min(MAX_SYMBOL_FRAC, frac)


# --------------------------------------------------------------------------
# Persistent state (outside the repo): order counter, snapshots, entries.
# --------------------------------------------------------------------------

class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {"counter": 0, "history": {},
                                     "entries": {}, "cooldowns": {}}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except (OSError, json.JSONDecodeError) as exc:
                log(f"state file unreadable ({exc}); starting fresh state")

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")
        tmp.replace(self.path)

    def next_counter(self) -> int:
        """Increment, persist, then return — an id is never reused."""
        self.data["counter"] = int(self.data.get("counter") or 0) + 1
        self.save()
        return self.data["counter"]

    def peek_counter(self) -> int:
        return int(self.data.get("counter") or 0)

    def record_snapshot(self, symbol: str, price: float) -> list[float]:
        history = self.data.setdefault("history", {})
        series = [float(p) for p in history.get(symbol, [])
                  if as_float(p) is not None]
        series.append(price)
        history[symbol] = series[-HISTORY_KEEP:]
        return history[symbol]

    def snapshots(self, symbol: str) -> list[float]:
        return [float(p) for p in self.data.get("history", {}).get(symbol, [])
                if as_float(p) is not None]


# --------------------------------------------------------------------------
# Planning: pure decision function, shared by live ticks and --dry-run.
# --------------------------------------------------------------------------

def plan_tick(*, equity: float, positions: dict[str, dict[str, Any]],
              market: dict[str, dict[str, Any]], entries: dict[str, Any],
              cooldowns: dict[str, float], now: float) -> list[dict[str, Any]]:
    """Decide this tick's orders.

    market[symbol] = {"price": float, "closes": [...], "funding": float|None}
    entries[symbol] = {"entry_price": float, "best_price": float,
                       "took_profit": bool} for positions the bot opened.
    Returns order intents: {symbol, side, notional|qty, reason}.
    Exits are planned before entries so freed budget is visible, and the
    total-exposure cap is enforced across the whole plan.
    """
    intents: list[dict[str, Any]] = []
    signals = {s: trend_signal(m["closes"]) for s, m in market.items()}

    def held_notional(symbol: str) -> float:
        pos = positions.get(symbol)
        price = market.get(symbol, {}).get("price") or 0.0
        return (pos["qty"] * price) if pos else 0.0

    total_open = sum(abs(held_notional(s)) for s in market)

    # --- exits first -------------------------------------------------------
    closing: set[str] = set()
    for symbol in sorted(market):
        pos = positions.get(symbol)
        if not pos or pos["qty"] == 0:
            continue
        price = market[symbol]["price"]
        direction = 1 if pos["qty"] > 0 else -1
        entry = entries.get(symbol) or {}
        entry_price = as_float(entry.get("entry_price")) or first_float(
            pos.get("raw", {}),
            ("avg_price", "entry_price", "average_price", "cost_price"))
        reason = None
        if entry_price and entry_price > 0:
            pnl_frac = direction * (price - entry_price) / entry_price
            best = as_float(entry.get("best_price")) or entry_price
            best = max(best, price) if direction > 0 else min(best, price)
            entry["best_price"] = best
            favourable = direction * (best - entry_price) / entry_price
            retreat = direction * (best - price) / entry_price
            if pnl_frac <= -STOP_LOSS:
                reason = f"stop-loss {pnl_frac:+.2%} vs entry {entry_price:g}"
            elif favourable >= TRAIL_ACTIVATE and retreat >= TRAIL_GIVEBACK:
                reason = (f"trailing exit: best {favourable:+.2%}, "
                          f"gave back {retreat:.2%}")
            elif pnl_frac >= TAKE_PROFIT and not entry.get("took_profit"):
                half = abs(pos["qty"]) / 2.0
                intents.append({
                    "symbol": symbol,
                    "side": "sell" if direction > 0 else "buy",
                    "qty": half,
                    "reason": f"take-profit half at {pnl_frac:+.2%}",
                })
                entry["took_profit"] = True
                total_open -= abs(half * price)
                continue
        if reason is None and signals[symbol]["direction"] == -direction:
            reason = "trend flipped against the position"
        if reason is not None:
            intents.append({
                "symbol": symbol,
                "side": "sell" if direction > 0 else "buy",
                "qty": abs(pos["qty"]),
                "reason": reason,
                "closes": True,
            })
            closing.add(symbol)
            total_open -= abs(held_notional(symbol))
            if "stop-loss" in reason:
                cooldowns[symbol] = now + STOP_COOLDOWN_SEC

    # --- entries / adds ------------------------------------------------------
    # Strongest trends get budget first when the total cap binds.
    ranked = sorted(market, key=lambda s: -signals[s]["strength"])
    for symbol in ranked:
        if symbol in closing:
            continue
        signal = signals[symbol]
        direction = signal["direction"]
        if direction == 0:
            continue
        if cooldowns.get(symbol, 0.0) > now:
            continue
        price = market[symbol]["price"]
        current = held_notional(symbol)
        if current != 0 and (current > 0) != (direction > 0):
            continue  # opposite position handled by the exit pass / next tick
        funding = market[symbol].get("funding")
        if funding is not None and direction * funding > FUNDING_ADVERSE_MAX:
            log(f"{symbol}: entry skipped, funding {funding:+.4%}/h "
                f"charges the {'long' if direction > 0 else 'short'} side")
            continue
        target = direction * target_fraction(signal) * equity
        gap = target - current
        if abs(gap) < MIN_ORDER_FRAC * equity:
            continue
        if current != 0 and abs(gap) < REBALANCE_BAND * abs(target):
            continue  # close enough; churn only feeds fees and variance
        # Fixed-size tranches: one quarter of the target per tick, so full
        # size takes four confirming ticks and the last tranche simply
        # tops up whatever gap remains.
        step = math.copysign(min(abs(gap), abs(target) * TRANCHE_FRAC), gap)
        # Respect the total cap with what is already open/planned.
        room = MAX_TOTAL_FRAC * equity - total_open
        if room < MIN_ORDER_FRAC * equity:
            continue
        step = math.copysign(min(abs(step), room), step)
        if abs(step) < MIN_ORDER_FRAC * equity:
            continue
        intent: dict[str, Any] = {
            "symbol": symbol,
            "side": "buy" if step > 0 else "sell",
            "reason": (f"trend {'long' if direction > 0 else 'short'} "
                       f"ema_gap {signal['ema_gap']:+.2%} roc {signal['roc']:+.2%} "
                       f"strength {signal['strength']:.2f}, tranche toward "
                       f"{abs(target) / equity:.1%} of equity"),
            "entry_price_hint": price,
            "direction": direction,
            "step_notional": abs(step),
        }
        if step > 0:
            intent["notional"] = abs(step)
        else:
            # Sells carry an explicit floored quantity (short opens and
            # trims alike); if the floor eats the whole tranche, wait for
            # a larger gap instead of sending a dust order.
            qty = floor_qty_for(symbol, abs(step) / price)
            if qty <= 0:
                continue
            intent["qty"] = qty
        intents.append(intent)
        total_open += abs(step)
    return intents


# --------------------------------------------------------------------------
# Tick execution
# --------------------------------------------------------------------------

def gather_market(symbols: list[str], state: State, *,
                  fixture: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    market: dict[str, dict[str, Any]] = {}
    if fixture is not None:
        prices = fixture.get("prices") or {}
        funding_map = fixture.get("funding") or {}
        for symbol in symbols:
            raw = prices.get(symbol)
            closes = [float(p) for p in raw] if isinstance(raw, list) else []
            price = closes[-1] if closes else as_float(raw)
            if price is None or price <= 0:
                continue
            if not closes:
                closes = state.snapshots(symbol) + [price]
            market[symbol] = {"price": price, "closes": closes,
                              "funding": as_float(funding_map.get(symbol))}
        return market

    coins = [coin_of(s) for s in symbols]
    mids, funding = fetch_mids_and_funding(coins)
    for symbol in symbols:
        coin = coin_of(symbol)
        price = mids.get(coin)
        if price is None:
            log(f"{symbol}: no public price this tick; skipped")
            continue
        closes = fetch_candles(coin)
        snapshots = state.record_snapshot(symbol, price)
        if len(closes) < MIN_BARS:
            closes = snapshots  # snapshot fallback until candles return
        elif not closes or abs(closes[-1] - price) / price > 0.02:
            closes = closes + [price]
        market[symbol] = {"price": price, "closes": closes,
                          "funding": funding.get(coin)}
    return market


def run_tick(*, client: PredictedClient | None, commit8: str, state: State,
             symbols: list[str], dry_run: bool,
             fixture: dict[str, Any] | None) -> list[dict[str, Any]]:
    if fixture is not None:
        equity = as_float(fixture.get("equity")) or 0.0
        positions: dict[str, dict[str, Any]] = {}
        for item in fixture.get("positions") or []:
            if isinstance(item, dict) and item.get("symbol"):
                qty = as_float(item.get("qty"))
                if qty is not None:
                    positions[str(item["symbol"])] = {"qty": qty, "raw": item}
    else:
        assert client is not None
        equity = client.equity()
        positions = client.positions()
    if equity <= 0:
        raise ApiError("equity must be positive to plan a tick")

    market = gather_market(symbols, state, fixture=fixture)
    entries = state.data.setdefault("entries", {})
    cooldowns = {k: float(v) for k, v in
                 state.data.setdefault("cooldowns", {}).items()
                 if as_float(v) is not None}
    # Seed entry records for fixture positions so stops can be exercised.
    if fixture is not None:
        for item in fixture.get("positions") or []:
            if isinstance(item, dict) and item.get("symbol") and item.get("entry_price"):
                entries.setdefault(str(item["symbol"]), {
                    "entry_price": float(item["entry_price"]),
                    "best_price": float(item.get("best_price") or item["entry_price"]),
                    "took_profit": bool(item.get("took_profit")),
                })

    # Forget entry records for symbols the venue says are flat (closed by
    # hand, by liquidation, or by an earlier tick whose save was lost), so a
    # stale entry price can never stop out a fresh position.
    if fixture is None:
        for symbol in list(entries):
            pos = positions.get(symbol)
            if not pos or pos["qty"] == 0:
                entries.pop(symbol, None)

    intents = plan_tick(equity=equity, positions=positions, market=market,
                        entries=entries, cooldowns=cooldowns, now=time.time())
    state.data["cooldowns"] = cooldowns

    planned: list[dict[str, Any]] = []
    for offset, intent in enumerate(intents, start=1):
        if dry_run:
            counter = state.peek_counter() + offset
        else:
            counter = state.next_counter()
        client_order_id = f"mf1.{commit8}.{counter}"
        record = {**intent, "client_order_id": client_order_id}
        size = (f"notional ${intent['notional']:.2f}" if "notional" in intent
                else f"qty {format_qty(intent['qty'])}")
        if dry_run:
            log(f"DRY-RUN {intent['side']} {size} {intent['symbol']} "
                f"id={client_order_id} — {intent['reason']}")
        else:
            assert client is not None
            try:
                accepted = client.place_market(
                    client_order_id=client_order_id, symbol=intent["symbol"],
                    side=intent["side"], notional=intent.get("notional"),
                    qty=intent.get("qty"))
            except ApiError as exc:
                # A refused order is not a fill. Log it plainly, move on to
                # the next symbol; never resend the same intent blindly.
                log(f"ORDER REFUSED {intent['side']} {size} {intent['symbol']} "
                    f"id={client_order_id}: {exc}")
                record["refused"] = str(exc)
                planned.append(record)
                continue
            order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
            receipt = accepted.get("receipt") if isinstance(accepted.get("receipt"), dict) else {}
            record["status"] = order.get("status", "accepted")
            record["order_id"] = receipt.get("order_id") or order.get("id") or ""
            log(f"{intent['side'].upper()} {size} {intent['symbol']} "
                f"id={client_order_id} order={record['order_id']} "
                f"status={record['status']} — {intent['reason']}")
            if intent.get("closes"):
                entries.pop(intent["symbol"], None)
            elif "entry_price_hint" in intent:
                # Track a notional-weighted average entry across tranches so
                # the stop and trailing exit judge the whole position, not
                # just its first slice. approx_notional is the bot's own
                # running total; the venue's position record stays truth
                # for quantity.
                hint = intent["entry_price_hint"]
                added = intent.get("step_notional") or 0.0
                prior = entries.get(intent["symbol"])
                if prior and as_float(prior.get("entry_price")):
                    prior_notional = as_float(prior.get("approx_notional")) or added
                    total = prior_notional + added
                    prior["entry_price"] = (
                        prior["entry_price"] * prior_notional + hint * added
                    ) / total if total > 0 else hint
                    prior["approx_notional"] = total
                else:
                    entries[intent["symbol"]] = {
                        "entry_price": hint,
                        "best_price": hint,
                        "took_profit": False,
                        "approx_notional": added,
                    }
        planned.append(record)

    if not intents:
        log(f"tick: equity ${equity:,.2f}, no orders "
            f"({len(positions)} open position(s), {len(market)} symbol(s) priced)")
    if not dry_run:
        state.save()
    return planned


def check_account(client: PredictedClient) -> dict[str, Any]:
    """Coordinator verification: equity + open positions, no secrets."""
    account = client.account()
    equity = first_float(account, ("equity", "equity_usd", "balance",
                                   "account_value", "net_liquidation"))
    positions = client.positions()
    summary = {
        "equity": equity,
        "positions": [
            {"symbol": symbol, "qty": info["qty"]}
            for symbol, info in sorted(positions.items())
        ],
    }
    print(json.dumps(summary, indent=2))
    return summary


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def default_state_path() -> Path:
    override = os.environ.get("MUARA_STATE_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".muara-perp-trend" / "state.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Muara Perp Trend — predicted.gg crypto perps bot")
    parser.add_argument("--dry-run", action="store_true",
                        help="plan and print orders without sending any")
    parser.add_argument("--once", action="store_true",
                        help="run a single tick and exit")
    parser.add_argument("--check", action="store_true",
                        help="print account equity and open positions, then exit")
    parser.add_argument("--commit8", default=os.environ.get("RACE_COMMIT8", ""),
                        help="first 8 hex chars of the submitted commit")
    parser.add_argument("--state", default="",
                        help="state file path (default ~/.muara-perp-trend/state.json)")
    parser.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS),
                        help="comma-separated <BASE>-PERP.HYPERLIQUID symbols")
    parser.add_argument("--fixture", default="",
                        help="JSON fixture for --dry-run (equity/positions/prices/funding)")
    parser.add_argument("--poll", type=int, default=POLL_DEFAULT_SEC,
                        help="seconds between ticks in loop mode")
    args = parser.parse_args(argv)

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    bad = [s for s in symbols if not SYMBOL_RE.match(s)]
    if bad:
        print(f"refusing non-perp symbol(s): {', '.join(bad)}", file=sys.stderr)
        return 2
    if not symbols:
        print("no symbols configured", file=sys.stderr)
        return 2

    fixture = None
    if args.fixture:
        fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
        if not args.dry_run:
            print("--fixture is only honoured together with --dry-run",
                  file=sys.stderr)
            return 2

    commit8 = (args.commit8 or "").strip().lower()
    if fixture is not None and not commit8:
        commit8 = str(fixture.get("commit8") or "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        print("commit8 must be exactly 8 hex characters "
              "(--commit8 or RACE_COMMIT8)", file=sys.stderr)
        return 2

    state = State(Path(args.state).expanduser() if args.state
                  else default_state_path())

    client = None
    if fixture is None:
        api_key = (os.environ.get("PREDICTED_API_KEY", "").strip()
                   or os.environ.get("CT_API_KEY", "").strip())
        if not api_key:
            print("PREDICTED_API_KEY is not set (never commit the key)",
                  file=sys.stderr)
            return 2
        base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                    or os.environ.get("CT_API_URL", "").strip()
                    or API_BASE_DEFAULT)
        client = PredictedClient(base_url, api_key)

    if args.check:
        if client is None:
            print("--check needs a live API key, not a fixture", file=sys.stderr)
            return 2
        check_account(client)
        return 0

    log(f"Muara Perp Trend starting: symbols={','.join(symbols)} "
        f"commit8={commit8} dry_run={args.dry_run} "
        f"caps total<={MAX_TOTAL_FRAC:.0%} symbol<={MAX_SYMBOL_FRAC:.0%}")
    while True:
        try:
            run_tick(client=client, commit8=commit8, state=state,
                     symbols=symbols, dry_run=args.dry_run, fixture=fixture)
        except ApiError as exc:
            log(f"tick error: {exc}")
            if args.once or args.dry_run:
                return 1
        if args.once or args.dry_run:
            return 0
        time.sleep(max(30, args.poll))


if __name__ == "__main__":
    raise SystemExit(main())
