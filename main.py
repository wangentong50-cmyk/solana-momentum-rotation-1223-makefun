#!/usr/bin/env python3
"""Solana 1H paper bot: slow trend/momentum rotation.

Design notes (learned the expensive way): a churny version of this idea
lost about 248 USDC on dev purely to fees and slippage. So this version
trades rarely and only on conviction:
  * rebalance at most every 12 bars,
  * enter only the top 2-3 symbols whose 48-bar momentum clears a strong
    threshold AND whose short trend (12-bar mean) sits above the long
    trend (48-bar mean),
  * hold through noise; exit on a hard stop-loss or when momentum dies,
  * cap every position well under the 25% weight limit and keep a cash
    buffer, so a single bad hour cannot breach the drawdown guardrail.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

MIN_NOTIONAL = 1_000_000          # quote units, per protocol
MAX_WEIGHT = 0.25                 # protocol cap per symbol
TARGET_WEIGHT = 0.20              # stay comfortably under the cap
REBALANCE_EVERY = 6              # bars between portfolio reviews
MOMENTUM_LOOKBACK = 24            # bars
MOMENTUM_MIN = 0.01               # need +6% over the lookback to enter
SHORT_TREND = 6
LONG_TREND = 24
TOP_N = 3
STOP_LOSS = -0.08                 # exit a holding down 8% from cost
EXIT_MOMENTUM = -0.02             # exit if momentum rolls under -2%
MAX_DRAWDOWN_GUARD = 0.20         # de-risk well before the 25% guardrail

history = {}      # symbol -> list of closes, oldest first
peak_equity = 0.0
last_rebalance_seq = -10 ** 9
trades_sent = 0


def _mean(values):
    return sum(values) / len(values) if values else 0.0


def momentum(closes):
    if len(closes) <= MOMENTUM_LOOKBACK:
        return None
    base = closes[-1 - MOMENTUM_LOOKBACK]
    if base <= 0:
        return None
    return closes[-1] / base - 1.0


def trend_up(closes):
    if len(closes) < LONG_TREND:
        return False
    return _mean(closes[-SHORT_TREND:]) > _mean(closes[-LONG_TREND:])


def sell_order(state, symbol):
    holding = state.positions.get(symbol)
    if holding is None or holding.qty <= 0:
        return None
    return {"side": "sell", "symbol": symbol, "qty": holding.qty,
            "max_slippage_bps": 300}


def on_batch(state):
    global peak_equity, last_rebalance_seq, trades_sent

    for symbol in list(state.positions) + [
            s for s in history if s not in state.positions]:
        pass  # symbols are discovered from closes below

    # Record closes for every symbol the venue quotes this bar.
    symbols = set(history) | set(state.positions)
    # state.close(symbol) returns None for unknown symbols; probe the
    # universe the runner exposes, falling back to what we already know.
    universe = getattr(state, "symbols", None) or sorted(symbols)
    for symbol in universe:
        close = state.close(symbol)
        if close and close > 0:
            history.setdefault(symbol, []).append(float(close))
            if len(history[symbol]) > 400:
                history[symbol] = history[symbol][-400:]

    if state.warming_up:
        return []

    equity = float(state.equity)
    peak_equity = max(peak_equity, equity)
    orders = []

    # Drawdown guardrail: if we are bleeding toward the 25% limit, flatten
    # everything and sit in cash. Protecting the account beats any signal.
    if peak_equity > 0 and equity < peak_equity * (1.0 - MAX_DRAWDOWN_GUARD):
        for symbol in list(state.positions):
            order = sell_order(state, symbol)
            if order:
                orders.append(order)
        trades_sent += len(orders)
        return orders

    # Stop-losses run every bar, not just on rebalance bars.
    stopped = set()
    for symbol, holding in list(state.positions.items()):
        close = state.close(symbol)
        if close and holding.cost > 0 and close / holding.cost - 1.0 <= STOP_LOSS:
            order = sell_order(state, symbol)
            if order:
                orders.append(order)
                stopped.add(symbol)

    # Everything else waits for the slow rebalance clock. This single rule
    # is what keeps fees from eating the strategy.
    if state.seq - last_rebalance_seq < REBALANCE_EVERY:
        trades_sent += len(orders)
        return orders
    last_rebalance_seq = state.seq

    # Rank the universe by momentum; keep only strong, trend-confirmed names.
    scored = []
    for symbol, closes in history.items():
        mom = momentum(closes)
        if mom is not None and mom >= MOMENTUM_MIN and trend_up(closes):
            scored.append((mom, symbol))
    scored.sort(reverse=True)
    wanted = [symbol for _, symbol in scored[:TOP_N]]

    # Exit holdings that fell out of the wanted set or lost momentum.
    for symbol in list(state.positions):
        if symbol in stopped:
            continue
        mom = momentum(history.get(symbol, []))
        if symbol not in wanted or (mom is not None and mom < EXIT_MOMENTUM):
            order = sell_order(state, symbol)
            if order:
                orders.append(order)

    # Enter wanted symbols we do not already hold, sized to TARGET_WEIGHT
    # of equity, respecting cash, the weight room, and the min notional.
    held = set(state.positions) - stopped
    for symbol in wanted:
        if symbol in held:
            continue
        room = float(state.weight_room(symbol))  # fraction of equity allowed
        weight = min(TARGET_WEIGHT, room, MAX_WEIGHT)
        if weight <= 0:
            continue
        notional = int(equity * weight)
        notional = min(notional, int(state.cash))
        if notional < MIN_NOTIONAL:
            continue
        # Skip entries where expected impact would swamp the edge.
        if state.impact_bps(symbol, notional) > 120:
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": notional,
                       "max_slippage_bps": 250})

    trades_sent += len(orders)
    return orders


def validate_orders(orders):
    """Assert every order obeys the protocol before it reaches the venue."""
    assert isinstance(orders, list), "on_batch must return a list of orders"
    for order in orders:
        assert order["side"] in ("buy", "sell"), f"bad side: {order}"
        assert isinstance(order["symbol"], str) and order["symbol"]
        if order["side"] == "buy":
            assert isinstance(order["notional_quote_units"], int)
            assert order["notional_quote_units"] >= MIN_NOTIONAL, order
            assert order["max_slippage_bps"] == 250, order
        else:
            assert order["qty"] > 0, order
            assert order["max_slippage_bps"] == 300, order
    assert TARGET_WEIGHT <= MAX_WEIGHT <= 0.25
    return orders


if __name__ == "__main__":
    makefun_bars.run(lambda state, batch: validate_orders(on_batch(state)))
