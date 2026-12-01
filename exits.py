"""
Early exit: is it better to sell both sides of a hedged position now than to wait for it to settle?

For a position with contracts n_j on legs j:
  money in      C = what you paid (prices + entry fees)
  hold value    H = what comes back at settlement in the WORST outcome (locked in for arbitrage)
                    = min over outcomes s of  Σ_j n_j · payout_j · [leg j pays in s]
  exit value    E = Σ_j (proceeds from selling n_j into the bids, level by level) − exit fees

  exit profit  = E − C (today)          hold profit = H − C (at settlement)
  Selling now is strictly better when E ≥ H  (same or more money, sooner).
  If C < E < H, selling gives up (H − E) to get the cash back now; worth it when that cash can earn more
  elsewhere: compare the hold's remaining yearly return (H/E − 1)·365/days_left with the best bet listed.

Bids come from the order books: someone offering NO at q is bidding 1 − q for YES (and vice versa).
"""
import math

import opps as O
from engine import ceil_cent

STRICT_MARGIN = 0.0          # E must beat H by at least this many dollars to say "sell now"


def bid_ladder(m, side, books):
    """Prices you can SELL `side` at, best first: [(price, size)]."""
    other = "no" if side == "yes" else "yes"
    b = books.get(m.key) if books else None
    if b and b.get(other) is not None:
        lad = [(round(1 - p, 4), q) for p, q in b[other] if p is not None and q]
        return sorted(lad, key=lambda x: -x[0]), True
    ask = m.no_ask if side == "yes" else m.yes_ask
    if ask is None or not (0 < ask < 1):
        return [], False
    size = m.no_size if side == "yes" else m.yes_size
    return [(round(1 - ask, 4), size if size and size > 0 else 1e9)], bool(size and size > 0)


def sell_fee(m, fills, buy_px):
    """Fee for selling these fills. Kalshi/Gemini/Polymarket/Robinhood charge their trading fee again;
    PredictIt keeps 10% of the profit on the sale."""
    if not fills:
        return 0.0
    if m.fee_model in ("pq", "rh"):
        return O.fills_fee(m, fills)
    if m.fee_model == "profit10":
        return ceil_cent(sum(0.10 * max(0.0, p - (buy_px or 0)) * q for p, q in fills))
    return 0.0


def _sell_walk(ladder, n):
    fills, left = [], n
    for p, q in ladder:
        if left <= 1e-9:
            break
        take = min(q, left)
        fills.append((p, take))
        left -= take
    return fills, left


def quote(trade, mk, books, best_yearly=None, now=None):
    """Exit math for one open trade. `mk` = current markets by key."""
    legs, E, missing, sellable_all = [], 0.0, [], True
    for l in trade["legs"]:
        n = float(l.get("filled") or 0)
        m = mk.get(l["key"])
        if n <= 0:
            continue
        if m is None:
            missing.append(l["venue_name"])
            continue
        lad, depth_known = bid_ladder(m, l["side"], books)
        fills, short = _sell_walk(lad, n)
        proceeds = sum(p * q for p, q in fills)
        fee = sell_fee(m, fills, l.get("avg") or l.get("limit"))
        if short > 1e-9:
            sellable_all = False
        E += proceeds - fee
        legs.append({"key": l["key"], "venue": l["venue"], "venue_name": l["venue_name"], "side": l["side"],
                     "text": l["text"], "url": l.get("url"), "held": n,
                     "best_bid": lad[0][0] if lad else None,
                     "avg_bid": round(proceeds / (n - short), 4) if n - short > 0 else None,
                     "worst_bid": fills[-1][0] if fills else None,
                     "proceeds": round(proceeds, 2), "fee": round(fee, 2), "unsold": round(short, 2),
                     "depth_known": depth_known, "close": m.close})
    C = float(trade.get("money_in") or 0)
    states = trade.get("states") or _pair_states(trade)
    pays = []
    for s in states:
        v = 0.0
        for l in trade["legs"]:
            n = float(l.get("filled") or 0)
            if n > 0 and s["label"] in (l.get("pays_in") or _pair_pays(l)):
                buy = l.get("avg") or l.get("limit") or 0
                v += n * (1 - 0.10 * (1 - buy) if l["venue"] == "predictit" else 1.0)
        pays.append(v)
    H = min(pays) if pays else 0.0
    probs = [s.get("prob") for s in states]
    H_exp = sum(p * v for p, v in zip(probs, pays)) if probs and all(p is not None for p in probs) else None
    closes = [l["close"] for l in legs if l["close"]]
    days = None
    if closes and now:
        days = max(0.5, (max(closes) - now).total_seconds() / 86400)
    out = {"E": round(E, 2), "H": round(H, 2), "H_exp": round(H_exp, 2) if H_exp is not None else None,
           "C": round(C, 2), "exit_profit": round(E - C, 2), "hold_profit": round(H - C, 2),
           "days_left": round(days, 1) if days else None, "legs": legs, "missing": missing,
           "sellable_all": sellable_all, "manual": [l["venue_name"] for l in legs if l["venue"] not in ("kalshi", "poly", "gemini")]}
    locked = trade.get("kind") in ("arb", "multi-arb")
    hold_ref = H if locked or H_exp is None else H_exp
    out["hold_value"] = round(hold_ref, 2)
    out["hold_yearly"] = None
    if days and E > 0 and hold_ref > E:
        out["hold_yearly"] = round(((hold_ref / E) - 1) * 365 / days * 100, 1)
    if missing or not legs:
        out.update(verdict="unknown", reason="Some of these markets aren't being priced right now.")
    elif not sellable_all:
        out.update(verdict="hold", reason="Not enough buyers to sell everything at once right now.")
    elif E >= hold_ref + STRICT_MARGIN:
        out.update(verdict="sell", reason=f"Selling now returns {money(E)} vs {money(hold_ref)} if you hold"
                                          f"{' (locked in)' if locked else ' (expected)'} — more money, sooner.")
    elif E > C and best_yearly and out["hold_yearly"] is not None and best_yearly > 2 * out["hold_yearly"] \
            and (E - C) >= 0.25:
        out.update(verdict="redeploy", reason=f"You can sell for a {money(E - C)} profit today. Holding earns the "
                   f"remaining {money(hold_ref - E)} ≈ {out['hold_yearly']:.0f}%/yr, while the best bet listed now "
                   f"scores {best_yearly:.0f}%/yr.")
    else:
        why = (f"selling now gets {money(E)}, less than the {money(C)} you put in" if E <= C else
               f"selling now gets {money(E)}, holding gets {money(hold_ref)}")
        out.update(verdict="hold", reason="Hold: " + why + ".")
    return out


def _pair_states(trade):
    return [{"label": "happens", "prob": trade.get("fair")},
            {"label": "doesnt", "prob": (1 - trade["fair"]) if trade.get("fair") is not None else None}]


def _pair_pays(l):
    return ["happens"] if l["side"] == "yes" else ["doesnt"]


def money(x):
    return ("-$" if x < 0 else "$") + f"{abs(x):,.2f}"
