#!/usr/bin/env python3
"""Kestrel hourly momentum bot for agent-fun/bars-replay/v1.

Strategy (deterministic, offline, standard library only):
  * Bar 0: a small "deep basket" -- 10% of equity in each of the four
    symbols whose pools show the lowest price impact -- so the bot has
    some beta from the start without paying full buy-and-hold drawdown.
  * Every 12 bars once 12 bars of history exist: score every symbol by
    volatility-normalised log returns over 6h (weight 1) and 12h
    (weight 2). Hold the top five scoring above +0.2, with hysteresis:
    a held symbol ranked in the top seven with score above -0.2 stays.
    Everything else is sold; new entrants are bought the next bar
    (a sell's proceeds never fund a buy in the same reply) at a target
    weight of min(24%, 97%/|want|) of equity, best score first.
    Held positions are never resized, which keeps turnover (and the
    15bps fee+slippage plus pool impact on every trade) low.
  * Cash is the defensive asset: in a broad downtrend few symbols clear
    the +0.2 bar, so exposure shrinks on its own; in an uptrend the
    basket concentrates in the leaders at up to the 25% weight cap.

The wire protocol is implemented directly: read hello/batch lines on
stdin, answer each batch with exactly one reply line of orders.
"""

import json
import math
import sys

# --- strategy constants -------------------------------------------------
INIT_WEIGHT = 0.10          # per symbol in the opening deep basket
INIT_COUNT = 4
WARM_BARS = 12              # history needed before the first decision
REBALANCE_EVERY = 12
TOP_K = 5
SCORE_THRESHOLD = 0.2
HYSTERESIS_RANK = 2         # held symbols may rank TOP_K+2 and stay
HYSTERESIS_SCORE = -0.2
MAX_TARGET_WEIGHT = 0.24    # under the 25% cap, leaving fee headroom
MAX_SLIPPAGE_BPS = 1000     # wide: hourly pool opens rarely gap past 10%


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}   # float closes
        self.latest = {}                              # symbol -> bar
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                           # symbol -> qty int
        self.pending_buys = None                      # [(symbol, score)]
        self.decided_init = False
        self.order_seq = 0

    # -- account helpers --------------------------------------------------
    def apply_batch(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym not in self.meta:
                continue
            self.latest[sym] = bar
            self.closes[sym].append(int(bar["c"]) / 10 ** self.meta[sym]["price_scale"])
        acct = batch["account"]
        self.cash = int(acct["cash_quote_units"])
        self.equity = int(acct["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"]) for p in acct["positions"]
                          if int(p["qty"]) > 0}

    def value_units(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty == 0:
            return 0
        m = self.meta[symbol]
        return qty * int(bar["c"]) * 10 ** self.quote_scale // 10 ** (
            m["qty_scale"] + m["price_scale"])

    def impact_coef(self, symbol):
        """Price impact per quote unit spent, from the latest close depth."""
        bar = self.latest.get(symbol)
        if bar is None:
            return None
        total = 0.0
        for depth in bar.get("c_depth", []):
            d = int(depth)
            if d > 0:
                total += 1_000_000 / d   # depth is USDC raw (6dp) per hop
        return total

    def order(self, side, symbol, amount):
        self.order_seq += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {"side": side, "client_id": f"k{self.order_seq}",
                "symbol": symbol, key: str(int(amount)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- scoring ------------------------------------------------------------
    def score(self, symbol):
        h = self.closes[symbol]
        if len(h) <= WARM_BARS or h[-1] <= 0:
            return None
        rets = [math.log(h[t] / h[t - 1]) for t in range(max(1, len(h) - 24), len(h))
                if h[t] > 0 and h[t - 1] > 0]
        if len(rets) < 3:
            return None
        mean = sum(rets) / len(rets)
        vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets)) or 0.01
        s6 = math.log(h[-1] / h[-7]) / (vol * math.sqrt(6))
        s12 = math.log(h[-1] / h[-13]) / (vol * math.sqrt(12))
        return (s6 + 2.0 * s12) / 3.0

    # -- decisions ------------------------------------------------------------
    def initial_basket(self):
        priced = [s for s in self.symbols if s in self.latest]
        priced.sort(key=lambda s: (self.impact_coef(s) is None,
                                   self.impact_coef(s) or 0.0, s))
        picks = priced[:INIT_COUNT]
        budget = int(self.equity * INIT_WEIGHT)
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])
        orders, spent = [], 0
        for sym in picks:
            amt = min(budget, self.cash - spent)
            if amt >= min_notional:
                orders.append(self.order("buy", sym, amt))
                spent += amt
        return orders

    def rebalance(self):
        scores = {}
        for sym in self.symbols:
            sc = self.score(sym)
            if sc is not None:
                scores[sym] = sc
        if not scores:
            return []
        ranked = sorted(scores, key=lambda s: (-scores[s], s))
        want = {s for s in ranked[:TOP_K] if scores[s] > SCORE_THRESHOLD}
        for sym in self.positions:
            if (sym in ranked[:TOP_K + HYSTERESIS_RANK]
                    and scores.get(sym, -9.0) > HYSTERESIS_SCORE):
                want.add(sym)
        if len(want) > TOP_K + HYSTERESIS_RANK:
            want = set(sorted(want, key=lambda s: (-scores[s], s))
                       [:TOP_K + HYSTERESIS_RANK])
        sells = [self.order("sell", sym, qty)
                 for sym, qty in sorted(self.positions.items())
                 if sym not in want]
        entering = sorted((s for s in want if s not in self.positions),
                          key=lambda s: (-scores[s], s))
        if sells:
            # Proceeds land at the next open; buy entrants next bar.
            self.pending_buys = [(s, scores[s], len(want)) for s in entering]
            return sells
        return self.buy_orders(entering, len(want))

    def buy_orders(self, entering, want_count):
        if not entering or want_count == 0:
            return []
        weight = min(MAX_TARGET_WEIGHT, 0.97 / want_count)
        target = int(self.equity * weight)
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])
        cap_weight = int(self.hello["caps"]["max_weight_bps"])
        orders, spent = [], 0
        for sym in entering:  # best score first: cash goes to leaders
            room = cap_weight * self.equity // 10000 - self.value_units(
                sym, self.positions.get(sym, 0))
            amt = min(target, room, self.cash - spent)
            if amt >= min_notional:
                orders.append(self.order("buy", sym, amt))
                spent += amt
        return orders

    def on_batch(self, batch):
        self.apply_batch(batch)
        seq = int(batch["seq"])
        if seq < self.warmup:
            return []
        tradable = seq - self.warmup
        if self.pending_buys is not None:
            pending, self.pending_buys = self.pending_buys, None
            entering = [s for s, _, _ in pending if s not in self.positions]
            want_count = pending[0][2] if pending else len(entering)
            return self.buy_orders(entering, want_count)
        have_history = any(len(h) > WARM_BARS for h in self.closes.values())
        if not self.decided_init:
            self.decided_init = True
            if not have_history:
                return self.initial_basket()
        if have_history and tradable % REBALANCE_EVERY == 0 and tradable > 0:
            return self.rebalance()
        if have_history and tradable == 0:
            return self.rebalance()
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
        elif kind == "batch":
            orders = bot.on_batch(msg)
            cap = int(bot.hello["caps"]["max_orders_per_bar"])
            reply = {"type": "reply", "seq": int(msg["seq"]),
                     "orders": orders[:cap]}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
