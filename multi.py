"""
Multi-bet (3+ legs) arbitrage and hedged bets across one event with several possible winners.

A "family" is one real-world event whose outcomes can't both happen (e.g. "2028 Republican nominee":
Vance / Rubio / DeSantis / …), offered on several venues. Every outcome can be bought as
YES (pays $1 if that outcome wins) or NO (pays $1 if it doesn't) on any venue that lists it.
Unless the list is known to be complete (it has an "Other / Field / Anyone else" outcome AND every
listed outcome is present), an extra "None of these" state is added: someone not listed wins.

The search is a linear program over how many contracts to buy of every instrument:
  money in        C = Σ_j c_j·x_j                (c_j = price + up-front fee, per contract)
  payoff in state k  = Σ_j payout_j·x_j·[j pays in k]
  arbitrage:  maximise t  with  payoff_k − C ≥ t  for every state k        (locked-in profit)
  hedged:     maximise Σ_k q_k·payoff_k − C  with  payoff_k ≥ (1 − L)·C  for every k
              (worst case loses at most L of the money in; q = fair probabilities)
Contracts are then rounded down to whole numbers and everything is re-checked with exact fees.
"""
import math
import re
from dataclasses import dataclass, field

import numpy as np
from scipy.optimize import linprog

import opps as O

OTHER_RE = re.compile(r"\b(other|others|field|anyone else|none of|someone else|any other)\b", re.I)
REF_ORDER = ("kalshi", "predictit", "gemini")
NONE_LABEL = "None of these"


# ---------------------------------------------------------------- families
@dataclass
class Outcome:
    label: str
    ref: object                       # the reference-event market (engine.Mkt)
    members: list = field(default_factory=list)   # every market (incl. ref) that is this same outcome

    @property
    def key(self):
        return self.ref.key


@dataclass
class Family:
    ref_event: str
    ref_venue: str
    outcomes: list
    exhaustive: bool
    events: set = field(default_factory=set)

    @property
    def venues(self):
        return sorted({m.venue for o in self.outcomes for m in o.members})

    @property
    def markets(self):
        return [m for o in self.outcomes for m in o.members]


def event_of(m):
    ev = getattr(m, "event", None)
    if ev:
        return f"{m.venue}:{ev}"
    if m.venue == "kalshi":
        return "kalshi:" + m.id.rsplit("-", 1)[0]
    if m.venue in ("predictit", "poly"):
        q = m.text.split(" — ")[0].strip().lower()
        return f"{m.venue}:{q}|{m.close.date().isoformat()}" if getattr(m, "close", None) else f"{m.venue}:{q}"
    return None


class _UF:
    def __init__(self):
        self.p = {}

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[ra] = rb


def build_families(markets, clusters, exclusive_events, event_sizes=None):
    """markets: {key: Mkt}; clusters: lists of market keys that are the same outcome on different venues;
    exclusive_events: event keys (as returned by event_of, e.g. "kalshi:KXPRESNOMR-28") whose outcomes
    are mutually exclusive; event_sizes: optional {event key: total number of outcomes listed}. An outcome
    list is only treated as complete when it has an "Other/Field" outcome and, if event_sizes is given,
    every listed outcome is present in `markets`. Returns a list of Family."""
    exclusive_events = set(exclusive_events or ())
    ev_keys = {}
    for k, m in markets.items():
        e = event_of(m)
        if e:
            ev_keys.setdefault(e, []).append(k)
    cl_of = {}
    for i, c in enumerate(clusters):
        for k in c:
            if k in markets:
                cl_of.setdefault(k, set()).add(i)
    uf = _UF()
    for e in ev_keys:
        uf.find(e)
    for c in clusters:
        evs = [event_of(markets[k]) for k in c if k in markets]
        evs = [e for e in evs if e]
        for a in evs[1:]:
            uf.union(evs[0], a)
    comps = {}
    for e in ev_keys:
        comps.setdefault(uf.find(e), set()).add(e)

    out = []
    for evs in comps.values():
        if len(evs) < 2:
            continue                                      # nothing on another venue to combine with
        cands = [e for e in evs if e in exclusive_events and e.split(":", 1)[0] in REF_ORDER]
        if not cands:
            continue
        rank = {v: i for i, v in enumerate(REF_ORDER)}

        def matched(e):
            return sum(1 for k in ev_keys[e] if k in cl_of)
        cands.sort(key=lambda e: (rank[e.split(":", 1)[0]], -matched(e), -len(ev_keys[e])))
        fam = _family_from(cands[0], evs, ev_keys, markets, clusters, cl_of, event_sizes)
        if fam:
            out.append(fam)
    return out


def _family_from(ref_ev, evs, ev_keys, markets, clusters, cl_of, event_sizes):
    ref_venue = ref_ev.split(":", 1)[0]
    ref_keys = sorted(ev_keys[ref_ev])
    if len(ref_keys) < 2:
        return None
    owner = {}                                            # non-ref market key -> outcome index
    outcomes = []
    for i, rk in enumerate(ref_keys):
        m = markets[rk]
        members = [m]
        for ci in cl_of.get(rk, ()):
            for k in clusters[ci]:
                if k == rk or k not in markets:
                    continue
                mm = markets[k]
                if event_of(mm) == ref_ev:
                    return None                           # two reference outcomes in one cluster: ambiguous
                if mm.venue == ref_venue:
                    continue
                if k in owner and owner[k] != i:
                    return None                           # one market claimed by two outcomes: ambiguous
                if k not in owner:
                    owner[k] = i
                    members.append(mm)
        # one market per venue per outcome (keep the first; extra copies add nothing safe)
        seen, uniq = set(), []
        for mm in members:
            if mm.venue not in seen:
                seen.add(mm.venue)
                uniq.append(mm)
        label = (m.yes_label if m.yes_label and m.yes_label.lower() != "yes" else m.text.split(" — ")[-1]).strip()
        outcomes.append(Outcome(label=label, ref=m, members=uniq))
    if not any(len(o.members) > 1 for o in outcomes):
        return None
    has_other = any(OTHER_RE.search(o.label) for o in outcomes)
    complete = event_sizes is not None and event_sizes.get(ref_ev) == len(ref_keys)
    return Family(ref_event=ref_ev, ref_venue=ref_venue, outcomes=outcomes,
                  exhaustive=bool(has_other and complete), events=set(evs))


# ---------------------------------------------------------------- fair prices
def fair_for_family(family):
    """{outcome key: consensus probability}, listed outcomes summing to ≤ 1 (exactly 1 if exhaustive)."""
    q = {}
    for o in family.outcomes:
        p, _ = O.fair_probability(o.members)
        if p is None:
            m = o.ref
            if m.yes_ask is not None and m.no_ask is not None:
                p = (m.yes_ask + 1 - m.no_ask) / 2
            elif m.yes_ask is not None:
                p = m.yes_ask
        q[o.key] = max(0.0, min(1.0, p or 0.0))
    s = sum(q.values())
    if s > 0 and (s > 1 or family.exhaustive):
        q = {k: v / s for k, v in q.items()}
    return q


# ---------------------------------------------------------------- optimiser
def _instruments(family, books):
    inst = []
    for i, o in enumerate(family.outcomes):
        for m in o.members:
            for side in ("yes", "no"):
                lad, known = O.ladder(m, side, books)
                if not lad:
                    continue
                px, depth = lad[0]
                if px is None or not (0 < px < 1):
                    continue
                inst.append({"i": i, "m": m, "side": side, "px": px, "depth": depth, "known": known,
                             "c": px + O.fee_unit(m, px), "pay": O.payout(m, px)})
    return inst


def _pays(inst, k, n_out):
    """Does instrument pay in state k? (state n_out = 'none of the listed')."""
    if inst["side"] == "yes":
        return k == inst["i"]
    return k != inst["i"]


def optimize(family, fair_probs, mode="arb", max_loss=0.05, budget=50.0, books=None, min_legs=3):
    """mode 'arb': locked-in profit in every state. mode 'hedged': best expected value with the worst case
    losing at most max_loss of the money in. Returns a result dict (see module doc) or None."""
    n = len(family.outcomes)
    states = list(range(n)) + ([] if family.exhaustive else [n])
    inst = _instruments(family, books)
    if len(inst) < min_legs:
        return None
    J = len(inst)
    c = np.array([x["c"] for x in inst])
    A = np.array([[x["pay"] if _pays(x, k, n) else 0.0 for x in inst] for k in states])   # payoff per state
    ub = [min(x["depth"], budget / x["c"]) for x in inst]
    q = _state_probs(family, fair_probs)

    if mode == "arb":
        # vars [x_1..x_J, t]; maximise t
        obj = np.zeros(J + 1); obj[-1] = -1.0
        A_ub = [np.append(c - A[r], 1.0) for r in range(len(states))]      # t − (payoff_k − C) ≤ 0
        A_ub.append(np.append(c, 0.0)); b_ub = [0.0] * len(states) + [budget]
        res = linprog(obj, A_ub=np.array(A_ub), b_ub=b_ub,
                      bounds=[(0, u) for u in ub] + [(None, None)], method="highs")
        if res.status != 0 or -res.fun <= 1e-6:
            return None
        x = res.x[:J]
    else:
        L = max(0.0, min(0.99, max_loss))
        qs = np.array([q[k] for k in states])
        ev_coef = qs @ A - c                                                  # EV per contract of each instrument
        A_ub = [(1 - L) * c - A[r] for r in range(len(states))]               # (1−L)·C − payoff_k ≤ 0
        A_ub.append(c); A_ub.append(-c)
        b_ub = [0.0] * len(states) + [budget, -1.0]
        res = linprog(-ev_coef, A_ub=np.array(A_ub), b_ub=b_ub, bounds=[(0, u) for u in ub], method="highs")
        if res.status != 0 or -res.fun <= 1e-6:
            return None
        x = res.x
    return _finish(family, inst, x, states, q, mode, max_loss, budget, min_legs)


def _state_probs(family, fair_probs):
    n = len(family.outcomes)
    q = {i: float(fair_probs.get(o.key, 0.0)) for i, o in enumerate(family.outcomes)}
    if not family.exhaustive:
        q[n] = max(0.0, 1.0 - sum(q.values()))
    s = sum(q.values())
    return {k: v / s for k, v in q.items()} if s > 0 else q


def _evaluate(family, inst, counts, states, q):
    n = len(family.outcomes)
    legs, used = [], []
    for x, cnt in zip(inst, counts):
        if cnt >= 1:
            leg = O._leg(x["m"], x["side"], [(x["px"], cnt)], cnt)
            out_ = family.outcomes[x["i"]]
            leg["outcome"] = out_.label
            leg["state_i"] = x["i"]
            # Matched by wording to another site's outcome (an assumption the user should check)?
            if x["m"] is not out_.ref:
                leg["matched_to"] = {"venue_name": out_.ref.venue_name or O.VENUE_NAMES.get(out_.ref.venue, out_.ref.venue),
                                     "text": out_.ref.text, "label": out_.ref.yes_label}
            legs.append(leg)
            used.append((x, cnt))
    if not legs:
        return None
    cost = sum(l["cost"] for l in legs)
    fees = sum(l["fee"] for l in legs)
    money_in = cost + fees
    profit = {}
    for k in states:
        pay = sum(x["pay"] * cnt for x, cnt in used if _pays(x, k, n))
        profit[k] = pay - money_in
    return legs, used, cost, fees, money_in, profit


def _finish(family, inst, x, states, q, mode, max_loss, budget, min_legs):
    n = len(family.outcomes)
    counts = [math.floor(v + 1e-6) if v >= 1 - 1e-6 else 0 for v in x]
    ev_ = _evaluate(family, inst, counts, states, q)
    if not ev_:
        return None
    legs, used, cost, fees, money_in, profit = ev_
    if len(legs) < min_legs or money_in <= 0:
        return None
    worst = min(profit.values())
    ev = sum(q[k] * profit[k] for k in states)
    if mode == "arb":
        if worst < max(0.01, 0.005 * money_in):
            return None
        kind = "multi-arb"
    else:
        if worst < -max_loss * money_in - 1e-9 or ev <= 0:
            return None
        kind = "multi-arb" if worst >= max(0.01, 0.005 * money_in) else "multi-hedged"
    if money_in > budget + 0.01:
        return None
    label = {i: o.label for i, o in enumerate(family.outcomes)}
    label[n] = NONE_LABEL
    st = [{"label": label[k], "prob": round(q[k], 4), "profit": round(profit[k], 2)} for k in states]
    # Which states each leg pays in, and how much it pays there (for the "check the math" table).
    for leg, (xx, cnt) in zip(legs, used):
        leg["pays_in"] = [label[k] for k in states if _pays(xx, k, n)]
        leg["pays_amt"] = round(xx["pay"] * cnt, 2)
    locked = kind == "multi-arb"
    return {
        "kind": kind, "legs": legs, "contracts": int(sum(cnt for _, cnt in used)),
        "cost": round(cost, 2), "fees": round(fees, 2), "money_in": round(money_in, 2),
        "outcomes": {s["label"]: s["profit"] for s in st},
        "ev": round(ev, 2), "worst": round(worst, 2), "profit": round(worst if locked else ev, 2),
        "edge": round((worst if locked else ev) / money_in, 4), "roi": round((worst if locked else ev) / money_in, 4),
        "hedge_pct": round(1 - max(0.0, -worst) / money_in, 4),
        "fair": {label[k]: round(q[k], 4) for k in states},
        "depth_known": all(x["known"] for x, _ in used),
        "top_edge": None, "stop": None,
        "states": st, "chance": round(sum(s["prob"] for s in st if s["profit"] > 0), 4),
        "family": family.ref_event, "exhaustive": family.exhaustive,
        "event": family.outcomes[0].ref.text.split(" — ")[0],
    }


def search(families, budget=50.0, max_loss=0.05, books=None, hedged=True):
    """Convenience: every multi-arb (and, if hedged, multi-hedged) result across families."""
    out = []
    for f in families:
        q = fair_for_family(f)
        r = optimize(f, q, "arb", 0.0, budget, books)
        if r:
            out.append(r)
            continue
        if hedged and max_loss > 0:
            r = optimize(f, q, "hedged", max_loss, budget, books)
            if r:
                out.append(r)
    return out
