#!/usr/bin/env python3
"""Sharpest: a selective explosive-flow paper-trading bot for pump.fun replay.

Protocol: agent-fun/replay/v2. The harness sends one hello line, then one
batch per slot; this bot answers every batch with exactly one reply line
holding its orders for that slot, and stops on done. Pure standard library,
deterministic: no clock, no randomness, no network, no environment reads.

Strategy, tuned on the kit's dev window and kept deliberately selective
because round-trip fees (about 1.25% a side plus the tx fee) make frequent
trading bleed:

* Tier A (the trade that matters): a young coin whose price has at least
  2.5x-ed inside a 600-slot window on at least 5 SOL of net buying from at
  least 12 distinct buyers, with real reserves between 5 and 30 SOL (liquid
  enough for a meaningful size under the 1%-of-reserve order cap, far enough
  from graduation to still have room). Sized at the order cap, capped at
  0.35 SOL. One entry per coin, ever.
* Tier B (guardrail filler): the guardrails ask for round trips on at least
  20 coins, so if the pace of distinct coins traded falls behind the pace a
  6-hour window needs, moderate setups (net buying, several buyers, rising
  price) are taken at 0.015 SOL. Late in the window the filler bar drops
  further so the guardrail is met even in a quiet market.
* Exits: -10% stop, a 25% trailing stop once up 25%, a time stop for
  positions that have not worked within 600 slots, and a hard maximum hold.
  Winners are otherwise left to run to completion or the end flatten.
* Pyramid: a Tier A position that is up at least 100% with real reserves of
  at least 35 SOL (approaching graduation, where the order cap is large)
  gets one add of up to 0.35 SOL. Capital concentrates only in proven
  runners; losers stay small and are cut fast.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
WINDOW = 600            # slots of trade history kept per coin (~4 minutes)
MAX_AGE = 4500          # only young coins (~30 minutes)
TIER_A_STAKE = 350_000_000
TIER_B_STAKE = 15_000_000
ADD_STAKE = 350_000_000
MIN_BUY = 10_000_000    # guardrail round-trip minimum: 0.01 SOL
SLIPPAGE_BPS = 5000     # wide: fills matter more than a few bps in a sprint


class Coin:
    __slots__ = ("created", "vq", "vt", "rq", "price", "trades", "complete")

    def __init__(self, slot, vq, vt):
        self.created = slot
        self.vq = vq
        self.vt = vt
        self.rq = 0
        self.price = vq / vt if vt else 0.0
        self.trades = deque()
        self.complete = False


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.coins = {}
        self.positions = {}       # mint -> (token_amount, cost_lamports)
        self.pending = {}         # client_id -> order
        self.traded = set()       # mints ever bought (one entry per coin)
        self.added = set()        # mints that already got the pyramid add
        self.entry_slot = {}      # mint -> slot position first seen
        self.peak = {}            # mint -> peak price while held
        self.first_slot = None
        self.seq = 0
        self.next_id = 1

    # -- state folding -----------------------------------------------------
    def _coin(self, mint, slot, vq, vt):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(slot, vq, vt)
            self.coins[mint] = coin
        return coin

    def apply(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        for fill in batch["fills"]:
            self.pending.pop(fill["client_id"], None)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        seen = {}
        for pos in account["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                seen[pos["mint"]] = (tokens, int(pos["cost_lamports"]))
        for mint in seen:
            if mint not in self.positions:
                self.entry_slot[mint] = slot
                coin = self.coins.get(mint)
                self.peak[mint] = coin.price if coin else 0.0
        for mint in list(self.positions):
            if mint not in seen:
                self.entry_slot.pop(mint, None)
                self.peak.pop(mint, None)
        self.positions = seen
        for mark in batch["marks"]:
            coin = self._coin(mark["mint"], mark["slot"],
                              int(mark["virtual_quote_reserves"]),
                              int(mark["virtual_token_reserves"]))
            coin.vq = int(mark["virtual_quote_reserves"])
            coin.vt = int(mark["virtual_token_reserves"])
            coin.rq = int(mark["real_quote_reserves"])
            coin.price = coin.vq / coin.vt if coin.vt else coin.price
        touched = []
        for event in batch["events"]:
            mint = event["mint"]
            kind = event["event"]
            if kind == "CreateEvent":
                coin = self._coin(mint, event["slot"],
                                  int(event["virtual_quote_reserves"]),
                                  int(event["virtual_token_reserves"]))
                coin.created = event["slot"]
            elif kind == "TradeEvent":
                coin = self._coin(mint, event["slot"],
                                  int(event["virtual_quote_reserves"]),
                                  int(event["virtual_token_reserves"]))
                coin.vq = int(event["virtual_quote_reserves"])
                coin.vt = int(event["virtual_token_reserves"])
                coin.rq = int(event["real_quote_reserves"])
                coin.price = coin.vq / coin.vt if coin.vt else coin.price
                amount = int(event.get("sol_amount") or event.get("quote_amount") or 0)
                coin.trades.append((event["slot"], bool(event["is_buy"]),
                                    amount, event.get("user", ""), coin.price))
                while coin.trades and coin.trades[0][0] < slot - WINDOW:
                    coin.trades.popleft()
            else:  # CompleteEvent
                coin = self._coin(mint, event["slot"], 0, 0)
                coin.complete = True
            touched.append(mint)
        for mint in self.positions:
            coin = self.coins.get(mint)
            if coin and coin.price > self.peak.get(mint, 0.0):
                self.peak[mint] = coin.price
        return touched

    # -- helpers -----------------------------------------------------------
    def max_buy(self, mint):
        coin = self.coins.get(mint)
        if coin is None or coin.complete:
            return 0
        return coin.rq * self.caps["max_order_bps_of_real_reserve"] // 10_000

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= order["quote_lamports"]
        return free

    def committed(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def order(self, side, mint, amount):
        cid = "o%d" % self.next_id
        self.next_id += 1
        key = "quote_lamports" if side == "buy" else "token_amount"
        return {"side": side, "client_id": cid, "mint": mint,
                key: str(amount), "max_slippage_bps": SLIPPAGE_BPS}

    def flow(self, coin):
        """(net buy SOL, distinct buyers, buy/sell count ratio, momentum)."""
        buys = sells = 0
        net = 0
        buyers = set()
        for _, is_buy, amount, user, _ in coin.trades:
            if is_buy:
                buys += 1
                net += amount
                buyers.add(user)
            else:
                sells += 1
                net -= amount
        momentum = 0.0
        if coin.trades and coin.trades[0][4] > 0:
            momentum = coin.price / coin.trades[0][4] - 1.0
        ratio = buys / sells if sells else float(buys)
        return net / LAMPORTS, len(buyers), ratio, momentum, len(coin.trades)

    # -- decisions ---------------------------------------------------------
    def decide(self, batch, touched):
        slot = batch["slot"]
        orders = []
        limit = self.caps["max_orders_per_batch"]
        pending_mints = {o["mint"] for o in self.pending.values()}

        # Exits and pyramid adds on held positions.
        for mint in sorted(self.positions):
            if len(orders) >= limit or mint in pending_mints:
                continue
            coin = self.coins.get(mint)
            tokens, cost = self.positions[mint]
            if coin is None or coin.complete or tokens <= 0 or cost <= 0:
                continue
            entry_price = cost / tokens
            ret = coin.price / entry_price - 1.0 if entry_price else 0.0
            age = slot - self.entry_slot.get(mint, slot)
            peak = self.peak.get(mint, coin.price)
            sell = (
                ret <= -0.10
                or (peak > entry_price * 1.25 and coin.price < peak * 0.75)
                or (age > 600 and ret < 0.10)
                or age > 12_000
            )
            if sell:
                orders.append(self.order("sell", mint, tokens))
                pending_mints.add(mint)
                continue
            if (mint not in self.added and ret >= 1.0
                    and coin.rq >= 35 * LAMPORTS):
                amount = min(ADD_STAKE, self.max_buy(mint))
                if amount >= MIN_BUY and self.free_cash() > amount + self.tx_fee:
                    orders.append(self.order("buy", mint, amount))
                    pending_mints.add(mint)
                    self.added.add(mint)

        # Entries.
        slots_free = self.caps["max_open_positions"] - self.committed()
        if slots_free > 0 and len(orders) < limit:
            elapsed = slot - (self.first_slot or slot)
            # Guardrail pace: ~22 distinct coins over a 6h (~54k slot) window,
            # with a grace period so Tier A gets first claim on the slots.
            pace_target = 22.0 * min(1.0, elapsed / 45_000.0)
            behind = elapsed > 9_000 and len(self.traded) < pace_target
            late = elapsed > 40_000 and len(self.traded) < 24
            candidates = []
            for mint in dict.fromkeys(touched):
                if mint in self.positions or mint in self.traded \
                        or mint in pending_mints:
                    continue
                coin = self.coins.get(mint)
                if coin is None or coin.complete:
                    continue
                if slot - coin.created > MAX_AGE:
                    continue
                if not (2 * LAMPORTS <= coin.rq <= 30 * LAMPORTS):
                    continue
                net, uniq, ratio, momentum, n_trades = self.flow(coin)
                if n_trades < 5 or ratio < 1.0:
                    continue
                tier_a = (coin.rq >= 5 * LAMPORTS and net >= 5.0
                          and uniq >= 12 and momentum >= 1.5)
                tier_b = (behind and net >= 1.5 and uniq >= 7
                          and momentum >= 0.4)
                tier_c = (late and net >= 0.5 and uniq >= 4
                          and momentum >= 0.0)
                if not (tier_a or tier_b or tier_c):
                    continue
                stake = TIER_A_STAKE if tier_a else TIER_B_STAKE
                amount = min(stake, self.max_buy(mint))
                if amount < MIN_BUY:
                    continue
                score = (2 if tier_a else 1, net * (1.0 + momentum), mint)
                candidates.append((score, mint, amount))
            candidates.sort(key=lambda c: (c[0][0], c[0][1]), reverse=True)
            for _, mint, amount in candidates:
                if slots_free <= 0 or len(orders) >= limit:
                    break
                if self.free_cash() <= amount + self.tx_fee:
                    continue
                orders.append(self.order("buy", mint, amount))
                pending_mints.add(mint)
                self.traded.add(mint)
                slots_free -= 1

        for order in orders:
            stored = dict(order)
            if stored["side"] == "buy":
                stored["quote_lamports"] = int(stored["quote_lamports"])
            self.pending[order["client_id"]] = stored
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
            bot = Bot(msg)
        elif kind == "batch":
            touched = bot.apply(msg)
            orders = bot.decide(msg, touched)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
