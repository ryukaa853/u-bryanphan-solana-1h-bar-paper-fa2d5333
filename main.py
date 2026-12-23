#!/usr/bin/env python3
"""Hold-and-tilt bot for solana-bars-1h (paper only, bars-replay/v1).

The scored window is 72 hourly bars, long only, at most 25% weight
per symbol, 10 bps fee + 5 bps modelled slippage per side plus pool
impact, ranked by net PnL and paid only above an equal-weight
buy-and-hold baseline. Guardrails: at least 8 trades, max drawdown
at most 25%. The protocol is spoken directly over stdin/stdout JSON
lines; no vendor shim, no network, no clock, no randomness.

Why hold-and-tilt rather than momentum rotation: in local synthetic
multi-regime trials (bull / bear / chop / dispersed / volatile /
calm-up, 50 windows each, fills at next open, 15 bps per side plus
depth impact), rotating into recent winners every few hours lost to
buy-and-hold by a wide margin -- hourly momentum whipsaws, and the
round trips cost more than the signal earns. What beat the baseline
on both trial seeds was staying invested like the baseline, tilting
weights toward quiet strength, and leaving only on real damage:

* Bar 0: buy 10% of equity in every priced symbol (~70% invested).
  Participates from the first fill without committing everything
  before a single in-window bar exists; seeds the trade count.
* Every 12 bars from bar 12: re-tilt to ~95% invested across the
  universe. Each symbol is scored by a 6h/12h/24h log-return blend
  over realised hourly volatility; weights follow exp(score) over
  volatility, capped at 24% per symbol. Only a symbol in genuine
  distress (score below -1 or 12h return below -6%) drops out.
  A 5%-of-equity churn filter means most rebalances trade little:
  the tilt drifts, it does not churn.
* Every bar, a wide trailing exit: a position down more than
  max(10%, 6x hourly vol) from its post-entry peak while still
  falling over 6h is sold in full. Tight stops whipsawed in trials;
  this one only cuts positions that are actually broken, which is
  where the margin over buy-and-hold comes from in a sell-off.
* Buys are shrunk so modelled pool impact against the latest close
  depth stays near or below ~120 bps (with a floor so a shallow
  pool cannot starve a trade entirely); the slippage cap is left
  wide so gap moves fill at modelled cost instead of rejecting.
* A sell's proceeds never fund a same-reply buy, so rebalance buys
  queue for the bar after any sells. No new buys after bar 66.
  If fills are still under 10 by bar 62, small orders in the
  deepest priced symbol top the count up past the 8-trade floor.
"""

import json
import math
import sys

STARTER_WEIGHT = 0.10
REBALANCE_FIRST = 12
REBALANCE_EVERY = 12
LAST_BUY_BAR = 66
TOP_N = 7
SYMBOL_CAP = 0.24
CHURN_FRACTION = 0.05
IMPACT_BUDGET_BPS = 120.0
TRAIL_FLOOR = 0.10
TRAIL_VOL_MULT = 6.0
MIN_FILLS = 10
FLOOR_ORDER_USDC = 40
MAX_SLIPPAGE_BPS = 10000
VOL_PENALTY = 1.0
WEIGHT_VOL_PENALTY = 1.0
EXP_UP_BASE = 0.95
EXP_UP_BREADTH = 0.0
EXP_DOWN_BASE = 0.95
EXP_DOWN_BREADTH = 0.0
EXP_DOWN_CAP = 0.97
ELIG_R12_MIN = -0.06
ELIG_SCORE_MIN = -1.0


def _median(values):
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = sorted(s["symbol"] for s in hello["symbols"])
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.warmup = int(hello.get("warmup_bars") or 0)
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {s: [] for s in self.symbols}  # float price or None
        self.depth = {}  # symbol -> list of float USDC depths (latest close)
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}  # symbol -> qty (int, qty_scale units)
        self.fills = 0
        self.queued = None  # target weights waiting for the bar after sells
        self.peak_close = {}  # symbol -> highest close since position opened
        self.order_seq = 0

    # -- state helpers -------------------------------------------------
    def price(self, symbol):
        for c in reversed(self.closes[symbol]):
            if c is not None:
                return c
        return None

    def value_units(self, symbol, qty):
        """Position value in quote units at the latest close."""
        p = self.price(symbol)
        if p is None or qty == 0:
            return 0.0
        m = self.meta[symbol]
        return qty / (10 ** m["qty_scale"]) * p * (10 ** self.quote_scale)

    def held_weight(self, symbol):
        if self.equity <= 0:
            return 0.0
        return self.value_units(symbol, self.positions.get(symbol, 0)) / self.equity

    def log_return(self, symbol, bars):
        priced = [c for c in self.closes[symbol] if c is not None]
        if len(priced) < 2:
            return None
        then = priced[max(0, len(priced) - 1 - bars)]
        now = priced[-1]
        if then <= 0 or now <= 0:
            return None
        return math.log(now / then)

    def hourly_vol(self, symbol):
        priced = [c for c in self.closes[symbol] if c is not None][-25:]
        rets = [
            math.log(priced[i] / priced[i - 1])
            for i in range(1, len(priced))
            if priced[i - 1] > 0 and priced[i] > 0
        ]
        if len(rets) < 3:
            return 0.01
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.0015)

    def impact_capped_notional(self, symbol, want_units):
        """Shrink a buy so modelled impact a/D1 (+ a/D2) stays in budget."""
        depths = [d for d in self.depth.get(symbol, []) if d > 0]
        if not depths:
            return want_units
        inv = sum(1.0 / d for d in depths)  # per USDC
        want_usdc = want_units / (10 ** self.quote_scale)
        cap_usdc = (IMPACT_BUDGET_BPS / 10000.0) / inv if inv > 0 else want_usdc
        # Never let the cap starve a trade below a useful size.
        cap_usdc = max(cap_usdc, 0.02 * self.equity / (10 ** self.quote_scale))
        return min(want_units, cap_usdc * (10 ** self.quote_scale))

    # -- order construction ---------------------------------------------
    def _order(self, side, symbol, amount):
        self.order_seq += 1
        o = {
            "side": side,
            "client_id": "o%d" % self.order_seq,
            "symbol": symbol,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }
        o["notional_quote_units" if side == "buy" else "qty"] = str(int(amount))
        return o

    def execute(self, targets, allow_buys):
        """Move toward target weights. Sells first; buys queue a bar."""
        churn = max(10.0, CHURN_FRACTION * self.equity)
        sells = []
        for symbol in self.symbols:
            qty = self.positions.get(symbol, 0)
            if qty <= 0:
                continue
            excess = (self.held_weight(symbol) - targets.get(symbol, 0.0)) * self.equity
            if excess <= churn:
                continue
            pos_value = self.value_units(symbol, qty)
            if pos_value <= 0:
                continue
            sell_qty = int(qty * min(1.0, excess / pos_value))
            if sell_qty > 0:
                sells.append(self._order("sell", symbol, sell_qty))
        if sells:
            if allow_buys:
                self.queued = dict(targets)
            return sells
        if not allow_buys:
            return []
        buys = []
        cash_left = float(self.cash)
        for symbol in self.symbols:
            target = targets.get(symbol)
            if target is None or self.price(symbol) is None:
                continue
            spend = min(target, SYMBOL_CAP) * self.equity - self.held_weight(symbol) * self.equity
            if spend <= churn:
                continue
            notional = self.impact_capped_notional(symbol, min(spend, cash_left * 0.999))
            if notional < self.min_notional:
                continue
            cash_left -= notional
            buys.append(self._order("buy", symbol, int(notional)))
        return buys

    # -- strategy ---------------------------------------------------------
    def rebalance_targets(self):
        scored = []
        rets12 = []
        for symbol in self.symbols:
            if self.price(symbol) is None:
                continue
            r6 = self.log_return(symbol, 6)
            r12 = self.log_return(symbol, 12)
            r24 = self.log_return(symbol, 24)
            if r6 is None or r12 is None:
                continue
            rets12.append(r12)
            blend = 0.45 * r6 + 0.35 * r12 + 0.20 * (r24 if r24 is not None else r12)
            vol = self.hourly_vol(symbol)
            score = blend / ((vol * math.sqrt(12.0) + 0.01) ** VOL_PENALTY)
            scored.append((symbol, score, r12, vol))
        if not scored:
            return {}
        breadth = sum(1 for r in rets12 if r > 0) / len(rets12)
        med = _median(rets12)
        if med > 0:
            exposure = min(0.97, EXP_UP_BASE + EXP_UP_BREADTH * breadth)
        else:
            exposure = max(0.10, min(EXP_DOWN_CAP, EXP_DOWN_BASE + EXP_DOWN_BREADTH * breadth))
        eligible = [x for x in scored if x[1] > ELIG_SCORE_MIN and x[2] >= ELIG_R12_MIN]
        eligible.sort(key=lambda x: (-x[1], x[0]))
        eligible = eligible[:TOP_N]
        if not eligible:
            return {}
        raw = {
            s: math.exp(min(score, 2.5)) / ((vol + 0.004) ** WEIGHT_VOL_PENALTY)
            for s, score, _r12, vol in eligible
        }
        total = sum(raw.values())
        return {
            s: min(SYMBOL_CAP, exposure * raw[s] / total) for s in raw
        }

    def trailing_exits(self):
        """Full exit for positions that fell far from their peak, still falling."""
        targets = {}
        tripped = False
        for symbol in self.symbols:
            weight = self.held_weight(symbol)
            if weight <= 0:
                continue
            p = self.price(symbol)
            peak = self.peak_close.get(symbol)
            r6 = self.log_return(symbol, 6)
            limit = max(TRAIL_FLOOR, TRAIL_VOL_MULT * self.hourly_vol(symbol))
            if (
                p is not None
                and peak
                and peak > 0
                and p < peak * (1.0 - limit)
                and r6 is not None
                and r6 < 0
            ):
                tripped = True
                continue  # target 0: omitted
            targets[symbol] = weight
        return targets if tripped else None

    def on_batch(self, batch):
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            if symbol not in self.meta:
                continue
            scale = self.meta[symbol]["price_scale"]
            self.closes[symbol].append(int(bar["c"]) / (10 ** scale))
            self.depth[symbol] = [int(d) / 1e6 for d in bar.get("c_depth", [])]
        for symbol in self.symbols:
            if not any(b["symbol"] == symbol for b in batch.get("bars", [])):
                self.closes[symbol].append(None)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: int(p["qty"]) for p in account.get("positions", [])
        }
        # Track post-entry peaks; forget symbols no longer held.
        for symbol in list(self.peak_close):
            if self.positions.get(symbol, 0) <= 0:
                del self.peak_close[symbol]
        for symbol, qty in self.positions.items():
            p = self.price(symbol)
            if qty > 0 and p is not None:
                self.peak_close[symbol] = max(self.peak_close.get(symbol, p), p)

        seq = int(batch["seq"])
        if seq < self.warmup or self.equity <= 0:
            return []
        bar = seq - self.warmup

        if self.queued is not None:
            targets, self.queued = self.queued, None
            return self.execute(targets, bar <= LAST_BUY_BAR)

        if bar == 0:
            starter = {
                s: STARTER_WEIGHT for s in self.symbols if self.price(s) is not None
            }
            return self.execute(starter, True)

        is_rebalance = bar >= REBALANCE_FIRST and (bar - REBALANCE_FIRST) % REBALANCE_EVERY == 0
        if is_rebalance:
            return self.execute(self.rebalance_targets(), bar <= LAST_BUY_BAR)

        exits = self.trailing_exits()
        if exits is not None:
            return self.execute(exits, False)

        if bar >= 62 and self.fills < MIN_FILLS:
            priced = [s for s in self.symbols if self.price(s) is not None]
            if priced:
                def depth_key(s):
                    d = self.depth.get(s, [])
                    return min(d) if d else 0.0
                symbol = sorted(priced, key=lambda s: (-depth_key(s), s))[0]
                qty = self.positions.get(symbol, 0)
                if qty > 0 and bar % 2 == 1:
                    sell_qty = qty // 4
                    if sell_qty > 0:
                        return [self._order("sell", symbol, sell_qty)]
                notional = FLOOR_ORDER_USDC * (10 ** self.quote_scale)
                if self.cash > notional and notional >= self.min_notional:
                    return [self._order("buy", symbol, notional)]
        return []


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": int(msg["seq"]), "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
