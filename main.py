"""Hourly dip-buying bot for the solana-bars-1h paper replay.

Idea in one line: buy sharp eight-hour drops only once the latest hour has
stopped falling hard, ride the bounce with a take-profit / trailing exit,
and use tiny momentum probes late in the window purely as insurance so the
run always clears the minimum-trade guardrail.

Everything is deterministic and standard-library only: no clock, no random,
no network. Orders decided on one bar fill at the next bar's open, so the
bot tracks its own pending orders and reconciles them against the fills
each batch carries.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# --- dip entry -------------------------------------------------------------
DIP_LOOKBACK = 8            # bars over which the drop is measured
DIP_DROP = -0.030           # eight-bar return at or below this qualifies
DIP_LAST_BAR_FLOOR = -0.006  # latest bar must not still be collapsing
DIP_SIZE = 0.25             # fraction of equity per dip buy
MAX_DIP_POSITIONS = 5       # concurrent dip positions (open + pending)
DIP_COOLDOWN = 4            # bars before the same symbol may dip-buy again

# --- dip exit --------------------------------------------------------------
DIP_TAKE_PROFIT = 0.035
DIP_STOP = -0.05
DIP_MAX_AGE = 24            # bars
TRAIL_ARM = 0.03            # peak must reach entry * 1.03 to arm trailing
TRAIL_GIVEBACK = 0.014      # exit on a 1.4% fall from that peak

# --- probe insurance -------------------------------------------------------
PROBE_START_BAR = 48        # first scored bar a probe may be considered
PROBE_EVERY = 4             # then every fourth scored bar
PROBE_MIN_ORDERS = 8        # only while fewer orders than this were sent
PROBE_MOMENTUM_BARS = 12
PROBE_MOMENTUM_FLOOR = -0.02
PROBE_SIZE = 0.04           # fraction of equity
PROBE_MAX_AGE = 6           # bars
PROBE_STOP = -0.04
PROBE_TAKE_PROFIT = 0.07

# --- venue guardrails ------------------------------------------------------
MAX_POSITIONS = 10
SLIPPAGE_BPS = 1000         # generous: a rejected exit is worse than a fill


class Bot:
    def __init__(self):
        self.closes = {}        # symbol -> list of close prices (floats)
        self.meta = {}          # symbol -> dict(kind, entry_seq, entry_px, peak)
        self.pending_buy = {}   # client_id -> (symbol, kind, decision_seq, ref_px)
        self.pending_sell = {}  # client_id -> symbol
        self.last_dip_seq = {}  # symbol -> seq of its last dip-buy order
        self.orders_sent = 0
        self.counter = 0

    # -- bookkeeping ---------------------------------------------------------

    def _next_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def _reconcile(self, state, batch):
        """Fold this batch's fills into the local position ledger."""
        for fill in batch.get("fills") or []:
            cid = fill.get("client_id")
            if cid in self.pending_buy:
                symbol, kind, seq, ref_px = self.pending_buy.pop(cid)
                if fill.get("status") == "filled":
                    self.meta[symbol] = {
                        "kind": kind,
                        "entry_seq": seq,
                        "entry_px": None,   # priced from cost below
                        "peak": ref_px,
                    }
                elif kind == "dip":
                    # A refused dip buy should not burn the cooldown.
                    self.last_dip_seq.pop(symbol, None)
            elif cid in self.pending_sell:
                symbol = self.pending_sell.pop(cid)
                if fill.get("status") == "filled":
                    self.meta.pop(symbol, None)
        # Drop ledger rows the account no longer holds (flattened, etc.),
        # unless a sell for them is still in flight.
        selling = set(self.pending_sell.values())
        for symbol in list(self.meta):
            if symbol not in state.positions and symbol not in selling:
                del self.meta[symbol]
        # Price entries from actual cost (fees included) once visible, and
        # keep each position's peak current with the latest close.
        for symbol, holding in state.positions.items():
            row = self.meta.get(symbol)
            if row is None:
                # A position we did not ledger (should not happen): treat
                # it as a dip entered now so the exit rules still guard it.
                row = {"kind": "dip", "entry_seq": state.seq,
                       "entry_px": None, "peak": None}
                self.meta[symbol] = row
            if row["entry_px"] is None and holding.qty > 0:
                row["entry_px"] = self._cost_price(state, symbol, holding)
            px = self._latest(symbol)
            if px is not None:
                if row["peak"] is None or px > row["peak"]:
                    row["peak"] = px

    @staticmethod
    def _cost_price(state, symbol, holding):
        """Per-unit price implied by a holding's cost, in close-price units."""
        info = state.symbols.get(symbol) or {}
        quote_scale = state.hello["capital"]["quote_scale"]
        exponent = info.get("qty_scale", 0) + info.get("price_scale", 0) - quote_scale
        return holding.cost * (10.0 ** exponent) / holding.qty

    def _latest(self, symbol):
        series = self.closes.get(symbol)
        return series[-1] if series else None

    def _return(self, symbol, bars):
        series = self.closes.get(symbol) or []
        if len(series) < bars + 1 or series[-bars - 1] <= 0:
            return None
        return series[-1] / series[-bars - 1] - 1.0

    # -- order helpers -------------------------------------------------------

    def _buy(self, orders, state, symbol, kind, notional):
        cid = self._next_id()
        orders.append({
            "side": "buy",
            "client_id": cid,
            "symbol": symbol,
            "notional_quote_units": int(notional),
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        self.pending_buy[cid] = (symbol, kind, state.seq, self._latest(symbol))
        self.orders_sent += 1
        if kind == "dip":
            self.last_dip_seq[symbol] = state.seq

    def _sell(self, orders, state, symbol):
        holding = state.positions.get(symbol)
        if holding is None or holding.qty <= 0:
            return
        cid = self._next_id()
        orders.append({
            "side": "sell",
            "client_id": cid,
            "symbol": symbol,
            "qty": holding.qty,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        self.pending_sell[cid] = symbol
        self.orders_sent += 1

    def _sized(self, state, symbol, fraction, cash_left, min_notional):
        """Notional for a buy: target size clipped by cash and weight room."""
        target = int(state.equity * fraction)
        room = state.weight_room(symbol)
        notional = min(target, cash_left, room)
        return notional if notional >= min_notional else 0

    # -- main decision -------------------------------------------------------

    def on_batch(self, state, batch):
        for bar in batch.get("bars") or []:
            try:
                px = float(bar["c"])
            except (KeyError, TypeError, ValueError):
                continue
            if px > 0:
                self.closes.setdefault(bar["symbol"], []).append(px)
        self._reconcile(state, batch)
        if state.warming_up:
            return []

        orders = []
        # The shim refuses a reply longer than the venue's per-bar cap, and
        # trimming after the fact would desync the pending-order ledger, so
        # every order added below checks the remaining room first. Exits
        # are queued before entries, so they win the room when it is tight.
        order_cap = int((state.hello.get("caps") or {}).get(
            "max_orders_per_bar") or 16)
        selling = set(self.pending_sell.values())
        buying = {sym for sym, _, _, _ in self.pending_buy.values()}

        # 1) Exits first: they free slots, and a stale position is risk.
        for symbol in sorted(state.positions):
            if symbol in selling:
                continue
            row = self.meta.get(symbol)
            px = self._latest(symbol)
            if row is None or px is None or not row["entry_px"]:
                continue
            entry = row["entry_px"]
            age = state.seq - row["entry_seq"]
            change = px / entry - 1.0
            if row["kind"] == "probe":
                leave = (age >= PROBE_MAX_AGE or change <= PROBE_STOP
                         or change >= PROBE_TAKE_PROFIT)
            else:
                peak = row["peak"] or px
                trailing = (peak >= entry * (1.0 + TRAIL_ARM)
                            and px <= peak * (1.0 - TRAIL_GIVEBACK))
                leave = (change >= DIP_TAKE_PROFIT or change <= DIP_STOP
                         or age >= DIP_MAX_AGE or trailing)
            if leave and len(orders) < order_cap:
                self._sell(orders, state, symbol)
                selling.add(symbol)

        # 2) Dip entries, weakest eight-bar return first.
        fees = state.hello.get("fees") or {}
        min_notional = int(fees.get("min_notional_quote_units") or 1_000_000)
        cash_left = state.cash  # sells in this reply do not fund buys
        open_count = len(state.positions) + len(buying)
        dip_count = sum(1 for r in self.meta.values() if r["kind"] == "dip")
        dip_count += sum(1 for _, k, _, _ in self.pending_buy.values()
                         if k == "dip")

        candidates = []
        for symbol in sorted(state.symbols):
            if symbol in state.positions or symbol in buying or symbol in selling:
                continue
            series = self.closes.get(symbol) or []
            if len(series) < DIP_LOOKBACK + 1:
                continue  # cold start: not enough history to judge a drop
            last_dip = self.last_dip_seq.get(symbol)
            if last_dip is not None and state.seq - last_dip < DIP_COOLDOWN:
                continue
            drop = self._return(symbol, DIP_LOOKBACK)
            last_bar = self._return(symbol, 1)
            if drop is None or last_bar is None:
                continue
            if drop <= DIP_DROP and last_bar >= DIP_LAST_BAR_FLOOR:
                candidates.append((drop, symbol))
        candidates.sort()

        for _, symbol in candidates:
            if dip_count >= MAX_DIP_POSITIONS or open_count >= MAX_POSITIONS \
                    or len(orders) >= order_cap:
                break
            notional = self._sized(state, symbol, DIP_SIZE, cash_left,
                                   min_notional)
            if notional <= 0:
                continue
            self._buy(orders, state, symbol, "dip", notional)
            cash_left -= notional
            dip_count += 1
            open_count += 1
            buying.add(symbol)

        # 3) Probe insurance: only late, only if trades are still short,
        #    and never stacked on top of an open probe.
        scored_bar = state.seq - state.warmup_bars
        probe_open = any(r["kind"] == "probe" for r in self.meta.values()) or \
            any(k == "probe" for _, k, _, _ in self.pending_buy.values())
        if (scored_bar >= PROBE_START_BAR
                and (scored_bar - PROBE_START_BAR) % PROBE_EVERY == 0
                and self.orders_sent < PROBE_MIN_ORDERS
                and not probe_open
                and open_count < MAX_POSITIONS
                and len(orders) < order_cap):
            best = None
            for symbol in sorted(state.symbols):
                if symbol in state.positions or symbol in buying \
                        or symbol in selling:
                    continue
                momentum = self._return(symbol, PROBE_MOMENTUM_BARS)
                if momentum is None or momentum < PROBE_MOMENTUM_FLOOR:
                    continue
                if best is None or momentum > best[0]:
                    best = (momentum, symbol)
            if best is not None:
                notional = self._sized(state, best[1], PROBE_SIZE, cash_left,
                                       min_notional)
                if notional > 0:
                    self._buy(orders, state, best[1], "probe", notional)

        return orders


_bot = Bot()


def on_batch(state, batch):
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
