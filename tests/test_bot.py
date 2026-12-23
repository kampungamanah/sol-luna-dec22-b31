"""Protocol smoke tests: drive main.py over stdin/stdout like the harness."""

import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYMBOLS = ["SOL", "WETH", "RAY"]


def run_bot(closes):
    """closes: dict symbol -> list of close prices (USDC floats)."""
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "main.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    hello = {
        "type": "hello", "protocol": "agent-fun/bars-replay/v1", "seed": "7",
        "symbols": [
            {"symbol": s, "mint": "So11111111111111111111111111111111111111112",
             "price_scale": 6, "qty_scale": 6} for s in SYMBOLS
        ],
        "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": "10000000000"},
        "bar_interval": "1h", "first_close_ms": 0,
        "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                 "max_weight_bps": 2500, "shorts": False, "leverage": False},
        "fees": {"fee_bps": 10, "slippage_bps": 5,
                 "min_notional_quote_units": "1000000"},
        "latency_bars": 1,
    }
    proc.stdin.write(json.dumps(hello) + "\n")
    replies = []
    n = len(next(iter(closes.values())))
    for i in range(n):
        bars = []
        for s in SYMBOLS:
            c = str(int(closes[s][i] * 1_000_000))
            bars.append({"symbol": s, "t": i * 3600000, "o": c, "h": c,
                         "l": c, "c": c, "v": None,
                         "o_depth": ["1000000000000"], "c_depth": ["1000000000000"]})
        batch = {"type": "batch", "seq": i, "t": i * 3600000, "bars": bars,
                 "fills": [],
                 "account": {"cash_quote_units": "10000000000", "positions": [],
                             "equity_quote_units": "10000000000"}}
        proc.stdin.write(json.dumps(batch) + "\n")
        proc.stdin.flush()
        replies.append(json.loads(proc.stdout.readline()))
    proc.stdin.write(json.dumps({
        "type": "done", "seq": n, "reason": "end_of_data",
        "account": {"cash_quote_units": "10000000000", "positions": [],
                    "equity_quote_units": "10000000000"}}) + "\n")
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0
    return replies


def test_replies_echo_seq_and_are_deterministic():
    closes = {s: [100.0 * (1.004 ** i) for i in range(30)] for s in SYMBOLS}
    first = run_bot(closes)
    second = run_bot(closes)
    assert first == second
    assert [r["seq"] for r in first] == list(range(30))
    assert all(r["type"] == "reply" for r in first)


def test_uptrend_eventually_buys_within_weight_cap():
    closes = {s: [100.0 * (1.006 ** i) for i in range(30)] for s in SYMBOLS}
    replies = run_bot(closes)
    buys = [o for r in replies for o in r["orders"] if o["side"] == "buy"]
    assert buys, "a steady uptrend should produce at least one buy"
    for order in buys:
        assert int(order["notional_quote_units"]) <= 0.25 * 10_000_000_000
        assert order["symbol"] in SYMBOLS


def test_flat_market_stays_quiet_early():
    closes = {s: [100.0] * 12 for s in SYMBOLS}
    replies = run_bot(closes)
    assert all(r["orders"] == [] for r in replies)
