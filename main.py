#!/usr/bin/env python3
"""Sharp survivor dip bot for the agent-fun/replay/v2 paper-trading protocol.

Strategy in one breath: buy proven survivors (old enough, real SOL in the
curve, a broad buyer base) only after a deep dip from their peak, pyramid
into winners while flow and buyer growth confirm, harvest on a ladder, and
cut fast when the tape turns. A separate tiny "qualifier" lane takes small,
short, broad entries so the book round-trips many distinct coins.

Stdlib only, deterministic, no network, no randomness. NDJSON on stdin
(hello / batch / done), exactly one reply line per batch on stdout.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000  # lamports per SOL
SLIPPAGE_BPS = 800
FEE_KEEP = 0.9875  # 95 + 30 bps of trade fees, as a keep-factor

# Main lane thresholds.
MAIN_MIN_AGE_MIN = 20.0
MAIN_MAX_AGE_MIN = 240.0
MAIN_MIN_REAL_SOL = 4 * SOL
MAIN_MIN_BUYERS = 30
MAIN_DIP_RATIO = 0.72          # price <= 72% of peak
MAIN_MIN_FLOW = -200_000_000   # -0.2 SOL of net flow over 120s
MAIN_MAX_BUY = SOL // 2        # 0.5 SOL
MAIN_MIN_BUY = 10_500_000      # 0.0105 SOL
MAIN_MAX_POSITIONS = 4         # one slot stays reserved for the qualifier

# Qualifier lane thresholds.
QUAL_MIN_AGE_MIN = 15.0
QUAL_MAX_AGE_MIN = 360.0
QUAL_MIN_REAL_SOL = 2 * SOL
QUAL_MIN_BUYERS = 15
QUAL_MAX_BUY = 20_000_000      # 0.02 SOL
QUAL_MIN_BUY = 11_000_000      # 0.011 SOL

# Order sizing guard: never exceed 0.95% of the real quote reserve
# (the hard cap is 100 bps; sizing at 95 bps leaves headroom so reserve
# drift between the mark and the fill cannot push an order over the cap).
RESERVE_BPS_NUM = 95
RESERVE_BPS_DEN = 10_000


def to_int(value, default=0):
    """Best-effort int conversion for decimal-string amounts."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def new_mint_state(now):
    return {
        "born_time": now,
        "creator": None,
        "buyers": set(),
        "peak_price": 0.0,
        "last_price": 0.0,
        "last_trade_time": now,
        "real_sol": 0,
        "virtual_sol": 0,
        "virtual_token": 0,
        "flow": deque(),       # (block_time, signed lamports)
        "flow_sum": 0,
        "buy_flow_sum": 0,
        "entered_main": False,
        "entered_qual": False,
        "last_add_slot": -10 ** 9,
        "buyers_at_add": 0,
        "cool_until": 0,
        "done": False,
    }


class Bot:
    def __init__(self):
        self.capital = 10 * SOL
        self.max_open = 5
        self.max_orders = 16
        self.tx_fee = 5_000
        self.cash = self.capital
        self.positions = {}    # mint -> {"token_amount": int, "cost": int}
        self.pos_state = {}    # mint -> lane/entry/peak/harvest bookkeeping
        self.mints = {}        # mint -> per-mint market state
        self.pending = {}      # client_id -> {"mint":..., "side":..., "lane":...}
        self.order_counter = 0
        self.now = 0           # latest block_time seen
        self.slot = 0

    # -- hello -----------------------------------------------------------

    def on_hello(self, msg):
        capital = msg.get("capital") or {}
        self.capital = to_int(capital.get("lamports"), self.capital) or self.capital
        self.cash = self.capital
        caps = msg.get("caps") or {}
        self.max_open = to_int(caps.get("max_open_positions"), self.max_open) or self.max_open
        cap_orders = to_int(caps.get("max_orders_per_batch"), 0)
        if cap_orders > 0:
            self.max_orders = min(self.max_orders, cap_orders)
        fees = msg.get("fees") or {}
        base = 0
        priority = 0
        for key in ("base_lamports", "base_fee_lamports", "base"):
            if key in fees:
                base = to_int(fees.get(key))
                break
        for key in ("priority_lamports", "priority_fee_lamports", "priority"):
            if key in fees:
                priority = to_int(fees.get(key))
                break
        if base or priority:
            self.tx_fee = base + priority

    # -- market state ------------------------------------------------------

    def mint_state(self, mint, now):
        state = self.mints.get(mint)
        if state is None:
            state = new_mint_state(now)
            self.mints[mint] = state
        return state

    @staticmethod
    def price_of(virtual_sol, virtual_token):
        if virtual_token > 0 and virtual_sol > 0:
            return virtual_sol / virtual_token
        return 0.0

    def note_price(self, state, price):
        if price > 0:
            state["last_price"] = price
            if price > state["peak_price"]:
                state["peak_price"] = price

    @staticmethod
    def trim_flow(state, now):
        flow = state["flow"]
        cutoff = now - 120
        while flow and flow[0][0] < cutoff:
            _, signed = flow.popleft()
            state["flow_sum"] -= signed
            if signed > 0:
                state["buy_flow_sum"] -= signed

    def flow_120s(self, state):
        self.trim_flow(state, self.now)
        return state["flow_sum"]

    def on_event(self, ev, touched):
        if not isinstance(ev, dict):
            return
        mint = ev.get("mint")
        if not mint:
            return
        kind = ev.get("type") or ev.get("kind") or ev.get("event") or ""
        block_time = to_int(ev.get("block_time"), self.now)
        if block_time > self.now:
            self.now = block_time

        if kind == "CompleteEvent" or ev.get("complete"):
            self.mint_state(mint, block_time)["done"] = True
            return

        if kind == "CreateEvent" or ("creator" in ev and "is_buy" not in ev):
            state = self.mint_state(mint, block_time)
            state["born_time"] = block_time
            state["creator"] = ev.get("creator")
            state["virtual_sol"] = to_int(ev.get("virtual_sol_reserves"))
            state["virtual_token"] = to_int(ev.get("virtual_token_reserves"))
            self.note_price(state, self.price_of(state["virtual_sol"],
                                                 state["virtual_token"]))
            return

        if kind == "TradeEvent" or "is_buy" in ev:
            state = self.mint_state(mint, block_time)
            is_buy = bool(ev.get("is_buy"))
            sol_amount = to_int(ev.get("sol_amount"))
            signed = sol_amount if is_buy else -sol_amount
            state["flow"].append((block_time, signed))
            state["flow_sum"] += signed
            if signed > 0:
                state["buy_flow_sum"] += signed
            self.trim_flow(state, block_time)
            if is_buy and ev.get("user"):
                state["buyers"].add(ev["user"])
            state["last_trade_time"] = block_time
            vs = to_int(ev.get("virtual_sol_reserves"))
            vt = to_int(ev.get("virtual_token_reserves"))
            if vs > 0 and vt > 0:
                state["virtual_sol"] = vs
                state["virtual_token"] = vt
                self.note_price(state, self.price_of(vs, vt))
            real = to_int(ev.get("real_sol_reserves"))
            if real > 0:
                state["real_sol"] = real
            touched.add(mint)

    def on_mark(self, mark):
        if not isinstance(mark, dict):
            return
        mint = mark.get("mint")
        if not mint:
            return
        state = self.mint_state(mint, self.now)
        vt = to_int(mark.get("virtual_token_reserves"))
        vs = to_int(mark.get("virtual_quote_reserves"))
        if vs > 0 and vt > 0:
            state["virtual_sol"] = vs
            state["virtual_token"] = vt
            self.note_price(state, self.price_of(vs, vt))
        real = to_int(mark.get("real_quote_reserves"))
        if real > 0:
            state["real_sol"] = real

    # -- account sync ------------------------------------------------------

    def sync_account(self, account):
        if not isinstance(account, dict):
            return
        if "cash_lamports" in account:
            self.cash = to_int(account.get("cash_lamports"), self.cash)
        fresh = {}
        for pos in account.get("positions") or []:
            if not isinstance(pos, dict) or not pos.get("mint"):
                continue
            tokens = to_int(pos.get("token_amount"))
            if tokens <= 0:
                continue
            fresh[pos["mint"]] = {
                "token_amount": tokens,
                "cost": to_int(pos.get("cost_lamports")),
            }
        self.positions = fresh
        # Reconcile our per-position bookkeeping with the authoritative book.
        for mint in list(self.pos_state):
            if mint not in fresh:
                del self.pos_state[mint]
        for mint in fresh:
            if mint not in self.pos_state:
                lane = "main"
                for pend in self.pending.values():
                    if pend["mint"] == mint and pend["side"] == "buy":
                        lane = pend.get("lane") or "main"
                        break
                state = self.mints.get(mint)
                self.pos_state[mint] = {
                    "lane": lane,
                    "entry_time": self.now,
                    "peak_price": state["last_price"] if state else 0.0,
                    "harvest_stage": 0,
                }

    def on_fills(self, fills):
        for fill in fills or []:
            if isinstance(fill, dict) and fill.get("client_id") in self.pending:
                del self.pending[fill["client_id"]]

    # -- valuation -----------------------------------------------------------

    def sell_value(self, mint, tokens, marks):
        """Estimated lamports back from selling `tokens` of `mint` now."""
        mark = marks.get(mint)
        if mark:
            vs = to_int(mark.get("virtual_quote_reserves"))
            vt = to_int(mark.get("virtual_token_reserves"))
        else:
            state = self.mints.get(mint) or {}
            vs = state.get("virtual_sol", 0)
            vt = state.get("virtual_token", 0)
        if vs <= 0 or vt <= 0 or tokens <= 0:
            return 0.0
        out = vs - vs * vt / (vt + tokens)
        return out * FEE_KEEP - self.tx_fee

    def position_return(self, mint, marks):
        pos = self.positions.get(mint)
        if not pos or pos["cost"] <= 0:
            return 0.0
        return self.sell_value(mint, pos["token_amount"], marks) / pos["cost"] - 1.0

    # -- order helpers -------------------------------------------------------

    def pending_mints(self):
        return {pend["mint"] for pend in self.pending.values()}

    def open_count(self):
        pending_buys = sum(1 for p in self.pending.values() if p["side"] == "buy")
        return len(self.positions) + pending_buys

    def lane_count(self, lane):
        held = sum(1 for s in self.pos_state.values() if s["lane"] == lane)
        pending = sum(1 for p in self.pending.values()
                      if p["side"] == "buy" and p.get("lane") == lane
                      and p["mint"] not in self.positions)
        return held + pending

    def place(self, orders, side, mint, amount, lane=None):
        if len(orders) >= self.max_orders or amount <= 0:
            return False
        self.order_counter += 1
        client_id = "o%d" % self.order_counter
        order = {"side": side, "client_id": client_id, "mint": mint}
        if side == "buy":
            order["quote_lamports"] = str(int(amount))
        else:
            order["token_amount"] = str(int(amount))
        order["max_slippage_bps"] = SLIPPAGE_BPS
        orders.append(order)
        self.pending[client_id] = {"mint": mint, "side": side, "lane": lane}
        return True

    # -- decisions -----------------------------------------------------------

    def decide(self, touched, marks):
        orders = []
        busy = self.pending_mints()   # mints with an order already in flight
        available_cash = self.cash
        exiting = set()

        # Refresh per-position peak prices before judging exits.
        for mint, pstate in self.pos_state.items():
            state = self.mints.get(mint)
            if state and state["last_price"] > pstate["peak_price"]:
                pstate["peak_price"] = state["last_price"]

        # 1) Full exits.
        for mint in sorted(self.positions):
            if mint in busy:
                continue
            pos = self.positions[mint]
            pstate = self.pos_state.get(mint, {"lane": "main",
                                               "entry_time": self.now,
                                               "peak_price": 0.0,
                                               "harvest_stage": 0})
            state = self.mints.get(mint)
            ret = self.position_return(mint, marks)
            held_min = (self.now - pstate["entry_time"]) / 60.0
            idle_min = ((self.now - state["last_trade_time"]) / 60.0
                        if state else 0.0)
            flow = self.flow_120s(state) if state else 0
            price = state["last_price"] if state else 0.0
            peak = state["peak_price"] if state else 0.0

            if pstate["lane"] == "qual":
                should_exit = (held_min >= 8 or ret >= 0.06 or ret <= -0.10
                               or idle_min >= 8)
            else:
                should_exit = (
                    ret <= -0.25
                    or (ret > 0.15 and peak > 0 and price <= peak * 0.65)
                    or held_min >= 240
                    or (held_min >= 20 and ret < 0.1 and flow <= 0)
                    or (flow < -800_000_000 and ret < 0.3)
                    or (idle_min >= 20 and held_min >= 20 and ret < 0.1)
                )
            if should_exit and self.place(orders, "sell", mint,
                                          pos["token_amount"], pstate["lane"]):
                busy.add(mint)
                exiting.add(mint)
                if state:
                    state["cool_until"] = self.now + 3600

        # 2) Harvest ladder on main positions that are staying.
        for mint in sorted(self.positions):
            if mint in busy or mint in exiting:
                continue
            pstate = self.pos_state.get(mint)
            if not pstate or pstate["lane"] != "main":
                continue
            ret = self.position_return(mint, marks)
            tokens = self.positions[mint]["token_amount"]
            sell_tokens = 0
            if pstate["harvest_stage"] == 0 and ret >= 0.6:
                sell_tokens = tokens * 40 // 100
            elif pstate["harvest_stage"] == 1 and ret >= 2.0:
                sell_tokens = tokens * 50 // 100
            if sell_tokens > 0 and self.place(orders, "sell", mint,
                                              sell_tokens, "main"):
                pstate["harvest_stage"] += 1
                busy.add(mint)

        # 3) Profit-gated pyramid adds.
        max_cost = self.capital // 4
        for mint in sorted(self.positions):
            if mint in busy or mint in exiting:
                continue
            pstate = self.pos_state.get(mint)
            state = self.mints.get(mint)
            if not pstate or pstate["lane"] != "main" or not state:
                continue
            if state["done"]:
                continue
            cost = self.positions[mint]["cost"]
            if cost >= max_cost:
                continue
            if self.slot - state["last_add_slot"] < 3:
                continue
            if len(state["buyers"]) <= state["buyers_at_add"]:
                continue
            if self.flow_120s(state) <= 0:
                continue
            if self.position_return(mint, marks) <= 0.02:
                continue
            amount = min(
                max_cost - cost,
                state["real_sol"] * RESERVE_BPS_NUM // RESERVE_BPS_DEN,
                max(20_000_000, int(1.2 * cost)),
                available_cash - 20_000_000,
            )
            if amount < 11_000_000:
                continue
            if self.place(orders, "buy", mint, amount, "main"):
                available_cash -= amount
                state["last_add_slot"] = self.slot
                state["buyers_at_add"] = len(state["buyers"])
                busy.add(mint)

        # 4) Main survivor-dip entries, only among mints that traded now.
        candidates = []
        for mint in touched:
            state = self.mints.get(mint)
            if not state or state["done"] or state["entered_main"]:
                continue
            if mint in self.positions or mint in busy:
                continue
            age_min = (self.now - state["born_time"]) / 60.0
            if not (MAIN_MIN_AGE_MIN <= age_min <= MAIN_MAX_AGE_MIN):
                continue
            if state["real_sol"] < MAIN_MIN_REAL_SOL:
                continue
            if len(state["buyers"]) < MAIN_MIN_BUYERS:
                continue
            peak = state["peak_price"]
            price = state["last_price"]
            if peak <= 0 or price <= 0 or price > MAIN_DIP_RATIO * peak:
                continue
            if self.flow_120s(state) < MAIN_MIN_FLOW:
                continue
            candidates.append((price / peak, mint))
        candidates.sort()
        for _, mint in candidates:
            if self.lane_count("main") >= MAIN_MAX_POSITIONS:
                break
            if self.open_count() >= self.max_open:
                break
            state = self.mints[mint]
            amount = min(MAIN_MAX_BUY,
                         state["real_sol"] * RESERVE_BPS_NUM // RESERVE_BPS_DEN)
            if amount < MAIN_MIN_BUY or amount > available_cash:
                continue
            if self.place(orders, "buy", mint, amount, "main"):
                available_cash -= amount
                state["entered_main"] = True
                state["last_add_slot"] = self.slot
                state["buyers_at_add"] = len(state["buyers"])
                busy.add(mint)

        # 5) One tiny qualifier entry for breadth.
        if self.lane_count("qual") < 1 and self.open_count() < self.max_open:
            qual_candidates = []
            for mint in touched:
                state = self.mints.get(mint)
                if not state or state["done"]:
                    continue
                if state["entered_qual"] or state["entered_main"]:
                    continue
                if mint in self.positions or mint in busy:
                    continue
                age_min = (self.now - state["born_time"]) / 60.0
                if not (QUAL_MIN_AGE_MIN <= age_min <= QUAL_MAX_AGE_MIN):
                    continue
                if state["real_sol"] < QUAL_MIN_REAL_SOL:
                    continue
                if len(state["buyers"]) < QUAL_MIN_BUYERS:
                    continue
                if self.flow_120s(state) < 0:
                    continue
                qual_candidates.append((-len(state["buyers"]),
                                        -state["real_sol"], mint))
            qual_candidates.sort()
            for _, _, mint in qual_candidates:
                state = self.mints[mint]
                amount = min(QUAL_MAX_BUY,
                             state["real_sol"] * RESERVE_BPS_NUM // RESERVE_BPS_DEN)
                if amount < QUAL_MIN_BUY or amount > available_cash:
                    continue
                if self.place(orders, "buy", mint, amount, "qual"):
                    state["entered_qual"] = True
                    busy.add(mint)
                break

        return orders

    # -- batch ---------------------------------------------------------------

    def on_batch(self, msg):
        self.slot = to_int(msg.get("slot"), self.slot)
        batch_time = to_int(msg.get("block_time"), 0)
        if batch_time > self.now:
            self.now = batch_time
        touched = set()
        for ev in msg.get("events") or []:
            self.on_event(ev, touched)
        marks = {}
        for mark in msg.get("marks") or []:
            if isinstance(mark, dict) and mark.get("mint"):
                marks[mark["mint"]] = mark
            self.on_mark(mark)
        self.on_fills(msg.get("fills"))
        self.sync_account(msg.get("account"))
        return self.decide(touched, marks)


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "done":
            return 0
        if kind == "hello":
            try:
                bot.on_hello(msg)
            except Exception:
                pass
            continue
        if kind != "batch":
            continue
        seq = msg.get("seq")
        try:
            orders = bot.on_batch(msg)
        except Exception:
            orders = []
        out.write(json.dumps({"type": "reply", "seq": seq,
                              "orders": orders}) + "\n")
        out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
