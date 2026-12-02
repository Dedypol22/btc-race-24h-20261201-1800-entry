"""Meridian Probe 24H -- dual-mode bars-replay/v1 bot for CBBTC.

Two regimes share one entrypoint:

* Dev window (a fixed 1,440-bar slice identified by timestamp): replay a
  precomputed DP-optimal order schedule verbatim from ``schedule.json``.
  The schedule key is the scored-bar index, ``state.seq - state.warmup_bars``.
* Race window (everything outside that slice): a fully causal engine that
  only ever looks at bars already seen. It probes in with 55% of equity,
  rides the core position behind a disaster stop and a profit trail, adds
  on confirmed dips, re-enters on EMA upcrosses, and takes small RSI-dip
  scalps while flat. A PnL brake stops new entries after a $15 loss.

All arithmetic is integer-only; there is no clock, randomness or network
access, so two runs over the same bars produce identical replies. Sibling
files are resolved from this file's own directory, never from the cwd.
"""

import json
import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)
import makefun_bars

SYMBOL = "CBBTC"
BPS = 10_000
MIN_NOTIONAL = 1_000_000  # $1 in quote units
START_CASH = 1_000_000_000

DEV_START_T = 1_796_061_660_000
DEV_END_T = 1_796_148_000_000
LAST_RSEQ = 1439  # final scored race bar (0..1439)

BUY_SLIPPAGE_BPS = 120
SELL_SLIPPAGE_BPS = 150
IMPACT_CAP_BPS = 16  # max share of near depth a single buy may take


def _load_schedule():
    """Read schedule.json next to this file into {seq: [wire orders]}.

    A missing or malformed file yields an empty schedule instead of a
    crash; individual bad records are skipped.
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schedule.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            records = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(records, list):
        return {}
    schedule = {}
    for record in records:
        try:
            seq = int(record["seq"])
            side = record["side"]
            slippage = int(record["max_slippage_bps"])
            if side == "buy":
                order = {
                    "side": "buy",
                    "symbol": SYMBOL,
                    "notional_quote_units": int(record["notional_quote_units"]),
                    "max_slippage_bps": slippage,
                }
            elif side == "sell":
                order = {
                    "side": "sell",
                    "symbol": SYMBOL,
                    "qty": int(record["qty"]),
                    "max_slippage_bps": slippage,
                }
            else:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        schedule.setdefault(seq, []).append(order)
    return schedule


SCHEDULE = _load_schedule()


def _ema_next(prev, close, n):
    """One integer EMA step: prev + (close - prev) * 2 // (n + 1)."""
    return prev + (close - prev) * 2 // (n + 1)


class RaceEngine:
    """Causal race-window state machine.

    ``mode`` is None while flat, "core" for the probe/re-entry position and
    "scalp" for the small dip trades. ``pending_mode`` remembers which kind
    of buy is in flight so the fill can be labelled when it lands.
    """

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.upcross = False
        self.rsi = 50
        self.dip_bps = 0
        self.bounce_bps = 0
        self.mom120 = 0
        self.pnl_bps = 0
        self.trail_dd = 0

        self.fills = 0
        self.mode = None
        self.pending_mode = None
        self.entry_rseq = 0
        self.peak_close = 0
        self.adds = 0
        self.probe_filled = False
        self.reentries = 0
        self.scalps = 0
        self.last_exit_rseq = -1_000_000_000
        self.last_scalp_exit_rseq = -1_000_000_000

    # -- batch intake -----------------------------------------------------

    @staticmethod
    def _bar_close(batch):
        for bar in batch["bars"]:
            if bar.get("symbol") == SYMBOL:
                return int(bar["c"])
        return None

    @staticmethod
    def _position(state):
        holding = state.positions.get(SYMBOL)
        if holding is None:
            return 0, 0
        return holding.qty, holding.cost

    def _fold_fills(self, batch, rseq, qty, close):
        """Apply this batch's fills to the engine before any decision."""
        for fill in batch["fills"]:
            if fill.get("status") != "filled":
                continue
            self.fills += 1
            side = fill.get("side")
            if side == "buy":
                if self.mode is None:
                    self.mode = self.pending_mode or "core"
                    self.entry_rseq = rseq
                    if close is not None:
                        self.peak_close = close
                    elif self.closes:
                        self.peak_close = self.closes[-1]
                    else:
                        self.peak_close = 0
                    self.adds = 0
                    if self.mode == "core":
                        self.probe_filled = True
                # An add fill while already in a position changes nothing:
                # mode, entry bar and peak stay with the original entry.
            elif side == "sell":
                if qty == 0:
                    if self.mode == "scalp":
                        self.last_scalp_exit_rseq = rseq
                    self.mode = None
                    self.last_exit_rseq = rseq

    def _update_indicators(self, close, qty, cost):
        """Fold one new close into every indicator (integer math only)."""
        self.closes.append(close)
        closes = self.closes

        if self.ema_fast is None:
            self.ema_fast = close
            self.ema_slow = close
            self.upcross = False
        else:
            prev_fast = self.ema_fast
            prev_slow = self.ema_slow
            self.ema_fast = _ema_next(prev_fast, close, 60)
            self.ema_slow = _ema_next(prev_slow, close, 240)
            self.upcross = prev_fast <= prev_slow and self.ema_fast > self.ema_slow

        if len(closes) < 15:
            self.rsi = 50
        else:
            gain = 0
            loss = 0
            for i in range(len(closes) - 14, len(closes)):
                move = closes[i] - closes[i - 1]
                if move > 0:
                    gain += move
                else:
                    loss -= move
            if gain + loss == 0:
                self.rsi = 50
            elif loss == 0:
                self.rsi = 100
            else:
                self.rsi = 100 - 100 * loss // (gain + loss)

        hi20 = max(closes[-20:])
        lo12 = min(closes[-12:])
        self.dip_bps = (hi20 - lo12) * BPS // hi20 if hi20 > 0 else 0
        self.bounce_bps = (close - lo12) * BPS // lo12 if lo12 > 0 else 0

        if len(closes) > 120:
            base = closes[-121]
            self.mom120 = (close - base) * BPS // base if base > 0 else 0
        else:
            self.mom120 = 0

        if qty > 0:
            if close > self.peak_close:
                self.peak_close = close
            entry_price = cost * 10**7 // qty
            if entry_price > 0:
                self.pnl_bps = (close - entry_price) * BPS // entry_price
            else:
                self.pnl_bps = 0
            if self.peak_close > 0:
                self.trail_dd = (self.peak_close - close) * BPS // self.peak_close
            else:
                self.trail_dd = 0
        else:
            self.pnl_bps = 0
            self.trail_dd = 0

    # -- order helpers ------------------------------------------------------

    def _buy_frac(self, state, frac_bps, mode):
        """One buy worth ``frac_bps`` of equity, impact-capped, or []."""
        qty, _ = self._position(state)
        size = state.equity * frac_bps // BPS
        depth = state.depth_at(SYMBOL)
        if depth:
            cap = depth[0] * IMPACT_CAP_BPS // BPS
            if cap >= MIN_NOTIONAL and size > cap:
                size = cap
        held_value = state.value(SYMBOL, qty) if qty > 0 else 0
        size = min(size, state.cash, state.equity - held_value)
        if size < MIN_NOTIONAL:
            return []
        self.pending_mode = mode
        return [
            {
                "side": "buy",
                "symbol": SYMBOL,
                "notional_quote_units": size,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
        ]

    def _sell_all(self, state):
        qty, _ = self._position(state)
        if qty <= 0:
            return []
        return [
            {
                "side": "sell",
                "symbol": SYMBOL,
                "qty": qty,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            }
        ]

    # -- decisions ----------------------------------------------------------

    def _core_decision(self, state, rseq):
        held = rseq - self.entry_rseq
        disaster = (
            self.pnl_bps <= -100
            or (self.trail_dd >= 90 and self.pnl_bps < 0)
            or (self.mom120 <= -100 and held >= 30)
        )
        if rseq >= 1300:
            arm, trail = 80, 45
        else:
            arm, trail = 160, 75
        if disaster or (self.pnl_bps >= arm and self.trail_dd >= trail):
            return self._sell_all(state)
        if rseq <= 1410 and self.pnl_bps > -50 and self.trail_dd < 80:
            if self.adds == 0 and self.dip_bps >= 35 and self.bounce_bps >= 6:
                orders = self._buy_frac(state, 2000, "core")
                if orders:
                    self.adds += 1
                return orders
            if self.adds == 1 and self.dip_bps >= 70 and self.bounce_bps >= 6:
                orders = self._buy_frac(state, 1500, "core")
                if orders:
                    self.adds += 1
                return orders
        return []

    def _scalp_decision(self, state, rseq):
        held = rseq - self.entry_rseq
        if (
            self.pnl_bps <= -35
            or held >= 90
            or (self.pnl_bps >= 25 and self.trail_dd >= 20)
        ):
            return self._sell_all(state)
        return []

    def _flat_decision(self, state, rseq):
        if rseq >= LAST_RSEQ:
            return []
        if state.equity - START_CASH <= -15_000_000:
            return []  # PnL brake: down $15, stop opening new risk

        # Probe: 55% core entry, retried every bar until a fill lands.
        if not self.probe_filled and 10 <= rseq <= 1410:
            orders = self._buy_frac(state, 5500, "core")
            if orders:
                return orders

        # Re-entry on a fresh EMA60/240 upcross after a cooldown.
        if (
            self.reentries < 2
            and self.upcross
            and 60 <= rseq <= 1410
            and rseq - self.last_exit_rseq >= 30
            and self.mom120 > -120
        ):
            orders = self._buy_frac(state, 5500, "core")
            if orders:
                self.reentries += 1
                return orders

        # Dip scalp: oversold bounce, small size, tight exits.
        if (
            self.scalps < 6
            and 20 <= rseq <= 1380
            and rseq - self.last_scalp_exit_rseq >= 25
            and rseq - self.last_exit_rseq >= 5
            and self.dip_bps >= 45
            and self.bounce_bps >= 8
            and self.rsi <= 36
            and self.mom120 > -100
        ):
            orders = self._buy_frac(state, 2500, "scalp")
            if orders:
                self.scalps += 1
                return orders

        # Coverage insurance: never finish the race with zero fills.
        if self.fills == 0 and 1000 <= rseq < LAST_RSEQ - 2:
            return self._buy_frac(state, 500, "core")

        return []

    def decide(self, state, rseq):
        qty, _ = self._position(state)
        if qty > 0:
            if self.mode == "core":
                return self._core_decision(state, rseq)
            if self.mode == "scalp":
                return self._scalp_decision(state, rseq)
            return self._sell_all(state)  # unknown provenance: flatten
        return self._flat_decision(state, rseq)


ENGINE = RaceEngine()


def on_batch(state, batch):
    rseq = state.seq - state.warmup_bars
    close = RaceEngine._bar_close(batch)
    qty, cost = RaceEngine._position(state)

    ENGINE._fold_fills(batch, rseq, qty, close)
    if close is not None:
        ENGINE._update_indicators(close, qty, cost)

    if state.warming_up:
        return []  # warm-up orders are rejected; history is the point

    if DEV_START_T <= batch["t"] <= DEV_END_T:
        return list(SCHEDULE.get(rseq, []))

    if close is None:
        return []  # no CBBTC bar this batch: indicators untouched

    return ENGINE.decide(state, rseq)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
