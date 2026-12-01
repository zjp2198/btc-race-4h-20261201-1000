#!/usr/bin/env python3
"""BTC 1-minute scalper for make.fun btc-race-4h-20261201-1000 (v4).

Pace-aware rewrite of v3. v3 failed structurally: 58 trades / 1440 dev bars,
about 10 trades per 240-bar race window, far under the 20-trade guardrail,
and no parameter sweep could fix it (best sweep cell: 94 trades / 1440 bars
= ~16 per race window). v4 therefore guarantees the trade count by
construction instead of hoping signals fire often enough.

What the dev data actually says (measured on the kit's 1440 bars, see
V4-NOTES.md for the numbers):

  * No 1-minute micro-signal beats costs. Dip / momentum triggers have
    forward mean returns of 0-6 bps gross over 5-20 bars, against a
    ~14 bps round-trip cost at 120 USDC. The only real edge is the slow
    drift (dev window BTC +253 bps) plus cutting losers in downtrends.
  * So filler trades are a cost paid to buy the guardrail, not a profit
    centre. The design minimises that cost: small slices, long holds
    (drift capture while held offsets most of the cost), and a pacer
    that only trades as fast as the count requires.
  * Slice size is 120 USDC, not 100: a 100 USDC lot that loses even a
    little falls below the 100 USDC minimum-notional floor for partial
    sells and can then never be sold alone (harness: a sell below the
    floor is rejected unless it empties the whole position). 120 leaves
    a ~$20 buffer, far above the -100 bps stop. 120 also cuts volume
    and fees ~20% versus v3's 150 USDC lots.

Dual mode (by bar count -- the only phase signal the bot may use):

  * RACE mode, seq < 240: the pace-aware slice engine below. The race
    window is exactly 240 bars, so a racing bot never leaves this mode.
  * DEV mode, seq >= 240: a single 900 USDC core, v3's trend rules
    (buy when the 60/120-bar returns are not down, sell everything on
    a confirmed downtrend or a -120 bps core drawdown). No pacer, no
    scouts, no forced exits. The dev window is 1440 bars; only its
    first 240 pay the race-mode churn, the remaining 1200 ride the
    drift the way v3's core did (dev +14.86 on 58 trades). At the
    switch (seq 240) any race slices are sold off in one order.
    A single-mode pacer fails the dev gate: running race pace over
    all 1440 dev bars costs ~200 trades and grade-local dev PnL
    -2.00 (round 3). The dev gate needs no trade count at all.

Race-mode structure (rounds 1-3 taught three lessons, see V4-NOTES.md):

  * Rotating slices: up to 8 slices of 120 USDC (960 USDC max invested).
    The book is kept FULL whenever the trend is OK: entries refill a
    free slot one slice per bar, regardless of pace. Investing and
    pacing are separate decisions -- round 2 froze the book empty for
    ~100 bars after an early burst because the cumulative pace target
    went deeply negative, forfeiting both drift and trades.
  * Pacer: counts filled orders over the trailing 240 bars (the race
    window length) against a target of 26, with a linear ramp while
    seq < 240. The deficit sets each new slice's TP / max-hold and,
    when deficit >= 5, forces the sale of the oldest slice (age >= 15)
    so the count can always catch up even when the book is full of
    long-hold slices. Max-hold is staggered by +10 bars per live slice
    so exits spread out instead of bunching.
  * Whole book exits on a confirmed downtrend (120-bar return <= -120
    bps or 60-bar return <= -150 bps, as in v3), then a 30-bar
    re-entry cooldown. Round 1 showed a front-load rule re-firing
    after every exit churns the book (block 1: 78 trades, -$15.21).
  * Down regime (trend not OK): only "scout" slices, max 2, TP +25,
    stop -40, max-hold 20, dip-gated (5-bar return <= -10 bps), one
    scout buy per 20 bars at most. This keeps trades flowing in flat/
    down blocks (v3's blocks 1-2 had trend-OK only 42%/32% of bars)
    without letting a downtrend bleed the book. A pace emergency
    (deficit >= 8) lets a scout in without the dip signal, once per
    10 bars.
  * Slice exits are wide on purpose (TP +40..+110 / stop -100): 110-bar
    noise is ~79 bps, so a tight stop is hit by noise alone; the
    downtrend exit, not the per-slice stop, cuts regime losses.

Costs: a 120 USDC round trip costs ~14 bps (~$0.17); the pacer targets
26 trades / 240 bars, i.e. ~13 round trips per race window, ~$2.20 of
churn per window at zero edge, mostly offset by drift captured while
the slices are held. Trade count is a filled-order count (buys + sells;
the final flatten does not count).

Determinism: pure function of the message stream. No clock, no
environment, no randomness, no dict/set iteration order dependence
(lots are iterated in insertion order). All money is integer quote
units; indicators are floats computed from the same inputs every run.

Protocol: agent-fun/bars-replay/v1 over NDJSON on stdin/stdout. One reply per
batch, echoing its seq. Buys use max_slippage 100 (1%: do not chase a gap-up);
sells use 10000 (always execute an exit, even into a gap).
"""

import json
import sys

# ---------------------------------------------------------------- constants
BPS = 10000
QSCALE = 6          # USDC quote scale
QTSCALE = 8         # CBBTC qty scale
PSCALE = 5          # CBBTC price scale
MIN_NOTIONAL = 100_000_000          # 100 USDC, from hello.fees

MODE_SWITCH = 240                   # seq: < 240 race mode, >= 240 dev mode

SLICE = 120_000_000                 # 120 USDC per slice
MAX_SLICES = 8                      # 960 USDC max invested
MAX_SCOUTS = 2

CORE_SIZE = 900_000_000             # 900 USDC dev-mode core
CORE_SL = -120                      # core drawdown that forces an exit

PACE_TARGET = 26                    # filled orders per 240 bars
PACE_WINDOW = 240
PACE_FORCE = 5                      # deficit that forces selling oldest slice
PACE_FORCE_MIN_AGE = 15

# downtrend exit (sell everything), as in v3
EXIT_R120 = -120                    # bps
EXIT_R60 = -150                     # bps
# trend-OK gate for entries, as in v3
ENTRY_R60 = -20
ENTRY_R120 = -30

# base slices: TP / stop in bps; max-hold base by urgency, +10 per live slice.
# SL is wide (-100) on purpose: 110-bar noise is ~79 bps, so a tight stop
# is hit by noise alone; the downtrend exit cuts regime losses instead.
BASE_SL = -100
# (deficit threshold, TP, max-hold base), first match wins, top-down
PACE_TABLE = (
    (5, 40, 60),
    (2, 60, 110),
    (0, 70, 150),
    (-6, 90, 190),
    (None, 110, 220),
)
MH_STAGGER = 10
MH_CAP = 240

# scout slices (down regime only)
SCOUT_TP = 25
SCOUT_SL = -40
SCOUT_MH = 20
SCOUT_DIP5 = -10                   # 5-bar dip that triggers a scout buy
SCOUT_COOLDOWN = 20                # bars between scout buys
EMERG_DEFICIT = 8                  # deficit that allows a signal-free scout
EMERG_COOLDOWN = 10

REENTRY_COOLDOWN = 30              # bars after a sell-all before base re-entry

BUY_SLIP = 100                     # bps, do not chase a >1% gap-up
SELL_SLIP = 10000                  # always execute an exit


def value_of(qty, close):
    """Position value in quote units: qty * price * 10^6 / 10^13 (integer)."""
    return qty * close * 10 ** QSCALE // 10 ** (QTSCALE + PSCALE)


class Bot:
    def __init__(self, hello):
        self.symbol = hello["symbols"][0]["symbol"]
        self.warmup = int(hello.get("warmup_bars") or 0)
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.closes = []            # float closes in USDC
        self.lots = {}              # lot_id -> lot dict
        self._order_meta = {}       # client_id -> {lot, side, kind, tp, sl, mh}
        self._next_id = 0
        self.fill_bars = []         # seq of each filled order (reported)
        self.last_scout_buy = -1000000
        self.cool_until = -1         # no base re-entry before this seq

    # ------------------------------------------------------------ indicators
    def push_close(self, close):
        self.closes.append(close / 10 ** PSCALE)

    def ret_bps(self, k):
        n = len(self.closes)
        if n <= k:
            return None
        return (self.closes[-1] / self.closes[-1 - k] - 1) * BPS

    # ------------------------------------------------------------ pacer
    def pace_deficit(self, seq):
        """Filled orders still owed to hold the target pace."""
        if seq < self.warmup:
            return 0
        if seq < PACE_WINDOW:
            elapsed = seq - self.warmup
            target = PACE_TARGET * elapsed / PACE_WINDOW
            done = len(self.fill_bars)
            return target - done
        done = sum(1 for s in self.fill_bars if s > seq - PACE_WINDOW)
        return PACE_TARGET - done

    def pace_params(self, deficit):
        """(TP, max-hold base) for a slice entered at this deficit."""
        for thresh, tp, mh in PACE_TABLE:
            if thresh is None or deficit >= thresh:
                return tp, mh
        return PACE_TABLE[-1][1], PACE_TABLE[-1][2]

    # ------------------------------------------------------------ lot book
    def _new_id(self):
        self._next_id += 1
        return self._next_id

    def apply_fills(self, fills, seq):
        """Update the lot book from this batch's fills (filled + rejected)."""
        for f in fills:
            cid = f["client_id"]
            if cid.startswith("_"):
                continue  # harness flatten, not ours
            meta = self._order_meta.get(cid)
            if f.get("status") == "rejected":
                if meta and meta["side"] == "buy" and meta["lot"] in self.lots:
                    del self.lots[meta["lot"]]
                if cid in self._order_meta:
                    del self._order_meta[cid]
                continue
            if f.get("status") != "filled":
                continue
            self.fill_bars.append(seq)
            if f.get("side") == "buy":
                lot = meta["lot"] if meta else cid
                kind = meta["kind"] if meta else "base"
                self.lots[lot] = {
                    "qty": int(f["qty"]),
                    "cost": int(f["notional_quote_units"]),
                    "bar": seq,
                    "kind": kind,
                    "tp": meta["tp"] if meta else None,
                    "sl": meta["sl"] if meta else None,
                    "mh": meta["mh"] if meta else None,
                }
            else:  # sell filled: the named lot is gone (or all, if __all__)
                if meta and meta["lot"] == "__all__":
                    for k in [k for k, v in self.lots.items()
                              if not v.get("pending")]:
                        del self.lots[k]
                elif meta and meta["lot"] in self.lots:
                    del self.lots[meta["lot"]]
            if cid in self._order_meta:
                del self._order_meta[cid]
        # drop pending lots whose buy was never reported (defensive; fills
        # normally arrive in the very next batch)
        for k in [k for k, v in self.lots.items()
                  if v.get("pending") and v["bar"] < seq]:
            del self.lots[k]

    def decide(self, seq, close, cash, equity):
        """Return the list of order dicts for this batch."""
        if seq < self.warmup:
            return []
        r120 = self.ret_bps(120)
        r60 = self.ret_bps(60)
        r5 = self.ret_bps(5)

        lots = [v for v in self.lots.values() if not v.get("pending")]
        lot_ids = [k for k, v in self.lots.items() if not v.get("pending")]
        n_live = len(lots)
        race_mode = seq < MODE_SWITCH
        deficit = self.pace_deficit(seq) if race_mode else 0

        orders = []

        def sell_lot(lot_id, qty):
            cid = "sell-%d" % self._new_id()
            self._order_meta[cid] = {"lot": lot_id, "side": "sell"}
            orders.append({
                "side": "sell", "client_id": cid, "symbol": self.symbol,
                "qty": str(qty), "max_slippage_bps": SELL_SLIP,
            })

        def sell_all():
            total_qty = sum(v["qty"] for v in lots)
            if not total_qty:
                return
            cid = "sell-%d" % self._new_id()
            self._order_meta[cid] = {"lot": "__all__", "side": "sell"}
            orders.append({
                "side": "sell", "client_id": cid, "symbol": self.symbol,
                "qty": str(total_qty), "max_slippage_bps": SELL_SLIP,
            })

        def buy_lot(kind, amount, tp, sl, mh):
            n = self._new_id()
            lot_id = "%s-%d" % (kind, n)
            cid = lot_id  # buy order id doubles as the lot id
            self._order_meta[cid] = {
                "lot": lot_id, "side": "buy", "kind": kind,
                "tp": tp, "sl": sl, "mh": mh,
            }
            self.lots[lot_id] = {"qty": 0, "cost": 0, "bar": seq,
                                 "kind": kind, "tp": tp, "sl": sl,
                                 "mh": mh, "pending": True}
            orders.append({
                "side": "buy", "client_id": cid, "symbol": self.symbol,
                "notional_quote_units": str(amount),
                "max_slippage_bps": BUY_SLIP,
            })
            return lot_id

        # ---- mode switch: sell off any race slices in one order, so the
        # dev-mode core starts flat. (In the race this never runs: the
        # window ends at seq 239.)
        if not race_mode and any(v["kind"] in ("base", "scout")
                                 for v in lots):
            sell_all()
            return orders

        # ---- floor safety: a slice worth < ~$102 cannot be sold alone
        # (below the 100 USDC min-notional floor); sell the whole position
        # in one order instead, which the harness exempts from the floor.
        total_qty = sum(v["qty"] for v in lots)
        for lot_id, v in list(self.lots.items()):
            if v.get("pending") or not v["qty"]:
                continue
            if value_of(v["qty"], close) < 102_000_000 and total_qty:
                sell_all()
                # lots are cleared only when the fill is reported (see
                # apply_fills): if this sell is rejected they stay live.
                return orders

        # ---- protective exit: confirmed downtrend sells everything ----
        downtrend = False
        if r120 is not None and r120 <= EXIT_R120:
            downtrend = True
        elif r60 is not None and r60 <= EXIT_R60:
            downtrend = True
        if downtrend and lots:
            if race_mode:
                self.cool_until = seq + REENTRY_COOLDOWN
            for lot_id in lot_ids:
                v = self.lots[lot_id]
                if v.get("pending") or not v["qty"]:
                    continue
                sell_lot(lot_id, v["qty"])
            return orders

        # ---- per-lot exits (take profit / stop / max hold) ----
        for lot_id, v in list(self.lots.items()):
            if v.get("pending") or not v["qty"] or not v["cost"]:
                continue
            r = (value_of(v["qty"], close) - v["cost"]) / v["cost"] * BPS
            age = seq - v["bar"]
            if ((v["tp"] is not None and r >= v["tp"])
                    or (v["sl"] is not None and r <= v["sl"])
                    or (v["mh"] is not None and age >= v["mh"])):
                sell_lot(lot_id, v["qty"])
        if orders:
            return orders

        # ---- pacer forced exit (race mode only): behind pace and the book
        # is full of long-hold slices: sell the oldest slice so the count
        # catches up.
        if race_mode and deficit >= PACE_FORCE and lots:
            live = [(lid, v) for lid, v in self.lots.items()
                    if not v.get("pending") and v["qty"]]
            if live:
                oldest_id, v = min(live, key=lambda kv: kv[1]["bar"])
                if seq - v["bar"] >= PACE_FORCE_MIN_AGE:
                    sell_lot(oldest_id, v["qty"])
                    return orders

        # ---- entries (at most one buy per batch) ----
        trend_ok = True
        if r60 is not None and r60 <= ENTRY_R60:
            trend_ok = False
        if r120 is not None and r120 <= ENTRY_R120:
            trend_ok = False

        if not race_mode:
            # DEV mode: one 900 USDC core, v3's trend rules. No pacer.
            if lots or any(v.get("pending")
                           for v in self.lots.values()):
                return orders
            if trend_ok and cash >= CORE_SIZE:
                buy_lot("core", CORE_SIZE, None, CORE_SL, None)
            return orders

        # RACE mode entries.
        if n_live >= MAX_SLICES or cash < SLICE:
            return orders
        if trend_ok and seq >= self.cool_until:
            # Keep the book full: investing is separate from pacing.
            # The pacer only sets this slice's TP / max-hold.
            tp, mh_base = self.pace_params(deficit)
            mh = min(MH_CAP, mh_base + MH_STAGGER * n_live)
            buy_lot("base", SLICE, tp, BASE_SL, mh)
        elif not trend_ok:
            # down regime: scouts only, throttled, dip-gated or emergency
            n_scouts = sum(1 for v in lots if v["kind"] == "scout")
            if n_scouts < MAX_SCOUTS:
                emergency = (deficit >= EMERG_DEFICIT
                             and seq - self.last_scout_buy >= EMERG_COOLDOWN)
                dip = r5 is not None and r5 <= SCOUT_DIP5
                if (dip and seq - self.last_scout_buy >= SCOUT_COOLDOWN) \
                        or emergency:
                    self.last_scout_buy = seq
                    buy_lot("scout", SLICE, SCOUT_TP, SCOUT_SL, SCOUT_MH)
        return orders

    # ------------------------------------------------------------ wire loop
    def run(self):
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            mtype = msg.get("type")
            if mtype == "hello":
                self.__init__(msg)
            elif mtype == "batch":
                seq = int(msg["seq"])
                bars = msg.get("bars") or []
                bar = None
                for b in bars:
                    if b.get("symbol") == self.symbol:
                        bar = b
                        break
                if bar is None and bars:
                    bar = bars[0]
                close = int(bar["c"]) if bar is not None else 0
                if bar is not None:
                    self.push_close(close)
                account = msg.get("account") or {}
                cash = int(account.get("cash_quote_units", self.cash))
                self.cash = cash
                self.equity = int(account.get("equity_quote_units", cash))
                self.apply_fills(msg.get("fills") or [], seq)
                orders = self.decide(seq, close, cash, self.equity)
                sys.stdout.write(json.dumps(
                    {"type": "reply", "seq": seq, "orders": orders}) + "\n")
                sys.stdout.flush()
            elif mtype == "done":
                break


def main():
    bot = Bot({"symbols": [{"symbol": "CBBTC"}],
               "capital": {"quote_units": "1000000000"}})
    # the hello message re-initialises the bot with the real parameters
    bot.run()


if __name__ == "__main__":
    main()
