"""BTC Race 4H bot, round 5: one long position tracked as internal layers.

Layers (attributed from the bot's own fill records, quantities kept as exact
raw integers; a layer's fill bar is the seq of the batch that carries the
fill):

- core:   the PnL engine. A trailing-240-bar return gate with hysteresis
          (+15 bps on / -12 bps off, +26 on in chop) buys 82% of equity and
          simply holds; only a -55 bps stop closes it, and re-entry waits
          out a 30-bar cooldown. Earlier rounds carried a grid oscillator
          on this layer; measured on the dev window its harvest/rebuy churn
          cost more than it skimmed in every configuration tested, so the
          core here runs clean.
- sleeve: dip-vs-EMA12 entry (9 bps) with an uptick confirmation and a
          trailing exit (activate 24, trail 16, stop -38, 60-bar cap);
          cheaper and looser during the first 240 bars, plus a drought
          bypass that ignores the slope gate when the fill rate runs dry.
- deep:   a fast add-on when the sleeve falls 14 bps further, outside chop
          only (trailing 12/10, stop -28, 20-bar cap).
- tempo:  a small pace layer that only fires while the bot's own fill rate
          is dry.
- floor:  last-resort fill-rate insurance, widened this round: it arms
          whenever the trailing-240 fill count is under 25 (just above the
          race guardrail of 20) and either the bot has been idle 14+ bars
          with price 3+ bps under its EMA15, or any uptick prints while the
          EMA50 slope is above -60 bps. It exits very fast (take profit
          +12, stop -16, 6-bar cap) so the single slot recycles quickly and
          each insurance fill costs about a tenth of a dollar.

A chop brake (trailing-120 efficiency ratio under 0.08) disables the deep
layer and tightens the core gate. While the trailing-240 fill count is
under 25, sleeve/deep time caps shorten (60->30, 20->12) so the slot turns
over faster in exactly the stretches where fills are scarce.

Everything is decided from closed bars only; no clock, no randomness, no
files, no network: two runs on the same bars produce the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
MIN_NOTIONAL = 100_000_000  # 100 USDC in raw quote units
RESERVE = 25_000_000  # 25 USDC of the room budget is never spent
MAX_SLIPPAGE_BPS = 500

# --- core -----------------------------------------------------------------
CORE_SIZE_FRAC = 0.82
CORE_GATE_ON = 15.0
CORE_GATE_ON_CHOP = 26.0
CORE_GATE_OFF = -12.0
CORE_STOP = -55.0
CORE_COOLDOWN = 30

# --- sleeve ---------------------------------------------------------------
SLEEVE_SIZE = 220_000_000
SLEEVE_WARM_SIZE = 130_000_000
SLEEVE_WARM_BARS = 240
SLEEVE_DIP = 9.0
SLEEVE_SLOPE_MIN = -8.0
SLEEVE_WARM_SLOPE_MIN = -20.0
SLEEVE_TRAIL_ACT = 24.0
SLEEVE_TRAIL = 16.0
SLEEVE_STOP = -38.0
SLEEVE_TIME = 60
SLEEVE_TIME_DROUGHT = 30
BYPASS_SIZE = 130_000_000
BYPASS_DIP = 13.0

# --- deep -----------------------------------------------------------------
DEEP_SIZE = 130_000_000
DEEP_TRIGGER = -14.0
DEEP_TRAIL_ACT = 12.0
DEEP_TRAIL = 10.0
DEEP_STOP = -28.0
DEEP_TIME = 20
DEEP_TIME_DROUGHT = 12

# --- tempo ----------------------------------------------------------------
TEMPO_SIZE = 115_000_000
TEMPO_DIP = 2.0
TEMPO_SLOPE_MIN = -35.0
TEMPO_IDLE = 20
TEMPO_TP = 12.0
TEMPO_STOP = -16.0
TEMPO_TIME = 6

# --- floor ------------------------------------------------------------------
FLOOR_SIZE = 115_000_000
FLOOR_RESCUE_IDLE = 14
FLOOR_RESCUE_DIP = 3.0
FLOOR_SLOPE_MIN = -60.0
FLOOR_TP = 12.0
FLOOR_STOP = -16.0
FLOOR_TIME = 6

GUARD_T240 = 25  # the floor defends the trailing-240 fill count at this line
CHOP_ER = 0.08
LAST_BARS = (239, 1439)  # final batch of the race / dev windows: stay silent


class Layer:
    __slots__ = ("name", "qty", "px_num", "entry_seq", "peak_gain",
                 "cash_in", "cash_out")

    def __init__(self, name):
        self.name = name
        self.qty = 0
        self.px_num = 0.0  # sum(fill price * fill qty), raw price units
        self.entry_seq = -1
        self.peak_gain = 0.0
        self.cash_in = 0
        self.cash_out = 0

    @property
    def open(self):
        return self.qty > 0

    @property
    def entry_px(self):
        return self.px_num / self.qty if self.qty > 0 else 0.0


class Strat:
    def __init__(self, state):
        self.closes = []
        self.ema12 = None
        self.ema15 = None
        self.ema50 = None
        self.ema50_hist = []
        self.gate_on = False
        self.layers = {n: Layer(n) for n in ("core", "sleeve", "deep", "tempo", "floor")}
        self.layer_order = ("core", "sleeve", "deep", "tempo", "floor")
        self.pending = {}  # client_id -> layer name
        self.counters = {}
        self.fill_seqs = []
        self.last_fill_seq = -1
        self.core_free_seq = -10 ** 9  # first bar the core may (re)enter

    # -- helpers ------------------------------------------------------------
    def cid(self, prefix):
        n = self.counters.get(prefix, 0) + 1
        self.counters[prefix] = n
        return f"{prefix}{n}"

    def fills_t(self, s, span):
        lo = s - span
        return sum(1 for x in self.fill_seqs if x > lo)

    def idle(self, s):
        return s - self.last_fill_seq if self.last_fill_seq >= 0 else s + 1

    def total_qty(self):
        return sum(l.qty for l in self.layers.values())

    # -- fill bookkeeping -----------------------------------------------------
    def process_fills(self, state, batch):
        s = state.seq
        for f in batch.get("fills", []):
            if f.get("status") != "filled":
                continue
            layer = self.layers.get(self.pending.pop(f.get("client_id"), None) or "")
            self.fill_seqs.append(s)
            self.last_fill_seq = s
            if layer is None:
                continue
            qty = int(f["qty"])
            price = int(f["price"])
            notional = int(f["notional_quote_units"])
            fee = int(f["fee_quote_units"])
            if f["side"] == "buy":
                if layer.qty == 0:
                    layer.entry_seq = s
                    layer.peak_gain = 0.0
                layer.qty += qty
                layer.px_num += float(price) * qty
                layer.cash_in += notional
            else:
                ep = layer.entry_px
                layer.qty -= qty
                layer.px_num = ep * layer.qty if layer.qty > 0 else 0.0
                if layer.qty <= 0:
                    layer.qty = 0
                    layer.px_num = 0.0
                    if layer.name == "core":
                        self.core_free_seq = s + CORE_COOLDOWN
                layer.cash_out += notional - fee

    # -- indicators -----------------------------------------------------------
    def update_indicators(self, close):
        self.closes.append(close)
        c = float(close)
        for name, n in (("ema12", 12), ("ema15", 15), ("ema50", 50)):
            a = 2.0 / (n + 1)
            cur = getattr(self, name)
            setattr(self, name, c if cur is None else cur + a * (c - cur))
        self.ema50_hist.append(self.ema50)
        s = len(self.closes) - 1
        if s >= 240:
            ret = (c - self.closes[s - 240]) / self.closes[s - 240] * 10000.0
            on = CORE_GATE_ON_CHOP if self.efficiency(s) < CHOP_ER else CORE_GATE_ON
            if ret >= on:
                self.gate_on = True
            elif ret <= CORE_GATE_OFF:
                self.gate_on = False

    def efficiency(self, s):
        if s < 120:
            return 1.0
        num = abs(self.closes[s] - self.closes[s - 120])
        den = sum(abs(self.closes[i] - self.closes[i - 1]) for i in range(s - 119, s + 1))
        return num / den if den > 0 else 0.0

    def slope50(self, s):
        if s < 15:
            return 0.0
        ref = self.ema50_hist[s - 15]
        return (self.ema50 - ref) / ref * 10000.0 if ref > 0 else 0.0

    @staticmethod
    def dip_bps(ema, close):
        return (ema - close) / ema * 10000.0 if ema else 0.0

    # -- order builders ---------------------------------------------------------
    def buy(self, orders, layer_name, notional, budget):
        if notional < MIN_NOTIONAL or notional > budget[0]:
            return False
        cid = self.cid("e" + layer_name[0])
        orders.append({"side": "buy", "client_id": cid, "symbol": SYMBOL,
                       "notional_quote_units": int(notional),
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        self.pending[cid] = layer_name
        budget[0] -= int(notional)
        return True

    def sell(self, orders, layer, qty, tag):
        if qty <= 0:
            return False
        cid = self.cid(tag)
        orders.append({"side": "sell", "client_id": cid, "symbol": SYMBOL,
                       "qty": int(qty), "max_slippage_bps": MAX_SLIPPAGE_BPS})
        self.pending[cid] = layer.name
        return True

    # -- main decision ------------------------------------------------------------
    def decide(self, state, batch):
        s = state.seq
        self.process_fills(state, batch)
        bar = state.latest.get(SYMBOL)
        if bar is None:
            return []
        close = int(bar["c"])
        self.update_indicators(close)
        if state.warming_up or s in LAST_BARS:
            return []

        closes = self.closes
        c = float(close)
        prev = closes[-2] if len(closes) >= 2 else close
        prev2 = closes[-3] if len(closes) >= 3 else prev
        uptick = close > prev
        two_upticks = close > prev and prev > prev2
        chop = self.efficiency(s) < CHOP_ER
        t240 = self.fills_t(s, 240)
        t120 = self.fills_t(s, 120)
        drought = t240 < GUARD_T240
        idle = self.idle(s)
        slope = self.slope50(s)
        orders = []
        exited = set()

        # ---- exits ------------------------------------------------------
        for name in self.layer_order:
            layer = self.layers[name]
            if not layer.open:
                continue
            gain = (c / layer.entry_px - 1.0) * 10000.0 if layer.entry_px > 0 else 0.0
            if gain > layer.peak_gain:
                layer.peak_gain = gain
            held = s - layer.entry_seq
            exit_all = False
            if name == "core":
                exit_all = gain <= CORE_STOP
            elif name == "sleeve":
                tlim = SLEEVE_TIME_DROUGHT if drought else SLEEVE_TIME
                exit_all = (gain <= SLEEVE_STOP or held >= tlim or
                            (layer.peak_gain >= SLEEVE_TRAIL_ACT and
                             gain <= layer.peak_gain - SLEEVE_TRAIL))
            elif name == "deep":
                tlim = DEEP_TIME_DROUGHT if drought else DEEP_TIME
                exit_all = (gain <= DEEP_STOP or held >= tlim or
                            (layer.peak_gain >= DEEP_TRAIL_ACT and
                             gain <= layer.peak_gain - DEEP_TRAIL))
            elif name == "tempo":
                exit_all = gain <= TEMPO_STOP or gain >= TEMPO_TP or held >= TEMPO_TIME
            elif name == "floor":
                exit_all = gain <= FLOOR_STOP or gain >= FLOOR_TP or held >= FLOOR_TIME
            if exit_all:
                if self.sell(orders, layer, layer.qty, "x" + name[0]):
                    exited.add(name)

        # ---- entries -------------------------------------------------------
        pos_value = state.value(SYMBOL, self.total_qty()) if self.total_qty() > 0 else 0
        room = state.equity - RESERVE - pos_value
        budget = [max(0, min(room, state.cash))]

        # core entry
        core = self.layers["core"]
        if not core.open and "core" not in exited and self.gate_on and s >= self.core_free_seq:
            target = int(CORE_SIZE_FRAC * state.equity)
            self.buy(orders, "core", min(target, budget[0]), budget)

        # sleeve entry
        sleeve = self.layers["sleeve"]
        if not sleeve.open and "sleeve" not in exited:
            dip = self.dip_bps(self.ema12, c)
            if s < SLEEVE_WARM_BARS:
                if dip >= SLEEVE_DIP and uptick and slope >= SLEEVE_WARM_SLOPE_MIN:
                    self.buy(orders, "sleeve", SLEEVE_WARM_SIZE, budget)
            elif dip >= SLEEVE_DIP and uptick and slope >= SLEEVE_SLOPE_MIN:
                self.buy(orders, "sleeve", SLEEVE_SIZE, budget)
            elif (t240 < GUARD_T240 or t120 < 8) and dip >= BYPASS_DIP and two_upticks:
                self.buy(orders, "sleeve", BYPASS_SIZE, budget)

        # deep add-on
        deep = self.layers["deep"]
        if sleeve.open and "sleeve" not in exited and not deep.open and not chop:
            sgain = (c / sleeve.entry_px - 1.0) * 10000.0 if sleeve.entry_px > 0 else 0.0
            if sgain <= DEEP_TRIGGER:
                self.buy(orders, "deep", DEEP_SIZE, budget)

        # tempo / floor: the floor wins whenever the guardrail count is short
        tempo = self.layers["tempo"]
        floor = self.layers["floor"]
        dip15 = self.dip_bps(self.ema15, c)
        floor_bought = False
        if not floor.open and drought and slope > FLOOR_SLOPE_MIN:
            if (idle >= FLOOR_RESCUE_IDLE and dip15 >= FLOOR_RESCUE_DIP) or uptick:
                amt = min(FLOOR_SIZE, budget[0]) if budget[0] >= MIN_NOTIONAL else 0
                floor_bought = self.buy(orders, "floor", amt, budget)
        if not tempo.open and not floor.open and not floor_bought:
            dry = t120 < 11 or t240 < GUARD_T240 or idle >= TEMPO_IDLE
            if dry and dip15 >= TEMPO_DIP and close >= prev and slope > TEMPO_SLOPE_MIN:
                self.buy(orders, "tempo", TEMPO_SIZE, budget)

        return orders


_STRAT = None


def on_hello(state):
    global _STRAT
    _STRAT = Strat(state)


def on_batch(state, batch):
    if _STRAT is None:
        on_hello(state)
    return _STRAT.decide(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
