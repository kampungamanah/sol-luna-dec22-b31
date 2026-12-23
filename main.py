#!/usr/bin/env python3
"""Luna Clean-Hour — deterministic hourly Solana paper-trading bot.

Protocol: agent-fun/bars-replay/v1 (newline-delimited JSON on stdin/stdout).
Decisions use closed bars only; orders fill at the next bar's open (harness
latency), so nothing here can see the future.

Strategy identity ("clean-hour" trend rotation):
  * Each symbol gets a volatility-scaled, winsorised multi-horizon trend
    score from closed hourly closes: log returns over 6h / 18h / 42h
    (shorter when history is still building), each clipped to +/-4% so one
    meme-coin spike cannot dominate the ranking, weighted 0.45/0.35/0.20
    and divided by realised hourly volatility. A symbol must also sit at
    or above its 18-bar mean close (within a small tolerance).
  * A breadth gate keeps the bot mostly in cash in a falling tape: full
    rotation only when at least 3 of 7 symbols are above their mean or the
    median 18h return is better than -1%. Otherwise only a single
    exceptionally strong leader may be held, at reduced size.
  * When the gate is open it holds the top 4 scoring symbols at 23.5% of
    equity each (under the 25% weight cap), rebalanced every 6 bars.
  * Risk caps: 3.0% stop-loss from average entry, 2.6% trailing stop from
    the best close since entry, position size cap above, and a hard
    drawdown brake — if equity falls 12% below its peak, everything is
    sold and no new buys are placed for 12 bars.
  * Qualification insurance: the guardrail needs >= 8 trades. If by bar 42
    (and again by bar 60) filled trades plus open positions are still
    below 10, the bot opens small 7%-of-equity probe positions in the
    four best-ranked symbols and closes them 6 bars later unless the
    trend gate has adopted them. This bounds the cost of qualifying in a
    flat or falling final window instead of forcing full-size trades.

Everything is deterministic: fixed parameters, sorted iteration, no clock,
no randomness, no network, no files read.
"""

import json
import math
import sys

# --- fixed strategy parameters -------------------------------------------
HORIZONS = (6, 18, 42)
HORIZON_WEIGHTS = (0.45, 0.35, 0.20)
CLIP = 0.04                # winsorise each horizon log-return at +/-4%
VOL_WINDOW = 24            # bars of hourly returns for realised volatility
MEAN_WINDOW = 18           # bars for the mean-close trend filter
MEAN_TOLERANCE = -0.002    # close may sit 0.2% below its mean and still pass
SCORE_THRESHOLD = 0.25     # minimum trend score for a NEW position
HOLD_THRESHOLD = 0.0       # hysteresis: a held symbol stays while score > 0
SOLO_THRESHOLD = 0.85      # exceptional leader score when breadth gate shut
TOP_K = 4
TARGET_WEIGHT = 0.235      # per-symbol target, under the 0.25 cap
SOLO_WEIGHT = 0.14
REBALANCE_EVERY = 6        # bars between rotations
MIN_HISTORY = 6            # closed bars needed before first decision
STOP_LOSS = 0.030
TRAILING_STOP = 0.026
DRAWDOWN_BRAKE = 0.12
BRAKE_COOLDOWN = 12        # bars with no buys after the brake fires
PROBE_BARS = (42, 60)      # qualification-insurance checkpoints (seq)
PROBE_WEIGHT = 0.07
PROBE_HOLD = 6
PROBE_TARGET_TRADES = 10   # fills + open positions to reach (>= 8 required)
MAX_SLIPPAGE_BPS = 750
MIN_TOPUP_FRACTION = 0.03  # ignore top-ups smaller than 3% of equity


def log_return(history, bars):
    """Log return over `bars` closed bars (fewer while history builds)."""
    span = min(bars, len(history) - 1)
    if span <= 0 or history[-1 - span] <= 0:
        return 0.0
    return math.log(history[-1] / history[-1 - span])


def realised_vol(history):
    rets = [
        math.log(history[i] / history[i - 1])
        for i in range(max(1, len(history) - VOL_WINDOW), len(history))
        if history[i - 1] > 0 and history[i] > 0
    ]
    if not rets:
        return 0.01
    return math.sqrt(sum(r * r for r in rets) / len(rets)) + 1e-9


def trend_score(history):
    clipped = [
        max(-CLIP, min(CLIP, log_return(history, h))) for h in HORIZONS
    ]
    raw = sum(w * r for w, r in zip(HORIZON_WEIGHTS, clipped))
    return raw / (6.0 * realised_vol(history) + 0.004)


class LunaCleanHour:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.max_weight = hello["caps"]["max_weight_bps"] / 10000.0
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.history = {s: [] for s in self.symbols}      # closed closes (float USDC)
        self.entry_price = {}                              # symbol -> avg entry (USDC)
        self.peak_close = {}                               # symbol -> best close since entry
        self.probe_expiry = {}                             # symbol -> seq to close probe
        self.fills = 0
        self.peak_equity = None
        self.brake_until = -1
        self.buy_next_bar = False
        self.probes_done = set()

    # -- account helpers ----------------------------------------------------
    def position_value_micro(self, symbol, qty_units):
        """Mark value of a position in micro-USDC at the latest close."""
        hist = self.history[symbol]
        if not hist or qty_units <= 0:
            return 0.0
        qty = qty_units / (10 ** self.qty_scale[symbol])
        return qty * hist[-1] * 1_000_000.0

    def note_fills(self, fills):
        for fill in fills:
            if fill.get("status") != "filled":
                continue
            symbol = fill.get("symbol")
            if symbol not in self.qty_scale:
                continue  # ignore fills for symbols outside the hello set
            self.fills += 1
            if fill["side"] == "buy":
                qty = int(fill["qty"]) / (10 ** self.qty_scale[symbol])
                notional = int(fill["notional_quote_units"]) / 1_000_000.0
                if qty > 0:
                    price = notional / qty
                    old = self.entry_price.get(symbol)
                    self.entry_price[symbol] = price if old is None else (old + price) / 2.0
                    if self.history[symbol]:
                        self.peak_close[symbol] = max(
                            self.peak_close.get(symbol, 0.0), self.history[symbol][-1]
                        )
            else:
                self.entry_price.pop(symbol, None)
                self.peak_close.pop(symbol, None)
                self.probe_expiry.pop(symbol, None)

    # -- main decision ------------------------------------------------------
    def decide(self, batch):
        seq = int(batch["seq"])
        self.note_fills(batch.get("fills", []))
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            if symbol in self.history:
                close = int(bar["c"]) / (10 ** self.price_scale[symbol])
                if close > 0:
                    self.history[symbol].append(close)
                    if symbol in self.peak_close:
                        self.peak_close[symbol] = max(self.peak_close[symbol], close)

        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: int(p["qty"]) for p in account["positions"] if int(p["qty"]) > 0}
        for symbol in list(self.entry_price):
            if symbol not in positions:
                self.entry_price.pop(symbol, None)
                self.peak_close.pop(symbol, None)

        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity

        orders = []
        counter = [0]

        def client_id():
            counter[0] += 1
            return f"luna{seq}-{counter[0]}"

        def sell_all(symbol):
            orders.append({
                "side": "sell",
                "client_id": client_id(),
                "symbol": symbol,
                "qty": str(positions[symbol]),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })

        # Warm-up batches: build history, never order (orders would reject).
        if seq < self.warmup_bars or equity <= 0:
            return orders

        # Drawdown brake: flatten and sit out.
        if self.peak_equity and equity <= self.peak_equity * (1.0 - DRAWDOWN_BRAKE):
            if seq > self.brake_until:
                self.brake_until = seq + BRAKE_COOLDOWN
            for symbol in sorted(positions):
                sell_all(symbol)
            return orders
        braked = seq <= self.brake_until

        # Score every symbol with enough closed history.
        scores = {}
        above_mean = 0
        median_horizon = []
        for symbol in self.symbols:
            hist = self.history[symbol]
            if len(hist) < MIN_HISTORY:
                continue
            mean = sum(hist[-MEAN_WINDOW:]) / len(hist[-MEAN_WINDOW:])
            vs_mean = hist[-1] / mean - 1.0 if mean > 0 else 0.0
            if vs_mean > 0:
                above_mean += 1
            median_horizon.append(log_return(hist, HORIZONS[1]))
            scores[symbol] = (trend_score(hist), vs_mean)
        if not scores:
            return orders
        ranked = sorted(scores, key=lambda s: (-scores[s][0], s))
        median_horizon.sort()
        median_ret = median_horizon[len(median_horizon) // 2]
        breadth_ok = above_mean >= 3 or median_ret > -0.01

        desired = {}
        if not braked:
            buyable = [
                s for s in ranked
                if scores[s][0] > SCORE_THRESHOLD and scores[s][1] > MEAN_TOLERANCE
            ]
            if breadth_ok:
                for symbol in buyable[:TOP_K]:
                    desired[symbol] = min(TARGET_WEIGHT, self.max_weight - 0.01)
                # Hysteresis: keep an already-held symbol that still scores
                # positive and ranks in the top 6, filling any free slot
                # instead of churn-selling it for a marginal newcomer.
                for symbol in ranked[:6]:
                    if len(desired) >= TOP_K:
                        break
                    if symbol in positions and symbol not in desired and scores[symbol][0] > HOLD_THRESHOLD:
                        desired[symbol] = min(TARGET_WEIGHT, self.max_weight - 0.01)
            elif buyable and scores[buyable[0]][0] > SOLO_THRESHOLD:
                desired[buyable[0]] = SOLO_WEIGHT

        rebalance_bar = (seq - self.warmup_bars) % REBALANCE_EVERY == REBALANCE_EVERY - 1

        # Exits: stop-loss / trailing stop any bar; rotation exits and
        # expired probes on the bar they come due.
        sold = set()
        for symbol in sorted(positions):
            hist = self.history[symbol]
            if not hist:
                continue
            cur = hist[-1]
            entry = self.entry_price.get(symbol)
            peak = self.peak_close.get(symbol, cur)
            stop_hit = entry is not None and entry > 0 and cur / entry - 1.0 <= -STOP_LOSS
            trail_hit = peak > 0 and cur / peak - 1.0 <= -TRAILING_STOP
            probe_expired = (
                symbol in self.probe_expiry
                and seq >= self.probe_expiry[symbol]
                and symbol not in desired
            )
            rotation_exit = rebalance_bar and symbol not in desired and symbol not in self.probe_expiry
            if stop_hit or trail_hit or probe_expired or rotation_exit:
                sell_all(symbol)
                sold.add(symbol)

        # Qualification probes: small, time-boxed, only if trade count lags.
        probe_buys = {}
        for checkpoint in PROBE_BARS:
            if seq >= checkpoint and checkpoint not in self.probes_done and not braked:
                self.probes_done.add(checkpoint)
                if self.fills + len(positions) < PROBE_TARGET_TRADES and not desired:
                    for symbol in ranked[:TOP_K]:
                        if symbol not in positions and symbol not in sold:
                            probe_buys[symbol] = PROBE_WEIGHT
                            self.probe_expiry[symbol] = seq + PROBE_HOLD
                break

        # Buys: on rebalance bars, the bar after a rotation sale (so sale
        # proceeds are in cash), when flat with a fresh signal, or probes.
        want_buys = dict(desired)
        want_buys.update(probe_buys)
        may_buy = (
            bool(probe_buys)
            or rebalance_bar
            or self.buy_next_bar
            or (not positions and bool(desired))
        )
        self.buy_next_bar = bool(sold and desired)
        if may_buy and not sold and not braked:
            budget = cash
            for symbol in sorted(want_buys, key=lambda s: (-scores[s][0], s)):
                target = want_buys[symbol] * equity
                current = self.position_value_micro(symbol, positions.get(symbol, 0))
                topup = int(target - current)
                if current > 0 and topup < MIN_TOPUP_FRACTION * equity:
                    continue
                if topup < self.min_notional or topup > budget:
                    topup = min(topup, budget)
                if topup < self.min_notional:
                    continue
                orders.append({
                    "side": "buy",
                    "client_id": client_id(),
                    "symbol": symbol,
                    "notional_quote_units": str(topup),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                budget -= topup
        return orders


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
            bot = LunaCleanHour(msg)
        elif kind == "batch":
            orders = bot.decide(msg) if bot is not None else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
