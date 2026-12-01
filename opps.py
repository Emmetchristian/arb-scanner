"""
The math: which bets are worth it.

Every opportunity is two legs on two different venues that settle on the same outcome:
one leg pays if it HAPPENS, the other pays if it DOESN'T.

1) Arbitrage — equal contracts on both legs. If  cost(YES) + cost(NO) + fees < payout,
   you profit whatever happens.

2) Mostly hedged — uneven contracts, chosen so the worst case loses at most L% of what you put in
   (L = 5% → "95% hedged"), and tilted toward whichever side is cheap compared with the fair price.
   Per $1 invested, buy y YES contracts at effective cost a and n NO contracts at effective cost b
   (a·y + b·n = 1). With payouts pA, pB per winning contract and fair probability q:
       if it happens:   pA·y − 1        if it doesn't:   pB·n − 1
       expected value:  EV = q·pA·y + (1−q)·pB·n − 1
   Both outcomes must be ≥ −L, which is possible only when  a/pA + b/pB ≤ 1/(1−L).
   EV is a straight line in y, so the best y is at one end of the allowed range:
       y = (1 − b(1−L)/pB)/a   if YES is the cheap side  (q·pA/a > (1−q)·pB/b)
       y = (1−L)/pA            otherwise.

3) Score — expected yearly return, so a 2% gain that pays out next week beats 3% locked up for a year:
       Score = expected profit / money in  ×  365 / days until settlement  ×  confidence
   confidence = 1 for arbitrage (profit is locked in); for hedged and value bets it grows with how many
   independent venues agree on the fair price (2 venues → 0.33, 3 → 0.67, 4+ → 1).
   Risk is controlled separately by the max-loss filter (your hedge level).
"""
import math
from statistics import median

from engine import VENUE_NAMES, ceil_cent

BIG = 1e9
PREDICTIT_LIMIT = 3500.0


# ---------------------------------------------------------------- per-venue economics
RH_COMMISSION_CAP = 0.01   # Robinhood: commission k·p·(1−p) per contract, capped at 1¢, rounded up per trade
RH_EXCHANGE_FEE = 0.01     # plus the exchange's fee, "up to $0.01 per contract" (we assume the full cent)


def fee_unit(m, px):
    """Up-front fee per contract (Kalshi / Polymarket US style; Robinhood adds a capped commission + exchange fee)."""
    if m.fee_model == "pq":
        return m.fee_rate * px * (1 - px)
    if m.fee_model == "rh":
        return min(m.fee_rate * px * (1 - px), RH_COMMISSION_CAP) + RH_EXCHANGE_FEE
    return 0.0


def fills_fee(m, fills):
    """Exact up-front fee for a set of fills (rounded up to the cent like the venues do)."""
    if m.fee_model == "pq":
        return ceil_cent(sum(m.fee_rate * p * (1 - p) * q for p, q in fills))
    if m.fee_model == "rh":
        comm = ceil_cent(sum(min(m.fee_rate * p * (1 - p), RH_COMMISSION_CAP) * q for p, q in fills))
        return round(comm + ceil_cent(RH_EXCHANGE_FEE * sum(q for _, q in fills)), 2)
    return 0.0


def payout(m, px):
    """What one winning contract pays you, after fees taken from winnings (PredictIt: 10% of profit)."""
    return 1 - 0.10 * (1 - px) if m.fee_model == "profit10" else 1.0


def leg_fee(m, px, n):
    return fills_fee(m, [(px, n)]) if n else 0.0


def ladder(m, side, books):
    """Contracts for sale on one side, cheapest first. Full order book when we have it, otherwise the best quote."""
    b = books.get(m.key) if books else None
    if b and b.get(side) is not None:
        return list(b[side]), True
    px = m.yes_ask if side == "yes" else m.no_ask
    if px is None or not (0 < px < 1):
        return [], False
    size = m.yes_size if side == "yes" else m.no_size
    if m.venue == "predictit":
        size = PREDICTIT_LIMIT / px
    return [(px, size if size and size > 0 else BIG)], bool(size and size > 0 and m.venue in ("kalshi", "poly", "robinhood"))


def other(side):
    return "no" if side == "yes" else "yes"


# ---------------------------------------------------------------- 1) arbitrage, walking both books
def _walk(la, lb, ma, mb, max_dollars, min_edge, cap=None, whole=True):
    i = j = 0
    a_left = la[0][1] if la else 0
    b_left = lb[0][1] if lb else 0
    n = spent = 0.0
    fa, fb = [], []
    stop = "books ran out"
    while i < len(la) and j < len(lb):
        pa, pb = la[i][0], lb[j][0]
        unit = min(payout(ma, pa), payout(mb, pb)) - (pa + pb + fee_unit(ma, pa) + fee_unit(mb, pb))
        if unit < min_edge:
            stop = "next price level isn't profitable"
            break
        q = min(a_left, b_left, (max_dollars - spent) / (pa + pb))
        if cap is not None:
            q = min(q, cap - n)
        if q <= 1e-9:
            stop = "hit your max-per-trade limit" if cap is None or n < cap else "hit the size you chose"
            break
        fa.append((pa, q)); fb.append((pb, q))
        n += q; spent += q * (pa + pb)
        a_left -= q; b_left -= q
        if a_left <= 1e-9:
            i += 1; a_left = la[i][1] if i < len(la) else 0
        if b_left <= 1e-9:
            j += 1; b_left = lb[j][1] if j < len(lb) else 0
    if whole and n % 1 > 1e-9:
        if math.floor(n) == 0:
            return {"n": 0, "fa": [], "fb": [], "stop": stop, "fractional": round(n, 2)}
        return {**_walk(la, lb, ma, mb, max_dollars, min_edge, math.floor(n), False), "stop": stop}
    return {"n": n, "fa": fa, "fb": fb, "stop": stop}


def _leg(m, side, fills, n):
    cost = sum(p * q for p, q in fills)
    avg = cost / n if n else (fills[0][0] if fills else None)
    fee = fills_fee(m, fills) if n else 0.0
    win = sum(payout(m, p) * q for p, q in fills)       # what this leg pays if its side wins
    return {"key": m.key, "venue": m.venue, "venue_name": m.venue_name or VENUE_NAMES.get(m.venue, m.venue),
            "text": m.text, "url": m.url, "close": m.close.isoformat() if m.close else None,
            "side": side, "count": int(round(n)), "avg": round(avg, 4) if avg else None,
            "limit": max((p for p, _ in fills), default=None), "cost": round(cost, 2), "fee": fee,
            "pays_if": "happens" if side == "yes" else "doesn't happen", "win": round(win, 2),
            "label": m.yes_label, "exchange": getattr(m, "exchange", None)}


def arb(A, B, books=None, max_dollars=50.0, min_edge=0.0, contracts=None, orientation=None):
    best = None
    for sa in ([orientation] if orientation else ["yes", "no"]):
        sb = other(sa)
        la, ka = ladder(A, sa, books)
        lb, kb = ladder(B, sb, books)
        if not la or not lb:
            continue
        pa, pb = la[0][0], lb[0][0]
        top = min(payout(A, pa), payout(B, pb)) - (pa + pb + fee_unit(A, pa) + fee_unit(B, pb))
        w = _walk(la, lb, A, B, max_dollars, min_edge, contracts)
        n = w["n"]
        legs = [_leg(A, sa, w["fa"], n), _leg(B, sb, w["fb"], n)]
        if not n:
            legs[0]["avg"], legs[1]["avg"] = pa, pb
        cost = sum(l["cost"] for l in legs)
        fees = sum(l["fee"] for l in legs)
        outcomes = _outcomes(legs, cost + fees)
        profit = min(outcomes.values()) if n else 0.0
        r = {"kind": "arb", "legs": legs, "contracts": int(round(n)), "cost": round(cost, 2), "fees": round(fees, 2),
             "money_in": round(cost + fees, 2), "outcomes": outcomes, "ev": round(profit, 2), "worst": round(profit, 2),
             "profit": round(profit, 2), "edge": round(profit / n, 4) if n else round(top, 4), "top_edge": round(top, 4),
             "roi": round(profit / (cost + fees), 4) if n and cost + fees else 0.0,
             "depth_known": ka and kb, "stop": w["stop"], "fractional": w.get("fractional"),
             "levels_used": (len(w["fa"]), len(w["fb"])), "hedge_pct": 1.0 if n else None,
             "top": {"a": la[0], "b": lb[0]}}
        if best is None or (r["profit"], r["top_edge"]) > (best["profit"], best["top_edge"]):
            best = r
    return best


def _outcomes(legs, money_in):
    happens = sum(l["win"] for l in legs if l["side"] == "yes") - money_in
    not_happens = sum(l["win"] for l in legs if l["side"] == "no") - money_in
    return {"happens": round(happens, 2), "doesnt": round(not_happens, 2)}


# ---------------------------------------------------------------- 2) mostly hedged
def hedged(A, B, q, max_loss=0.05, budget=50.0, books=None):
    """Best tilted hedge with worst case ≥ −max_loss of money in, using the fair probability q that it happens."""
    if q is None:
        return None
    best = None
    for sa in ("yes", "no"):
        sb = other(sa)
        la, _ = ladder(A, sa, books)
        lb, _ = ladder(B, sb, books)
        if not la or not lb:
            continue
        (ya, da), (yb, db) = la[0], lb[0]              # use the best price level only (sizes capped to it)
        # Orient as YES leg (pays if it happens) and NO leg.
        Y, ypx, yd, N, npx, nd = (A, ya, da, B, yb, db) if sa == "yes" else (B, yb, db, A, ya, da)
        a, b = ypx + fee_unit(Y, ypx), npx + fee_unit(N, npx)
        pA, pB = payout(Y, ypx), payout(N, npx)
        s = a / pA + b / pB
        if s < 1 or s > 1 / (1 - max_loss):          # s < 1 is pure arbitrage (handled above)
            continue
        y_lo = (1 - max_loss) / pA
        y_hi = (1 - b * (1 - max_loss) / pB) / a
        value_yes = q * pA / a > (1 - q) * pB / b
        y = y_hi if value_yes else y_lo
        n = (1 - a * y) / b
        ev_per_dollar = q * pA * y + (1 - q) * pB * n - 1
        if ev_per_dollar <= 0:
            continue
        C = budget
        if yd < BIG and y > 0:
            C = min(C, yd / y)
        if nd < BIG and n > 0:
            C = min(C, nd / n)
        cy, cn = math.floor(y * C), math.floor(n * C)
        if cy < 1 or cn < 1:
            continue
        legs = [_leg(Y, "yes", [(ypx, cy)], cy), _leg(N, "no", [(npx, cn)], cn)]
        cost = sum(l["cost"] for l in legs)
        fees = sum(l["fee"] for l in legs)
        money_in = cost + fees
        oc = _outcomes(legs, money_in)
        ev = q * oc["happens"] + (1 - q) * oc["doesnt"]
        worst = min(oc.values())
        if ev <= 0:
            continue
        r = {"kind": "hedged", "legs": legs, "contracts": cy + cn, "cost": round(cost, 2), "fees": round(fees, 2),
             "money_in": round(money_in, 2), "outcomes": oc, "ev": round(ev, 2), "worst": round(worst, 2),
             "profit": round(ev, 2), "edge": round(ev / money_in, 4), "roi": round(ev / money_in, 4),
             "hedge_pct": round(1 - max(0.0, -worst) / money_in, 4), "fair": round(q, 4),
             "value_side": "happens" if value_yes else "doesnt", "book_sum": round(s, 4),
             "depth_known": yd < BIG and nd < BIG, "top_edge": None, "stop": None}
        if best is None or r["ev"] > best["ev"]:
            best = r
    return best


# ---------------------------------------------------------------- 2b) unhedged value bet (one leg)
def value_bet(M, q, budget=50.0, books=None, min_ev=0.0):
    """Buy the side of one market that's cheap versus the fair price. Not hedged: you can lose it all.
    EV per $1 = q·payout/cost − 1 (or (1−q)·payout/cost − 1 for NO)."""
    if q is None:
        return None
    best = None
    for side, prob in (("yes", q), ("no", 1 - q)):
        la, known = ladder(M, side, books)
        if not la:
            continue
        px, depth = la[0]
        a = px + fee_unit(M, px)
        ev_per_dollar = prob * payout(M, px) / a - 1
        if ev_per_dollar <= min_ev:
            continue
        n = math.floor(min(budget / a, depth))
        if n < 1:
            continue
        leg = _leg(M, side, [(px, n)], n)
        money_in = leg["cost"] + leg["fee"]
        win = leg["win"] - money_in
        oc = {"happens": round(win if side == "yes" else -money_in, 2),
              "doesnt": round(-money_in if side == "yes" else win, 2)}
        ev = prob * win - (1 - prob) * money_in
        r = {"kind": "value", "legs": [leg], "contracts": n, "cost": leg["cost"], "fees": leg["fee"],
             "money_in": round(money_in, 2), "outcomes": oc, "ev": round(ev, 2), "worst": round(-money_in, 2),
             "profit": round(ev, 2), "edge": round(ev / money_in, 4), "roi": round(ev / money_in, 4),
             "hedge_pct": 0.0, "fair": round(q, 4), "value_side": "happens" if side == "yes" else "doesnt",
             "depth_known": known, "top_edge": None, "stop": None}
        if best is None or r["ev"] > best["ev"]:
            best = r
    return best


# ---------------------------------------------------------------- fair price
def fair_probability(markets, max_spread=0.15):
    """Consensus chance it happens: no-vig sportsbook odds where available, else each venue's
    mid-price (between what it costs to buy YES and to buy NO). One vote per venue; median wins."""
    by_venue = {}
    for m in markets:
        if m.fair is not None:
            p, spread = m.fair, 0.0
        elif m.yes_ask and m.no_ask:
            p, spread = (m.yes_ask + (1 - m.no_ask)) / 2, m.yes_ask + m.no_ask - 1
        else:
            continue
        if not (0 < p < 1):
            continue
        cur = by_venue.get(m.venue)
        if cur is None or spread < cur[2]:
            by_venue[m.venue] = (m.venue_name or m.venue, p, spread)
    good = [v for v in by_venue.values() if v[2] <= max_spread] or list(by_venue.values())
    if not good:
        return None, []
    q = median(p for _, p, _ in good)
    return round(q, 4), [{"venue": n, "prob": round(p, 3), "spread": round(s, 3)} for n, p, s in good]


# ---------------------------------------------------------------- 3) score
def days_until(dates, now):
    ds = [d for d in dates if d]
    if not ds:
        return None
    return max(1.0, (min(ds) - now).total_seconds() / 86400)


def score(opp, days, n_sources=2):
    """Expected yearly return (%) on the money you put in, scaled by confidence in the fair price.
    Returns (score, raw yearly %, confidence)."""
    days = days or 365.0
    money = opp["money_in"] or 1.0
    conf = 1.0 if opp["kind"] == "arb" else min(1.0, max(0.0, (n_sources - 1) / 3))
    yearly = opp["ev"] / money * 365 / days
    return round(yearly * conf * 100, 1), round(yearly * 100, 1), round(conf, 2)


# ---------------------------------------------------------------- grouping matched markets
class Clusters:
    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb

    def groups(self, max_size=40):
        out = {}
        for x in list(self.parent):
            out.setdefault(self.find(x), []).append(x)
        return [g for g in out.values() if 2 <= len(g) <= max_size]


def pair_key(a, b):
    return "||".join(sorted((a, b)))
