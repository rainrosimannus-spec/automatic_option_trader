"""Scottish Looser rail layer — deterministic, pure, and the only thing standing between the
brain and the broker. It can VETO an order; it never creates one.

Rain's rails (2026-12-05):
  * worst-case loss of one position ≤ 20% of NLV
  * NLV down 25% from the day's start → no new risk for the rest of the day (closing allowed)
  * NLV down 40% from the peak → HALT: nothing new until Rain re-arms on the page

How a worst case is priced (no stop is trusted — stops are the brain's, gaps are the market's):
  * long stock / ETF: notional × stock_crash_assumption (default 0.50)
  * long option: the premium paid
  * short option: must be covered — by held shares (covered call), or by a long option of the
    same underlying, expiry and right on the protective side (vertical spread, in the book or in
    the same order group). Worst case = width × 100 × qty − credit. Anything else = undefined
    risk → veto.
  * closing orders (reducing a held position) are always allowed, also in day_halt.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Optional

from src.scottish.config import ScottishRails


@dataclass
class ProposedOrder:
    symbol: str
    action: str                       # BUY | SELL
    quantity: int
    sec_type: str = "STK"             # STK | OPT
    right: str = ""                   # C | P
    strike: float = 0.0
    expiry: str = ""                  # yyyymmdd
    limit_price: float = 0.0          # per share / per contract (option premium)
    intent: str = "open"              # open | close
    group: str = ""
    rationale: str = ""

    @property
    def key(self) -> str:
        if self.sec_type == "OPT":
            return f"{self.symbol} {self.expiry} {self.right} {self.strike:g}"
        return self.symbol

    @property
    def multiplier(self) -> int:
        return 100 if self.sec_type == "OPT" else 1


@dataclass
class Holding:
    symbol: str
    quantity: int                     # signed: + long, − short
    sec_type: str = "STK"
    right: str = ""
    strike: float = 0.0
    expiry: str = ""
    mark: float = 0.0
    avg_cost: float = 0.0

    @property
    def key(self) -> str:
        if self.sec_type == "OPT":
            return f"{self.symbol} {self.expiry} {self.right} {self.strike:g}"
        return self.symbol


@dataclass
class Quote:
    bid: Optional[float] = None
    ask: Optional[float] = None
    last: Optional[float] = None

    @property
    def mid(self) -> Optional[float]:
        if self.bid and self.ask and self.bid > 0 and self.ask > 0:
            return (self.bid + self.ask) / 2
        return self.last if self.last and self.last > 0 else None


@dataclass
class Verdict:
    ok: bool
    reason: str
    worst_case: float = 0.0
    is_closing: bool = False


@dataclass
class AccountCtx:
    nlv: float
    peak_nlv: float
    day_start_nlv: float
    holdings: list[Holding] = field(default_factory=list)
    quotes: dict[str, Quote] = field(default_factory=dict)   # by ProposedOrder.key / Holding.key
    gross_stock_notional: float = 0.0


# ── account-level state ─────────────────────────────────────────────────────────────────────
def account_state(nlv: float, peak_nlv: float, day_start_nlv: float, rails: ScottishRails) -> tuple[str, str]:
    """('ok'|'day_halt'|'halt', reason). Fail CLOSED on missing numbers."""
    if not nlv or nlv <= 0:
        return "halt", "NLV unknown or zero"
    if peak_nlv and peak_nlv > 0 and nlv <= peak_nlv * (1 - rails.drawdown_halt_pct):
        return "halt", f"NLV {nlv:,.0f} is {1 - nlv / peak_nlv:.0%} below the peak {peak_nlv:,.0f} (rail {rails.drawdown_halt_pct:.0%})"
    if day_start_nlv and day_start_nlv > 0 and nlv <= day_start_nlv * (1 - rails.daily_loss_halt_pct):
        return "day_halt", f"NLV {nlv:,.0f} is {1 - nlv / day_start_nlv:.0%} below today's start {day_start_nlv:,.0f} (rail {rails.daily_loss_halt_pct:.0%})"
    return "ok", "within rails"


# ── per-order worst case ────────────────────────────────────────────────────────────────────
def _held(ctx: AccountCtx, key: str) -> int:
    return sum(h.quantity for h in ctx.holdings if h.key == key)


def _is_closing(o: ProposedOrder, ctx: AccountCtx) -> bool:
    held = _held(ctx, o.key)
    if o.action == "SELL" and held > 0:
        return o.quantity <= held
    if o.action == "BUY" and held < 0:
        return o.quantity <= -held
    return False


def _protective_long(o: ProposedOrder, ctx: AccountCtx, group: Iterable[ProposedOrder]) -> Optional[float]:
    """Strike of a long option that caps a short `o`: same symbol/expiry/right, on the protective
    side (lower strike for a short put, higher for a short call), in the book or bought in the
    same group with at least the same quantity. None when uncovered."""
    def protects(strike: float) -> bool:
        return strike < o.strike if o.right == "P" else strike > o.strike
    candidates: list[float] = []
    for h in ctx.holdings:
        if (h.sec_type == "OPT" and h.symbol == o.symbol and h.expiry == o.expiry and h.right == o.right
                and h.quantity >= o.quantity and protects(h.strike)):
            candidates.append(h.strike)
    for g in group:
        if (g is not o and g.sec_type == "OPT" and g.action == "BUY" and g.symbol == o.symbol
                and g.expiry == o.expiry and g.right == o.right and g.quantity >= o.quantity and protects(g.strike)):
            candidates.append(g.strike)
    if not candidates:
        return None
    # the nearest protective strike gives the tightest (true) cap
    return max(candidates) if o.right == "P" else min(candidates)


def worst_case_loss(o: ProposedOrder, ctx: AccountCtx, rails: ScottishRails,
                    group: Iterable[ProposedOrder] = ()) -> tuple[Optional[float], str]:
    """(dollars at risk added by this order, explanation). None = undefined → veto."""
    q = ctx.quotes.get(o.key, Quote())
    px = o.limit_price or q.mid or 0.0
    if o.sec_type == "STK":
        if o.action == "SELL":
            return None, "short stock is undefined risk"
        if px <= 0:
            return None, "no price for the stock"
        return o.quantity * px * rails.stock_crash_assumption, f"long stock: {o.quantity} × {px:.2f} × {rails.stock_crash_assumption:.0%} crash assumption"
    # options
    if o.action == "BUY":
        if px <= 0:
            return None, "no premium for the option"
        return o.quantity * 100 * px, f"long option: premium {px:.2f} × 100 × {o.quantity}"
    # short option
    if o.right == "C":
        shares = _held(ctx, o.symbol)
        buying_now = sum(g.quantity for g in group if g is not o and g.sec_type == "STK" and g.action == "BUY" and g.symbol == o.symbol)
        if shares + buying_now >= 100 * o.quantity:
            return 0.0, f"covered call on {shares + buying_now} shares (risk already carried by the stock)"
    prot = _protective_long(o, ctx, group)
    if prot is None:
        if rails.allow_undefined_risk:
            return o.quantity * 100 * o.strike * rails.stock_crash_assumption, "naked option, crash assumption"
        return None, f"short {o.right} {o.strike:g} without a protective long leg = undefined risk"
    width = abs(o.strike - prot)
    credit = px if px > 0 else 0.0
    return o.quantity * 100 * max(width - credit, 0.0), f"vertical {o.strike:g}/{prot:g}: width {width:g} − credit {credit:.2f}, × 100 × {o.quantity}"


def position_risk_in_book(symbol: str, ctx: AccountCtx, rails: ScottishRails) -> float:
    """Worst case already carried for `symbol` (same pricing rules), so an add-on is judged on the total."""
    total = 0.0
    for h in ctx.holdings:
        if h.symbol != symbol:
            continue
        mark = h.mark or h.avg_cost
        if h.sec_type == "STK" and h.quantity > 0:
            total += h.quantity * mark * rails.stock_crash_assumption
        elif h.sec_type == "OPT" and h.quantity > 0:
            total += h.quantity * 100 * mark
        # short options in the book are covered by construction (they passed these rails); their
        # width is counted when the long leg is priced above only approximately — kept simple.
    return total


def check_order(o: ProposedOrder, ctx: AccountCtx, rails: ScottishRails,
                group: Iterable[ProposedOrder] = (), cap_factor: float = 1.0) -> Verdict:
    """`cap_factor` (2026-12-20 stage 1): the tactic's credibility share of the per-position rail, 0.5–1.0 —
    the rail itself never grows."""
    if o.quantity <= 0:
        return Verdict(False, "quantity must be positive")
    if o.action not in ("BUY", "SELL"):
        return Verdict(False, f"action {o.action!r}")
    if o.sec_type not in ("STK", "OPT"):
        return Verdict(False, f"sec_type {o.sec_type!r} not tradable here")
    if o.sec_type == "OPT" and (o.right not in ("C", "P") or o.strike <= 0 or len(o.expiry) != 8):
        return Verdict(False, "option needs right C/P, strike > 0 and a yyyymmdd expiry")
    q = ctx.quotes.get(o.key, Quote())
    ref = q.mid
    if o.limit_price and ref and ref > 0:
        dist = abs(o.limit_price - ref) / ref
        if dist > rails.max_limit_distance_pct:
            return Verdict(False, f"limit {o.limit_price:.2f} is {dist:.1%} from the quote mid {ref:.2f} (max {rails.max_limit_distance_pct:.0%})")
    if _is_closing(o, ctx):
        return Verdict(True, "closing order (reduces a held position)", 0.0, is_closing=True)
    if o.action == "SELL" and o.sec_type == "STK":
        return Verdict(False, "would sell more stock than held (short sale) — undefined risk")
    if o.sec_type == "OPT" and o.action == "BUY" and _held(ctx, o.key) < 0 and o.quantity > -_held(ctx, o.key):
        return Verdict(False, "buy-to-close for more than the short held")
    wc, why = worst_case_loss(o, ctx, rails, group)
    if wc is None:
        return Verdict(False, f"VETO: {why}")
    cap_factor = min(1.0, max(0.0, cap_factor or 1.0))
    cap = ctx.nlv * rails.per_position_max_loss_pct * cap_factor
    cap_txt = (f"{rails.per_position_max_loss_pct:.0%} of NLV × credibility {cap_factor:.2f} = {cap:,.0f}" if cap_factor < 1.0
               else f"{rails.per_position_max_loss_pct:.0%} of NLV = {cap:,.0f}")
    already = position_risk_in_book(o.symbol, ctx, rails)
    if wc > 0 and wc + already > cap + 1e-6:      # a zero-risk add (covered call) never fails on what the stock already carries
        return Verdict(False, f"VETO: worst case {wc:,.0f} + {already:,.0f} already in {o.symbol} > {cap_txt} ({why})", wc)
    if o.sec_type == "STK" and o.action == "BUY":
        px = o.limit_price or ref or 0.0
        if ctx.gross_stock_notional + o.quantity * px > ctx.nlv * rails.max_gross_stock_notional_pct + 1e-6:
            return Verdict(False, f"VETO: stock notional would exceed {rails.max_gross_stock_notional_pct:.0%} of NLV (no leverage)", wc)
    return Verdict(True, f"ok: worst case {wc:,.0f} ≤ {cap:,.0f} ({why})", wc)


def check_plan(orders: list[ProposedOrder], ctx: AccountCtx, rails: ScottishRails,
               state: str, cap_factor: float = 1.0) -> list[Verdict]:
    """Verdict per order, in order. Group members see each other (spread legs). Account state
    'day_halt' and 'halt' veto every opening order; closing orders pass in 'day_halt' only."""
    out: list[Verdict] = []
    if len(orders) > rails.max_orders_per_decision:
        return [Verdict(False, f"plan has {len(orders)} orders, max {rails.max_orders_per_decision}") for _ in orders]
    groups: dict[str, list[ProposedOrder]] = {}
    for o in orders:
        groups.setdefault(o.group or f"__{id(o)}", []).append(o)
    for o in orders:
        v = check_order(o, ctx, rails, groups[o.group or f"__{id(o)}"], cap_factor=cap_factor)
        if state == "halt":
            v = Verdict(False, "HALT: 40% drawdown rail — nothing trades until Rain re-arms", v.worst_case, v.is_closing)
        elif state == "day_halt" and v.ok and not v.is_closing:
            v = Verdict(False, "day halt: 25% daily loss rail — only closing orders today", v.worst_case, False)
        elif state == "paused" and v.ok and not v.is_closing:
            v = Verdict(False, "paused by Rain — only closing orders", v.worst_case, False)
        out.append(v)
    # a vetoed long leg must take its short leg with it (never leave a naked short standing)
    for name, members in groups.items():
        if len(members) < 2:
            continue
        idx = [orders.index(m) for m in members]
        if any(not out[i].ok for i in idx):
            for i in idx:
                if out[i].ok and orders[i].action == "SELL" and orders[i].sec_type == "OPT" and not out[i].is_closing:
                    out[i] = Verdict(False, f"group {name}: a leg was vetoed, short leg withdrawn", out[i].worst_case)
    return out
