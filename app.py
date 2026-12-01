#!/usr/bin/env python3
"""
Arb Scanner — compares Kalshi, Polymarket US, PredictIt and (with a free Odds API key)
~25 US sportsbooks plus the Novig and ProphetX exchanges.

Run:  python app.py          (real data)
      python app.py --demo   (fake markets and fake money, to try it out)
Then open http://127.0.0.1:8765 (it opens automatically).
"""
import argparse, copy, itertools, json, os, secrets, threading, time, traceback, uuid, webbrowser
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, abort, jsonify, make_response, redirect, request, send_from_directory

import engine
import opps as O
import phone
import tunnel
import venues
import gemini
import robinhood
import links
import exits
import multi
from brokers import BrokerError, DemoClient, KalshiClient, PolyUSClient

HERE = Path(__file__).parent
DATA = Path.home() / ".arb-scanner"
PORT = 8765

DEFAULT_SETTINGS = {
    "scan_seconds": 30,           # price refresh interval
    "max_dollars": 50.0,          # most you'll put into one trade (all legs together)
    "min_similarity": 0.55,       # how close two questions must read to be suggested as a match
    "max_close_gap_days": 14,
    "live_trading": False,        # off = paper trades only
    # --- what counts as "worth it"
    "max_loss_pct": 5.0,          # hedge level: worst case may lose at most this % (0 = arbitrage only)
    "include_value": False,       # also show unhedged value bets (can lose 100%)
    "min_profit": 0.25,           # expected profit in $ at your trade size
    "min_return": 5.0,            # expected yearly return %, after confidence
    "max_days": 400,              # only show bets that pay out within this many days
    "sort": "soonest",            # "soonest" | "score" | "profit"
    "hide_sports": False,
    "robinhood_gold": False,      # Robinhood Gold halves Robinhood's commission (10% → 5% of p·(1−p))
    "venues": {"kalshi": True, "poly": True, "predictit": True, "gemini": True, "robinhood": True,
               "sportsbooks": False, "novig": False, "prophetx": False},
    # --- The Odds API
    "odds_api_key": "",
    "odds_sports": [],
    "odds_refresh_hours": 12,
    # --- phone & notifications
    "phone_access": False,        # secure link so your phone can open the app from anywhere (login required)
    "notify_enabled": False,      # push alerts through the ntfy app
    "notify_min_chance": 70.0,    # only alert when the chance of ending in profit is at least this %
    "notify_min_profit": 0.50,    # ...and expected profit is at least this many $
    "notify_topic": "",
    "settings_version": 3,
}

AUTO_VENUES = {"kalshi", "poly", "gemini"}          # venues this app can place orders on
SUSPICIOUS_EDGE = 0.08                    # arbitrage bigger than this almost always = mismatched markets
SUSPICIOUS_FAIR_GAP = 0.25                # value bet priced this far from fair = probably mismatched

app = Flask(__name__, static_folder=None)
TOKEN = secrets.token_urlsafe(24)
LOCK = threading.RLock()
DEMO = False


# ================================================================== storage
def _load(name, default):
    try:
        return json.loads((DATA / name).read_text())
    except Exception:
        return copy.deepcopy(default)


def _save(name, obj):
    DATA.mkdir(parents=True, exist_ok=True)
    p = DATA / name
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str))
    os.chmod(tmp, 0o600)
    tmp.replace(p)


def _settings():
    st = {**DEFAULT_SETTINGS, **_load("settings.json", {})}
    st["venues"] = {**DEFAULT_SETTINGS["venues"], **(st.get("venues") or {})}
    if st.get("settings_version", 1) < 2:
        st["max_close_gap_days"] = 14
    st["settings_version"] = 3
    return st


def _pairs():
    """Confirmed / rejected market pairs. Older versions stored 'KALSHI_TICKER|poly-slug'."""
    p = _load("pairs.json", {"confirmed": {}, "rejected": []})
    fix = lambda pid: pid if "||" in pid else O.pair_key("kalshi:" + pid.partition("|")[0], "poly:" + pid.partition("|")[2])
    return {"confirmed": {fix(k): v for k, v in p.get("confirmed", {}).items()},
            "rejected": [fix(k) for k in p.get("rejected", [])]}


S = {
    "settings": _settings(),
    "pairs": _pairs(),
    "trades": _load("trades.json", []),
    "creds": _load("credentials.json", {}),
    "clients": {"kalshi": None, "poly": None, "gemini": None},
    "acct_err": {"kalshi": None, "poly": None, "gemini": None},
    "excl": set(),          # event keys (multi.event_of format) where exactly one outcome wins
    "ev_sizes": {},         # event key -> number of outcomes listed
    "mk": {},              # "venue:id" -> Mkt, only markets that are part of a matched group
    "clusters": [],        # lists of market keys that look like the same outcome
    "sim": {},             # pair key -> text similarity
    "books": {},           # market key -> (time, full order book) for Kalshi / Polymarket
    "opps": [], "near": [],
    "odds": {"mk": [], "ts": 0, "remaining": None, "error": None, "sports": []},
    "pi_ts": 0,
    "rh_err": None,
    "exits": {},            # trade id -> early-exit math (see exits.py)
    "scan": {"status": "starting", "last": None, "error": None, "counts": {}, "seconds": 0, "progress": None},
    "discovered": 0,
    "phone": _load("phone.json", {}),
    "notify": _load("notify.json", {}),
    "bound": "127.0.0.1",
}
AUTH = phone.Auth(S["phone"])
TUNNEL = None   # created in main, once the port and data folder are known
LINKS = None    # link checker (not used in demo mode: demo links are fake)
NOTIFIER = phone.Notifier(S["notify"])
WAKE = threading.Event()
FORCE_DISCOVER = threading.Event()
DISCOVER_EVERY = 60 * 60


def connect_from_saved():
    if DEMO:
        S["clients"] = {"kalshi": DemoClient("kalshi"), "poly": DemoClient("poly"), "gemini": DemoClient("gemini")}
        return
    c = S["creds"]
    for venue, cls, a, b in (("kalshi", KalshiClient, "key_id", "private_key"),
                             ("poly", PolyUSClient, "key_id", "secret_key"),
                             ("gemini", gemini.GeminiClient, "api_key", "api_secret")):
        if c.get(venue):
            try:
                S["clients"][venue] = cls(c[venue][a], c[venue][b])
                S["acct_err"][venue] = None
            except BrokerError as e:
                S["acct_err"][venue] = str(e)


def venue_group(venue):
    if venue in ("kalshi", "poly", "predictit", "gemini", "robinhood"):
        return venue
    book = venue.split(":", 1)[1] if ":" in venue else venue
    return book if book in ("novig", "prophetx") else "sportsbooks"


def usable(venue):
    return bool(S["settings"]["venues"].get(venue_group(venue)))


def _progress(msg):
    with LOCK:
        S["scan"]["progress"] = msg


# ================================================================== discovery
def fetch_odds_if_due(force=False):
    st = S["settings"]
    key, sports = st.get("odds_api_key"), st.get("odds_sports") or []
    if DEMO or not key or not sports:
        return
    due = time.time() - S["odds"]["ts"] > st["odds_refresh_hours"] * 3600
    if not (due or force):
        return
    _progress(f"Loading sportsbook odds for {len(sports)} sport(s)…")
    try:
        outright = {s["key"] for s in S["odds"]["sports"] if s.get("has_outrights")}
        mk, rem = venues.fetch_odds(key, sports, outright)
        S["odds"].update(mk=mk, ts=time.time(), remaining=rem, error=None)
    except venues.OddsAPIError as e:
        S["odds"].update(error=str(e), ts=time.time())
    except Exception as e:
        S["odds"].update(error=f"{type(e).__name__}: {e}", ts=time.time())


def discover():
    st = S["settings"]
    if DEMO:
        kalshi, poly, pi, odds_mk = engine.demo_markets_all()
    else:
        poly = engine.fetch_poly(progress=_progress)
        kalshi = engine.fetch_kalshi(progress=lambda m: _progress(m + f" (Polymarket: {len(poly):,} loaded)"))
        _progress("Loading PredictIt…")
        try:
            pi = venues.fetch_predictit()
            S["pi_ts"] = time.time()
        except Exception:
            pi = []
        fetch_odds_if_due(force=not S["odds"]["mk"])
        odds_mk = S["odds"]["mk"]
    gem = []
    if not DEMO and S["settings"]["venues"].get("gemini", True):
        try:
            gem = gemini.fetch_gemini(progress=_progress)
        except Exception as e:
            print("Gemini:", e)

    rh = []
    if not DEMO and S["settings"]["venues"].get("robinhood", True):
        cache = DATA / "robinhood_cache.json"
        try:
            rh, problem = robinhood.fetch_robinhood(gold=st.get("robinhood_gold"), progress=_progress)
            S["rh_err"] = problem
            try:
                robinhood.save_cache(cache, rh)
            except Exception:
                pass
        except Exception as e:
            # Robinhood's site sometimes refuses automated requests for a while. Keep using the last good
            # list of contracts; their prices still refresh through Robinhood's quotes API every scan.
            rh, saved = robinhood.load_cache(cache, st.get("robinhood_gold"))
            when = time.strftime("%I:%M %p %b %d", time.localtime(saved)) if saved else None
            S["rh_err"] = (f"Robinhood's site didn't answer this time ({e}). "
                           + (f"Using the {len(rh):,} contracts loaded at {when}; prices still update."
                              if rh else "Will try again at the next full scan."))
            print("Robinhood:", e)
    elif DEMO:
        rh = engine.demo_robinhood()

    # One representative per sportsbook outcome group for text matching; its siblings join it after.
    groups = {}
    for m in odds_mk:
        groups.setdefault(m.group, []).append(m)
    reps = [g[0] for g in groups.values()]

    _progress(f"Matching {len(kalshi):,} Kalshi · {len(poly):,} Polymarket · {len(pi):,} PredictIt · "
              f"{len(gem):,} Gemini · {len(rh):,} Robinhood · {len(reps):,} sportsbook lines…")
    ms, md = st["min_similarity"], st["max_close_gap_days"]
    matched = []
    steps = [(a, b) for a, b in ((kalshi, poly), (kalshi, pi), (poly, pi), (kalshi, gem), (gem, poly), (gem, pi),
                                 (kalshi, rh), (poly, rh), (rh, pi), (gem, rh),
                                 (kalshi, reps), (poly, reps), (gem, reps), (rh, reps)) if a and b]
    for i, (a, b) in enumerate(steps, 1):
        _progress(f"Matching markets across sites… step {i} of {len(steps)} "
                  f"({a[0].venue_name or engine.VENUE_NAMES.get(a[0].venue, a[0].venue)} ↔ "
                  f"{b[0].venue_name or engine.VENUE_NAMES.get(b[0].venue, b[0].venue)})")
        matched += engine.match(a, b, ms, md)

    rejected = set(S["pairs"]["rejected"])
    C = O.Clusters()
    sim, keep = {}, {}
    for a, b, s in matched:
        pk = O.pair_key(a.key, b.key)
        if pk in rejected:
            continue
        C.union(a.key, b.key)
        sim[pk] = round(s, 2)
        keep[a.key], keep[b.key] = a, b
    for g in groups.values():
        if len(g) > 1:
            for m in g:
                C.union(g[0].key, m.key)
                keep[m.key] = m
            for x, y in itertools.combinations(g, 2):
                sim[O.pair_key(x.key, y.key)] = 1.0
    everything = {m.key: m for m in itertools.chain(kalshi, poly, pi, gem, rh, odds_mk)}
    for pk in S["pairs"]["confirmed"]:
        a, b = pk.split("||")
        if a in everything and b in everything:
            C.union(a, b)
            keep[a], keep[b] = everything[a], everything[b]
    clusters = [g for g in C.groups() if len({everything[k].venue for k in g if k in everything}) >= 2]
    # Robinhood's long-dated contracts carry a "latest possible" expiry; the matched market's date is
    # the real payout estimate for the same event.
    for g in clusters:
        ms_ = [everything[k] for k in g if k in everything]
        dates = [m.close for m in ms_ if m.close and not getattr(m, "close_loose", False)]
        for m in ms_:
            if getattr(m, "close_loose", False) and dates and min(dates) < m.close:
                m.close = min(dates)

    # Multi-bet families: every outcome of each event that has a matched outcome, plus which events are
    # "exactly one outcome wins" (Kalshi says so per event; PredictIt multi-contract markets; Gemini categorical).
    by_event = {}
    for m in itertools.chain(kalshi, pi, gem, rh):
        ek = multi.event_of(m)
        if ek:
            by_event.setdefault(ek, []).append(m)
    linked = {multi.event_of(everything[k]) for g in clusters for k in g if k in everything}
    linked = {e for e in linked if e in by_event and len(by_event[e]) >= 2}
    excl = set()
    if DEMO:
        excl = {e for e in linked if e.startswith(("kalshi:KXDEMO", "predictit:"))}
    else:
        _progress(f"Checking {len(linked)} multi-outcome events…")
        kx = engine.kalshi_exclusive([e.split(":", 1)[1] for e in linked if e.startswith("kalshi:")])
        excl |= {"kalshi:" + t for t in kx}
        excl |= {e for e in linked if not e.startswith("kalshi:") and getattr(by_event[e][0], "exclusive", False)}
    for e in excl:
        for m in by_event[e]:
            keep[m.key] = m
    with LOCK:
        S["excl"] = excl
        S["ev_sizes"] = {e: len(by_event[e]) for e in excl}
        S["mk"] = {k: keep[k] for g in clusters for k in g if k in keep}
        for e in excl:
            for m in by_event[e]:
                S["mk"][m.key] = m
        for k in held_keys():
            if k in everything:
                S["mk"].setdefault(k, everything[k])   # keep your open positions priced
        S["clusters"] = clusters
        S["sim"] = sim
        S["discovered"] = time.time()
        S["scan"]["counts"] = {"kalshi": len(kalshi), "poly": len(poly), "predictit": len(pi), "gemini": len(gem), "robinhood": len(rh),
                               "sportsbook": len(reps), "groups": len(clusters), "families": len(excl)}


def refresh_prices():
    if DEMO:
        return
    with LOCK:
        keys = list(S["mk"])
    k_ids = [k.split(":", 1)[1] for k in keys if k.startswith("kalshi:")]
    p_ids = [k.split(":", 1)[1] for k in keys if k.startswith("poly:")]
    fresh = {}
    for venue, q in (("kalshi", engine.kalshi_quotes(k_ids)), ("poly", engine.poly_quotes(p_ids))):
        fresh.update({f"{venue}:{i}": m for i, m in q.items()})
    g_ids = [k.split(":", 1)[1] for k in keys if k.startswith("gemini:")]
    if g_ids:
        try:
            fresh.update({f"gemini:{i}": m for i, m in gemini.gemini_quotes(g_ids).items()})
        except Exception:
            pass
    r_ids = {k.split(":", 1)[1]: S["mk"][k] for k in keys if k.startswith("robinhood:") and k in S["mk"]}
    if r_ids:
        try:
            fresh.update({f"robinhood:{i}": m for i, m in robinhood.robinhood_quotes(r_ids).items()})
        except Exception:
            pass
    if time.time() - S["pi_ts"] > 65 and any(k.startswith("predictit:") for k in keys):
        try:
            fresh.update({m.key: m for m in venues.fetch_predictit()})
            S["pi_ts"] = time.time()
        except Exception:
            pass
    before = S["odds"]["ts"]
    fetch_odds_if_due()
    if S["odds"]["ts"] != before:
        fresh.update({m.key: m for m in S["odds"]["mk"]})
    with LOCK:
        for k in list(S["mk"]):
            if k in fresh:
                S["mk"][k] = fresh[k]
            elif k.split(":")[0] in ("kalshi", "poly", "gemini", "robinhood"):
                S["mk"].pop(k)             # closed or settled



def books_for(keys):
    """Full order books for Kalshi / Polymarket markets (demo: from the fake top quotes)."""
    out = {}
    for k in keys:
        m = S["mk"].get(k)
        if not m or m.venue not in AUTO_VENUES:
            continue
        try:
            if DEMO:
                out[k] = engine.book_from_top(m)
            elif m.venue == "kalshi":
                out[k] = engine.kalshi_book(m.id)
            elif m.venue == "gemini":
                b = gemini.gemini_book(m.id, m)
                if b.get("depth_known"):
                    out[k] = b
            else:
                out[k] = engine.poly_book(m.id)
        except Exception:
            continue
    return out


def fresh_books():
    now = time.time()
    ttl = max(120, 3 * S["settings"]["scan_seconds"])
    return {k: b for k, (t, b) in S["books"].items() if now - t < ttl}


# ================================================================== opportunities
def build_opps(books):
    """Every arbitrage / hedged / value bet across every matched group, scored. Filters apply later."""
    st = S["settings"]
    now = datetime.now(timezone.utc)
    L = max(0.0, min(0.99, st["max_loss_pct"] / 100))
    budget = st["max_dollars"]
    conf_pairs, rej = S["pairs"]["confirmed"], set(S["pairs"]["rejected"])
    out, near = [], []
    for g in S["clusters"]:
        ms = [S["mk"][k] for k in g if k in S["mk"]]
        if len(ms) < 2:
            continue
        q, sources = O.fair_probability(ms)
        g_dates = [m.close for m in ms]
        sport = any(m.sport for m in ms)
        for A, B in itertools.combinations(ms, 2):
            if A.venue == B.venue:
                continue
            pk = O.pair_key(A.key, B.key)
            if pk in rej:
                continue
            same, _why = engine.same_bet(A, B)
            if not same:
                continue          # different kind of bet (closest vs winner, finalist vs champion, other state…)
            cands = [O.arb(A, B, books, budget, 0.005)]
            if L > 0:
                cands.append(O.hedged(A, B, q, L, budget, books))
            for r in cands:
                if not r:
                    continue
                if r["kind"] == "arb" and r["profit"] <= 0:
                    if r["top_edge"] is not None and r["top_edge"] > -0.03:
                        near.append(_decorate(r, A, B, pk, q, sources, g_dates, sport, now))
                    continue
                out.append(_decorate(r, A, B, pk, q, sources, g_dates, sport, now))
        if st["include_value"]:
            for M in ms:
                others = [m for m in ms if m.venue != M.venue]
                q_ex, src_ex = O.fair_probability(others)
                if len(src_ex) < 2:
                    continue                      # need at least two other venues to call it "cheap"
                v = O.value_bet(M, q_ex, budget, books, 0.02)
                if v:
                    out.append(_decorate(v, M, None, None, q_ex, src_ex, g_dates, sport, now))
    out += build_multi(books, L, budget, now)
    out.sort(key=lambda o: -o["score"])
    near.sort(key=lambda o: -(o["top_edge"] or -1))
    return out, near[:20]


def families():
    return multi.build_families(S["mk"], S["clusters"], S["excl"], S["ev_sizes"])


def build_multi(books, L, budget, now, only=None):
    """3+ bets across several outcomes and venues of one event (see multi.py)."""
    out = []
    for f in families():
        if only and f.ref_event != only:
            continue
        if any(not same_ok(o) for o in f.outcomes):
            continue
        q = multi.fair_for_family(f)
        r = multi.optimize(f, q, "arb", 0.0, budget, books)
        if not r and L > 0:
            r = multi.optimize(f, q, "hedged", L, budget, books)
        if r:
            out.append(_decorate_multi(r, f, now))
    return out


def same_ok(outcome):
    """Every market grouped under one outcome must pass the same-bet check against the reference."""
    for m in outcome.members:
        if m is not outcome.ref and not engine.same_bet(outcome.ref, m)[0]:
            return False
    return True


def _decorate_multi(r, f, now):
    days = O.days_until([m.close for m in f.markets], now)
    n_src = len({m.venue for m in f.markets})
    sc, yearly, conf = O.score({**r, "kind": "arb" if r["kind"] == "multi-arb" else "hedged"}, days, n_src)
    venues_ = [l["venue"] for l in r["legs"]]
    oid = f"multi|{f.ref_event}|"
    used = {l["key"] for l in r["legs"]}
    pairs_used = [O.pair_key(o.ref.key, m.key) for o in f.outcomes for m in o.members
                  if m is not o.ref and m.key in used]
    unconfirmed = [p for p in pairs_used if p not in S["pairs"]["confirmed"]]
    suspicious = r["kind"] == "multi-arb" and r["edge"] > SUSPICIOUS_EDGE * 1.5
    return {**r, "id": oid, "pair": None, "pairs": pairs_used, "unconfirmed": unconfirmed,
            "status": "confirmed" if not unconfirmed else "review", "similarity": None,
            "days": round(days, 1) if days else None, "score": sc, "yearly": yearly, "confidence": conf,
            "sources": [{"venue": v} for v in sorted({m.venue_name or m.venue for m in f.markets})],
            "sport": any(m.sport for m in f.markets), "suspicious": suspicious,
            "usable": all(usable(v) for v in venues_),
            "auto": all(v in AUTO_VENUES for v in venues_), "thin": False}


def _decorate(r, A, B, pk, q, sources, g_dates, sport, now):
    legs_m = [A] + ([B] if B else [])
    days = O.days_until([m.close for m in legs_m], now) or O.days_until(g_dates, now)
    sc, yearly, conf = O.score(r, days, len(sources))
    oid = f"{r['kind']}|{A.key}|{B.key if B else ''}"
    status = None
    if pk:
        status = "confirmed" if pk in S["pairs"]["confirmed"] else (
            "same-event" if A.group and A.group == B.group else "review")
    suspicious = False
    if r["kind"] == "arb" and r["contracts"] and r["edge"] > SUSPICIOUS_EDGE:
        suspicious = True
    if r["kind"] == "value" and q is not None:
        px = r["legs"][0]["avg"]
        fair_side = q if r["legs"][0]["side"] == "yes" else 1 - q
        suspicious = fair_side - px > SUSPICIOUS_FAIR_GAP
    if r["kind"] == "hedged" and r["edge"] > 0.15:
        suspicious = True
    venues_ = [m.venue for m in legs_m]
    r = {**r, "chance": phone.win_chance({**r, "fair": q})}
    return {**r, "id": oid, "pair": pk, "status": status, "similarity": S["sim"].get(pk) if pk else None,
            "days": round(days, 1) if days else None, "score": sc, "yearly": yearly, "confidence": conf,
            "fair": q, "sources": sources, "sport": sport, "suspicious": suspicious,
            "usable": all(usable(v) for v in venues_),
            "auto": all(v in AUTO_VENUES for v in venues_) and len(set(venues_)) == len(venues_),
            "thin": r["kind"] == "arb" and r.get("depth_known") and not r["contracts"] and (r["top_edge"] or 0) > 0}


# ================================================================== early exit (sell both sides)
def open_trades():
    return [t for t in S["trades"] if t.get("legs") and t.get("status") in ("filled", "unhedged")
            and not t.get("closed") and any((l.get("filled") or 0) > 0 for l in t["legs"])]


def held_keys():
    return {l["key"] for t in open_trades() for l in t["legs"] if (l.get("filled") or 0) > 0}


def _best_yearly():
    st = S["settings"]
    scores = [o["score"] for o in S["opps"] if o["kind"] in ("arb", "multi-arb") and passes(o, st)
              and not o.get("suspicious")]
    return max(scores) if scores else None


def exit_quote(t, fresh=False):
    keys = [l["key"] for l in t["legs"] if (l.get("filled") or 0) > 0]
    if DEMO:
        books = {k: engine.book_from_top(S["mk"][k]) for k in keys if k in S["mk"]}
    else:
        auto = [k for k in keys if k.split(":")[0] in AUTO_VENUES]
        if fresh:
            books = books_for(auto)
            for k, b in books.items():
                S["books"][k] = (time.time(), b)
        else:
            fb = fresh_books()
            missing = [k for k in auto if k not in fb]
            books = {**fb, **books_for(missing)} if missing else fb
            for k in missing:
                if k in books:
                    S["books"][k] = (time.time(), books[k])
    return exits.quote(t, S["mk"], books, _best_yearly(), datetime.now(timezone.utc))


def update_exits():
    out = {}
    for t in open_trades()[:25]:
        try:
            out[t["id"]] = exit_quote(t)
        except Exception as e:
            out[t["id"]] = {"verdict": "unknown", "reason": f"Couldn't price this position: {e}", "legs": []}
    with LOCK:
        S["exits"] = out
    st = S["settings"]
    if not (st["notify_enabled"] and st["notify_topic"]):
        return
    sent = S["notify"].setdefault("exit_sent", {})
    for t in open_trades():
        q = out.get(t["id"]) or {}
        if q.get("verdict") not in ("sell", "redeploy"):
            continue
        if time.time() - sent.get(t["id"], 0) < 6 * 3600:
            continue
        sent[t["id"]] = time.time()
        title = ("Sell both sides now: " if q["verdict"] == "sell" else "Can cash out early: ") + \
                f"{'+' if q['exit_profit'] >= 0 else '-'}${abs(q['exit_profit']):.2f}"
        body = q["reason"] + "\n" + "\n".join(f"• Sell {l['held']:g} {l['side'].upper()} on {l['venue_name']} "
                                              f"(bid ${l['best_bid'] or 0:.2f}) — {l['text'][:70]}" for l in q["legs"])
        phone.push(st["notify_topic"], title, body, phone_url(), priority=5 if q["verdict"] == "sell" else 4,
                   tags="money_with_wings")
    _save("notify.json", S["notify"])


def sell_trade(trade_id, live):
    t = next((t for t in S["trades"] if t["id"] == trade_id), None)
    if not t or t not in open_trades():
        raise BrokerError("That position isn't open.")
    q = exit_quote(t, fresh=True)
    if q["verdict"] == "unknown":
        raise BrokerError(q["reason"])
    if q["manual"] and t["mode"] != "PAPER":
        raise BrokerError("Some legs are on sites this app can't trade (" + ", ".join(q["manual"]) +
                          "). Sell them there by hand, then tap 'I sold it'.")
    mode = t["mode"]
    if mode in ("LIVE", "MANUAL") and not DEMO and not live:
        raise BrokerError("This is a real position; turn on live trading (Settings) to sell it from the app.")
    if mode in ("LIVE", "MANUAL") and not DEMO:
        for l in q["legs"]:
            if not S["clients"].get(l["venue"]):
                raise BrokerError(f"Connect your {l['venue_name']} account first (Accounts tab).")
    order = {"poly": 0, "gemini": 1, "kalshi": 2}
    legs = sorted(q["legs"], key=lambda l: order.get(l["venue"], 3))
    res, notes, ratio = [], [], 1.0
    for i, l in enumerate(legs):
        want = round(l["held"] * (ratio if i else 1.0), 2)
        if not l["worst_bid"] or want <= 0:
            res.append((l, 0, None)); continue
        if mode in ("PAPER",) or DEMO:
            got, avg = want, l["avg_bid"]
        else:
            m = S["mk"][l["key"]]
            try:
                r = S["clients"][l["venue"]].sell(m.id, l["side"], l["worst_bid"], want, m.tick)
            except BrokerError as e:
                notes.append(f"{l['venue_name']} sell failed: {e}")
                r = {"filled": 0, "avg_price": None}
            got, avg = r["filled"], r.get("avg_price") or l["avg_bid"]
        if i == 0:
            ratio = got / l["held"] if l["held"] else 0
            if not got:
                raise BrokerError(f"Nobody bought on {l['venue_name']} at ${l['worst_bid']:.2f} or better, "
                                  "so nothing was sold. Your position is unchanged.")
        res.append((l, got, avg))
    proceeds = sum(g * (a or 0) for _, g, a in res)
    fees = sum(l["fee"] * (g / l["held"] if l["held"] else 0) for l, g, _ in res)
    with LOCK:
        for l, got, avg in res:
            tl = next(x for x in t["legs"] if x["key"] == l["key"])
            tl["filled"] = round((tl.get("filled") or 0) - got, 2)
            tl.setdefault("sold", 0)
            tl["sold"] = round(tl["sold"] + got, 2)
        left = [x for x in t["legs"] if (x.get("filled") or 0) > 0.009]
        sold_frac = 1 - (sum(x.get("filled") or 0 for x in t["legs"]) /
                         max(1e-9, sum((x.get("filled") or 0) + (x.get("sold") or 0) for x in t["legs"])))
        cost_part = (t.get("money_in") or 0) * sold_frac
        t.setdefault("exits", []).append({"time": datetime.now(timezone.utc).isoformat(), "proceeds": round(proceeds, 2),
                                          "fees": round(fees, 2), "profit": round(proceeds - fees - cost_part, 2)})
        short = [f"{x['filled']:g} {x['side'].upper()} on {x['venue_name']}" for x in left]
        if not left:
            t["closed"] = t["exits"][-1]["time"]
            t["status"] = "closed"
            t["notes"].append(f"Sold both sides early: {exits.money(proceeds - fees)} back "
                              f"({exits.money(proceeds - fees - cost_part)} profit).")
        else:
            uneven = len({round(x["filled"]) for x in left}) > 1 or len(left) < len([x for x in t["legs"] if x.get("sold") or x.get("filled")])
            t["status"] = "unhedged" if uneven else "filled"
            t["notes"].append("Partly sold. Still holding: " + "; ".join(short) + "." +
                              (" ⚠ The sides are no longer equal, so part of this is NOT hedged." if uneven else ""))
        t["notes"] += notes
        _save("trades.json", S["trades"])
    return t


def mark_sold(trade_id):
    """For bets placed by hand: record that you sold everything, at the current quote."""
    t = next((t for t in S["trades"] if t["id"] == trade_id), None)
    if not t or t not in open_trades():
        raise BrokerError("That position isn't open.")
    q = S["exits"].get(trade_id) or exit_quote(t)
    with LOCK:
        for l in t["legs"]:
            l["sold"], l["filled"] = (l.get("sold") or 0) + (l.get("filled") or 0), 0
        t.setdefault("exits", []).append({"time": datetime.now(timezone.utc).isoformat(), "proceeds": q.get("E"),
                                          "fees": None, "profit": q.get("exit_profit"), "by_hand": True})
        t["closed"], t["status"] = t["exits"][-1]["time"], "closed"
        t["notes"].append(f"Marked as sold by hand (about {exits.money(q.get('E') or 0)} back at the prices then).")
        _save("trades.json", S["trades"])
    return t


def track_manual(oid, legs_in):
    """Record a bet you placed yourself (e.g. a Robinhood or PredictIt leg) so the app watches it."""
    o = find_opp(oid) or next((x for x in S["opps"] + S["near"] if x["id"] == oid), None)
    if not o:
        raise BrokerError("That bet isn't listed any more.")
    given = {x["key"]: x for x in legs_in or []}
    legs, cost = [], 0.0
    for l in o["legs"]:
        g = given.get(l["key"], {})
        n = float(g.get("count") or l["count"] or 0)
        p = float(g.get("price") or l["avg"] or 0)
        if n <= 0 or not (0 < p < 1):
            raise BrokerError(f"Enter how many contracts you bought and the price on {l['venue_name']}.")
        m = S["mk"].get(l["key"])
        fee = O.fills_fee(m, [(p, n)]) if m else 0.0
        cost += n * p + fee
        legs.append({"key": l["key"], "venue": l["venue"], "venue_name": l["venue_name"], "text": l["text"],
                     "url": l["url"], "side": l["side"], "limit": p, "avg": p, "pays_in": l.get("pays_in"),
                     "planned": n, "filled": n})
    t = {"id": uuid.uuid4().hex[:10], "time": datetime.now(timezone.utc).isoformat(), "mode": "MANUAL",
         "kind": o["kind"], "opp": oid, "expected": o["ev"], "worst": o["worst"], "money_in": round(cost, 2),
         "fair": o.get("fair") if not isinstance(o.get("fair"), dict) else None,
         "states": [{"label": x["label"], "prob": x["prob"]} for x in o["states"]] if o.get("states") else None,
         "legs": legs, "status": "filled", "notes": ["Placed by hand; tracked for early exit."]}
    with LOCK:
        S["trades"].insert(0, t)
        _save("trades.json", S["trades"])
    threading.Thread(target=update_exits, daemon=True).start()
    return t


def compute():
    books = fresh_books()
    o, n = build_opps(books)
    # Read full order books for the most promising Kalshi/Polymarket ideas, then recompute with them.
    want = []
    for x in o[:20] + n[:5]:
        for l in x["legs"]:
            if l["venue"] in AUTO_VENUES and l["key"] not in books and l["key"] not in want:
                want.append(l["key"])
    if want:
        for k, b in books_for(want[:30]).items():
            S["books"][k] = (time.time(), b)
        o, n = build_opps(fresh_books())
    if LINKS:
        LINKS.apply(o + n, S["mk"])
    with LOCK:
        S["opps"], S["near"] = o, n
    try:
        update_exits()
    except Exception:
        traceback.print_exc()
    try:
        notify_check()
    except Exception:
        traceback.print_exc()


def _public_exits():
    out = {}
    for tid, q in S["exits"].items():
        out[tid] = {**q, "legs": [{**l, "close": l["close"].isoformat() if l.get("close") else None}
                                  for l in q.get("legs") or []]}
    return out


def phone_url():
    return TUNNEL.url if TUNNEL and TUNNEL.status == "on" else None


def announce(url):
    """The link changes each time the app starts, so push the new one to the phone."""
    st = S["settings"]
    if st["notify_enabled"] and st["notify_topic"]:
        phone.push(st["notify_topic"], "Arb Scanner is online", "Tap to open it on your phone.", url,
                   priority=2, tags="green_circle")


def notify_check():
    st = S["settings"]
    if not st["notify_enabled"] or not st["notify_topic"]:
        return
    with LOCK:
        rank = {"arb": 0, "multi-arb": 0, "hedged": 1, "multi-hedged": 1, "value": 2}
        cands = sorted((o for o in S["opps"] if passes(o, st)), key=lambda o: (rank[o["kind"]], -(o["chance"] or 0), -o["ev"]))
        new = NOTIFIER.pick(cands, st["notify_min_chance"] / 100, st["notify_min_profit"])
    if not new:
        return
    send, extra = new[:NOTIFIER.MAX_PER_SCAN], new[NOTIFIER.MAX_PER_SCAN:]
    url = phone_url()
    for o in send:
        title, body = phone.describe(o)
        err = phone.push(st["notify_topic"], title, body, url,
                         priority=5 if o["kind"] == "arb" else 4,
                         tags="moneybag" if o["kind"] == "arb" else "shield")
        NOTIFIER.log({"time": datetime.now(timezone.utc).isoformat(), "id": o["id"], "title": title,
                      "body": body, "error": err})
    if extra:
        phone.push(st["notify_topic"], f"+{len(extra)} more bets found",
                   "Open Arb Scanner to see them all.", url, priority=3, tags="mag")
    NOTIFIER.mark(new)
    _save("notify.json", S["notify"])


def scanner_loop():
    while True:
        t0 = time.time()
        try:
            if time.time() - S["discovered"] > DISCOVER_EVERY or FORCE_DISCOVER.is_set():
                FORCE_DISCOVER.clear()
                S["scan"]["status"] = "discovering"
                discover()
            else:
                S["scan"]["status"] = "refreshing"
                refresh_prices()
            S["scan"]["status"] = "scoring"
            compute()
            with LOCK:
                S["scan"].update(status="ok", last=datetime.now(timezone.utc).isoformat(), error=None,
                                 progress=None, seconds=round(time.time() - t0, 1))
        except Exception as e:
            with LOCK:
                S["scan"].update(status="error", error=f"{type(e).__name__}: {e}", progress=None)
            traceback.print_exc()
        WAKE.wait(timeout=max(15, int(S["settings"]["scan_seconds"])))
        WAKE.clear()


def passes(o, st):
    if not o["usable"] or (st["hide_sports"] and o["sport"]):
        return False
    if o["kind"] == "value" and not st["include_value"]:
        return False
    if o["kind"] in ("hedged", "multi-hedged") and st["max_loss_pct"] <= 0:
        return False
    if o["kind"] != "value" and o["money_in"] and -o["worst"] / o["money_in"] > st["max_loss_pct"] / 100 + 1e-9:
        return False
    if o["days"] and o["days"] > st["max_days"]:
        return False
    return o["ev"] >= st["min_profit"] and o["score"] >= st["min_return"]


def find_opp(oid, books=None):
    """Recompute one opportunity from current prices (optionally with fresh order books)."""
    kind, a, b = oid.split("|")
    if kind == "multi":
        st = S["settings"]
        L = max(0.0, min(0.99, st["max_loss_pct"] / 100))
        res = build_multi(books, L, st["max_dollars"], datetime.now(timezone.utc), only=a)
        return res[0] if res else None
    A, B = S["mk"].get(a), S["mk"].get(b) if b else None
    if not A or (b and not B):
        raise BrokerError("One of these markets is no longer open.")
    g = next((g for g in S["clusters"] if a in g), [a, b])
    ms = [S["mk"][k] for k in g if k in S["mk"]]
    st = S["settings"]
    budget = st["max_dollars"]
    if kind == "value":
        q, src = O.fair_probability([m for m in ms if m.venue != A.venue])
        r = O.value_bet(A, q, budget, books, 0.0)
        pk = None
    else:
        q, src = O.fair_probability(ms)
        r = O.arb(A, B, books, budget, 0.005) if kind == "arb" else \
            O.hedged(A, B, q, max(0.01, st["max_loss_pct"] / 100), budget, books)
        pk = O.pair_key(A.key, B.key)
    if not r:
        return None
    return _decorate(r, A, B, pk, q, src, [m.close for m in ms], any(m.sport for m in ms), datetime.now(timezone.utc))


# ================================================================== trading
def execute(oid, contracts, live):
    st = S["settings"]
    kind, a, b = oid.split("|")
    if kind == "multi":
        f = next((f for f in families() if f.ref_event == a), None)
        books = books_for([m.key for m in f.markets]) if f else {}
    else:
        books = books_for([k for k in (a, b) if k])
    o = find_opp(oid, books)
    if kind == "arb" and contracts and o:
        A, B = S["mk"][a], S["mk"][b]
        side = o["legs"][0]["side"] if o["legs"][0]["key"] == a else O.other(o["legs"][0]["side"])
        r = O.arb(A, B, books, st["max_dollars"], 0.005, contracts, side)
        o = {**o, **r} if r else None
    if not o or (kind == "arb" and not o["contracts"]) or o["ev"] <= 0:
        raise BrokerError("It's no longer profitable at current prices (the gap closed or the orders behind "
                          "the best price are too thin). Nothing was traded.")
    if o["suspicious"]:
        raise BrokerError("Blocked: this gap is far bigger than a real one, which almost always means the markets "
                          "aren't the same bet. Nothing was traded.")
    if o["pair"] and o["pair"] not in S["pairs"]["confirmed"]:
        raise BrokerError("Confirm these two markets are the same before trading.")
    if o.get("unconfirmed"):
        raise BrokerError("Confirm that the matched markets in this bet are the same outcomes first (Analyze → Same).")
    if not o["auto"]:
        raise BrokerError("This app can only place orders on Kalshi, Polymarket US and Gemini. Place this one by hand.")
    if (o.get("cost") or o["money_in"]) > st["max_dollars"] + 0.01:      # the limit is on prices; fees come on top
        raise BrokerError("That size is over your max-per-trade limit.")

    mode = "DEMO" if DEMO else ("LIVE" if live else "PAPER")
    # Thinnest/least predictable venue first; later legs are scaled to how much of the first one filled.
    order = {"poly": 0, "gemini": 1, "kalshi": 2}
    legs = sorted(o["legs"], key=lambda l: order.get(l["venue"], 3))
    trade = {"id": uuid.uuid4().hex[:10], "time": datetime.now(timezone.utc).isoformat(), "mode": mode,
             "kind": o["kind"], "opp": oid, "expected": o["ev"], "worst": o["worst"], "money_in": o["money_in"],
             "fair": o.get("fair") if not isinstance(o.get("fair"), dict) else None,
             "states": [{"label": x["label"], "prob": x["prob"]} for x in o["states"]] if o.get("states") else None,
             "legs": [{"key": l["key"], "venue": l["venue"], "venue_name": l["venue_name"], "text": l["text"],
                       "url": l["url"], "side": l["side"], "limit": l["limit"] or l["avg"], "avg": l["avg"],
                       "pays_in": l.get("pays_in"), "planned": l["count"], "filled": 0} for l in legs],
             "status": "pending", "notes": []}
    if mode == "PAPER":
        for l in trade["legs"]:
            l["filled"] = l["planned"]
        trade.update(status="filled", notes=["Paper trade: nothing was sent to either exchange."])
    else:
        clients = S["clients"]
        for l in trade["legs"]:
            if not clients.get(l["venue"]):
                raise BrokerError("Connect both accounts first (Accounts tab).")
        for l in trade["legs"]:
            need = l["planned"] * l["limit"] * 1.02
            have = clients[l["venue"]].balance()
            if have < need:
                raise BrokerError(f"Not enough cash on {l['venue_name']}: need about ${need:.2f}, have ${have:.2f}.")
        first = trade["legs"][0]
        tick = S["mk"][first["key"]].tick
        r1 = clients[first["venue"]].buy(first["key"].split(":", 1)[1], first["side"], first["limit"], first["planned"], tick)
        first["filled"], first["order_id"] = r1["filled"], r1["order_id"]
        if not r1["filled"]:
            trade.update(status="no_fill", notes=[f"{first['venue_name']} didn't fill at that price, so nothing was traded."])
        else:
            ratio = r1["filled"] / first["planned"]
            short = []
            for leg in trade["legs"][1:]:
                target = round(leg["planned"] * ratio, 2)               # keep the hedge ratio
                leg["target"] = target
                try:
                    r2 = clients[leg["venue"]].buy(leg["key"].split(":", 1)[1], leg["side"], leg["limit"], target,
                                                   S["mk"][leg["key"]].tick)
                    leg["filled"], leg["order_id"] = r2["filled"], r2["order_id"]
                except BrokerError as e:
                    trade["notes"].append(f"{leg['venue_name']} order failed: {e}")
                gap = round(target - leg["filled"], 2)
                if gap > 0:
                    short.append(f"{gap:g} on {leg['venue_name']} ({leg['side'].upper()} {leg['text'][:50]})")
            if short:
                trade["status"] = "unhedged"
                trade["notes"].append("Missing contracts, so part of this position is NOT hedged: " + "; ".join(short)
                                      + ". Use 'Retry hedge' or sell the extra.")
            else:
                trade["status"] = "filled"
    with LOCK:
        S["trades"].insert(0, trade)
        _save("trades.json", S["trades"])
    return trade


def retry_hedge(trade_id):
    t = next((t for t in S["trades"] if t["id"] == trade_id), None)
    if not t or t.get("status") != "unhedged":
        raise BrokerError("That trade doesn't need a hedge.")
    if "legs" not in t:                                  # trade saved by an older version
        t["legs"] = [{"key": "kalshi:" + t["pair"].partition("|")[0], "venue": "kalshi", "venue_name": "Kalshi",
                      "side": t["kalshi_side"], "filled": t.get("kalshi_filled", 0), "target": t.get("poly_filled", 0),
                      "planned": t.get("planned")}]
    short = [l for l in t["legs"] if l.get("target") is not None and l["filled"] < l["target"]]
    if not short:
        raise BrokerError("Nothing is missing on that trade.")
    for leg in short:
        m = copy.copy(S["mk"].get(leg["key"]) or engine.Mkt(leg["venue"], leg["key"].split(":", 1)[1], "", None, None))
        if not DEMO:
            if m.venue == "kalshi":
                engine.refresh_kalshi(m)
            elif m.venue == "gemini":
                m = gemini.gemini_quotes([m.id]).get(m.id, m)
            else:
                engine.refresh_poly(m)
        px = m.yes_ask if leg["side"] == "yes" else m.no_ask
        if px is None:
            t["notes"].append(f"Retry: nobody is selling {leg['side'].upper()} on {leg['venue_name']} right now.")
            continue
        gap = round(leg["target"] - leg["filled"], 2)
        try:
            r = S["clients"][leg["venue"]].buy(m.id, leg["side"], px, gap, m.tick)
        except BrokerError as e:
            t["notes"].append(f"Retry on {leg['venue_name']} failed: {e}")
            continue
        leg["filled"] = round(leg["filled"] + r["filled"], 2)
        t["notes"].append(f"Retry: bought {r['filled']:g} {leg['side'].upper()} on {leg['venue_name']} at ≤${px:.2f}.")
    with LOCK:
        if all(l.get("target") is None or l["filled"] >= l["target"] for l in t["legs"]):
            t["status"] = "filled"
        _save("trades.json", S["trades"])
    return t


# ================================================================== analysis
def analyze(oid):
    kind, a, b = oid.split("|")
    if kind == "multi":
        f = next((f for f in families() if f.ref_event == a), None)
        books = books_for([m.key for m in f.markets]) if f else {}
    else:
        books = books_for([k for k in (a, b) if k])
    o = find_opp(oid, books)
    if not o:
        raise BrokerError("No sellers on one side right now.")
    checks = []
    add = lambda lvl, title, detail: checks.append({"level": lvl, "title": title, "detail": detail})
    details = {}
    for l in o["legs"]:
        m = S["mk"][l["key"]]
        try:
            if DEMO:
                details[l["key"]] = {"rules": f"Resolves Yes if: {m.text}", "volume": 4000, "settles": m.close.isoformat() if m.close else None, "yes_means": m.yes_label if m.yes_label != "Yes" else m.text}
            elif m.venue == "kalshi":
                details[l["key"]] = engine.kalshi_details(m.id)
            elif m.venue == "poly":
                details[l["key"]] = engine.poly_details(m.id)
                details[l["key"]]["volume"] = (books.get(m.key) or {}).get("traded") or details[l["key"]].get("volume")
            elif m.venue == "gemini":
                details[l["key"]] = {"rules": f"Gemini Predictions: {m.text}. Full terms are on gemini.com.",
                                     "volume": None, "settles": m.close.isoformat() if m.close else None,
                                     "yes_means": m.yes_label}
            elif m.venue == "robinhood":
                gold = S["settings"].get("robinhood_gold")
                details[l["key"]] = {"rules": f"Robinhood ({getattr(m, 'exchange', None) or 'its exchange'}): {m.text} "
                                     f"Place this one by hand in the Robinhood app. Fees counted: commission "
                                     f"{'5' if gold else '10'}%·p·(1−p) (max 1¢) + about 1¢ exchange fee per contract. "
                                     "Robinhood's listed expiry for long-dated contracts is a latest-possible date; "
                                     "check the event's rules on Robinhood.",
                                     "volume": None, "settles": m.close.isoformat() if m.close else None,
                                     "yes_means": m.yes_label}
            elif m.venue == "predictit":
                details[l["key"]] = {"rules": f"{m.text}. See the full rules on PredictIt. PredictIt keeps 10% of "
                                     "your profit on winning contracts and 5% of withdrawals.", "volume": None,
                                     "settles": None, "yes_means": m.yes_label}
            else:
                details[l["key"]] = {"rules": f"Sportsbook bet at {m.venue_name}: {m.text}. Settles on the official "
                                     "result; voids and overtime rules vary by book.", "volume": None,
                                     "settles": m.close.isoformat() if m.close else None, "yes_means": m.yes_label}
        except Exception:
            details[l["key"]] = {"rules": "", "volume": None, "settles": None, "yes_means": m.yes_label}

    if o["kind"].startswith("multi"):
        return analyze_multi(o, details, books)
    if o["kind"] != "value":
        names = [f"{l['venue_name']}: “{details[l['key']]['yes_means']}”" for l in o["legs"]]
        add("info", "What YES means on each site", " · ".join(names) + ". These must be the same outcome. "
            "If they name different teams, people or thresholds, it's not a hedge.")
        txt = " ".join(details[l["key"]]["rules"] + " " + l["text"] for l in o["legs"])
        years = [engine._years(details[l["key"]]["rules"] + " " + l["text"]) for l in o["legs"]]
        if all(years) and not (years[0] & years[1]):
            add("bad", "Different season or year", " vs ".join(", ".join(sorted(y)) for y in years))
        nums = [engine.numbers(l["text"]) - engine._years(l["text"]) for l in o["legs"]]
        if nums[0] != nums[1] and (nums[0] or nums[1]):
            add("warn", "Different numbers in the questions", " vs ".join(", ".join(sorted(n)) or "none" for n in nums))
        dates = [engine.fdate(details[l["key"]]["settles"]) for l in o["legs"]]
        if all(dates):
            gap = abs((dates[0] - dates[1]).days)
            add("ok" if gap <= 3 else "warn" if gap <= 14 else "bad",
                "Settle at the same time" if gap <= 3 else f"Settlement dates {gap} days apart",
                " vs ".join(f"{d:%b %d, %Y}" for d in dates))

    if o["kind"] == "arb":
        if o["contracts"]:
            add("ok" if o["profit"] >= 1 else "warn", f"Locked-in profit: ${o['profit']:.2f} on {o['contracts']} contracts",
                f"Whatever happens you get back at least ${o['money_in'] + o['profit']:.2f} for ${o['money_in']:.2f} in. "
                f"Stopped because: {o['stop']}.")
        else:
            add("bad", "Nothing you can actually fill", "No whole contract can be bought on both sides at a profit after fees.")
        if o["contracts"] and o["top_edge"] is not None and o["top_edge"] - o["edge"] > 0.03:
            add("warn", "Top price is misleading", f"Best quotes suggest {o['top_edge']*100:.1f}¢ per contract; at a fillable size it's {o['edge']*100:.1f}¢.")
    else:
        oc = o["outcomes"]
        add("warn" if o["kind"] == "hedged" else "bad", "This is NOT risk-free",
            f"If it happens: {'+' if oc['happens'] >= 0 else '-'}${abs(oc['happens']):.2f} · if it doesn't: "
            f"{'+' if oc['doesnt'] >= 0 else '-'}${abs(oc['doesnt']):.2f}. Expected +${o['ev']:.2f} only if the fair price "
            f"({o['fair']*100:.1f}%) is right.")
        add("ok" if o["confidence"] >= 0.67 else "warn", f"Fair price from {len(o['sources'])} venue(s)",
            ", ".join(f"{s['venue']} {s['prob']*100:.1f}%" for s in o["sources"]) +
            (". Few sources, so the 'edge' may just be a disagreement." if o["confidence"] < 0.67 else "."))
    if o["suspicious"]:
        add("bad", "Too good to be true", "Gaps this big almost always mean the markets aren't the same bet.")
    vols = [(l["venue_name"], details[l["key"]].get("volume")) for l in o["legs"] if details[l["key"]].get("volume") is not None]
    if vols:
        thin = [f"{n} {v:,.0f}" for n, v in vols if (v or 0) < 500]
        add("warn" if thin else "ok", "Thin market" if thin else "Actively traded",
            "Traded so far: " + ", ".join(f"{n} {v:,.0f}" for n, v in vols) + ".")
    if o["days"]:
        add("ok" if o["yearly"] >= 5 else "warn", f"Money tied up for ~{o['days']:.0f} days",
            f"{o['roi']*100:.1f}% expected on the money in ≈ {o['yearly']:.1f}% per year.")
    for l in o["legs"]:
        if not usable(l["venue"]):
            add("warn", f"{l['venue_name']} is turned off in Settings", "You marked it as a venue you can't use.")
        elif l["venue"] not in AUTO_VENUES:
            add("info", f"Place the {l['venue_name']} leg by hand", "This app can only send orders to Kalshi, Polymarket US and Gemini."
                + (" Open the Robinhood app, find this event, and buy at or below the price shown."
                   if l["venue"] == "robinhood" else ""))
    bad = any(c["level"] == "bad" for c in checks)
    warn = any(c["level"] == "warn" for c in checks)
    verdict = "skip" if bad or o["ev"] <= 0 else "marginal" if warn or o["ev"] < 1 else "good"

    curve = []
    if o["kind"] == "arb" and o["legs"][0]["count"]:
        A, B = S["mk"][a], S["mk"][b]
        side = o["legs"][0]["side"] if o["legs"][0]["key"] == a else O.other(o["legs"][0]["side"])
        for n in (1, 2, 5, 10, 25, 50, 100, 250, 500, 1000):
            r = O.arb(A, B, books, 1e9, -1.0, n, side)
            if not r or r["contracts"] < n:
                break
            curve.append({"label": f"{n} contracts", "money_in": r["money_in"], "profit": r["profit"],
                          "within": r["money_in"] <= S["settings"]["max_dollars"]})
    elif o["kind"] == "hedged":
        A, B = S["mk"][a], S["mk"][b]
        for bud in (10, 25, 50, 100, 250, 500):
            r = O.hedged(A, B, o["fair"], max(0.01, S["settings"]["max_loss_pct"] / 100), bud, books)
            if r:
                curve.append({"label": f"${bud}", "money_in": r["money_in"], "profit": r["ev"], "worst": r["worst"],
                              "within": r["money_in"] <= S["settings"]["max_dollars"]})
    lad = {l["key"]: (books.get(l["key"]) or {}).get(l["side"], [])[:8] for l in o["legs"]}
    return {"opp": o, "checks": checks, "verdict": verdict, "curve": curve, "ladders": lad,
            "rules": {l["key"]: details[l["key"]]["rules"] for l in o["legs"]},
            "confirmed": bool(o["pair"]) and o["pair"] in S["pairs"]["confirmed"]}


def analyze_multi(o, details, books):
    checks = []
    add = lambda lvl, title, detail: checks.append({"level": lvl, "title": title, "detail": detail})
    locked = o["kind"] == "multi-arb"
    add("ok" if locked else "warn", "Locked-in profit in every outcome" if locked else "Hedged, NOT risk-free",
        " · ".join(f"{s['label']}: {'+' if s['profit'] >= 0 else '-'}${abs(s['profit']):.2f}" for s in o["states"]))
    if not o["exhaustive"]:
        add("info", "Covers the case where none of the listed outcomes wins",
            "The listed outcomes might not be complete, so the math includes a 'None of these' result.")
    else:
        add("info", "Outcome list treated as complete", "One outcome is 'Other / Field', so every possible result is covered. "
            "Check both rulebooks define 'Other' the same way.")
    if o.get("unconfirmed"):
        add("warn", f"{len(o['unconfirmed'])} matched pair(s) need your confirmation",
            "Each outcome is matched across sites by wording. Confirm they're the same outcomes before trading.")
    years = [engine._years(details[l["key"]]["rules"] + " " + l["text"]) for l in o["legs"]]
    ys = [y for y in years if y]
    if ys and not set.intersection(*ys):
        add("bad", "Legs mention different years", ", ".join(sorted(set().union(*ys))))
    if o["days"]:
        add("ok" if o["yearly"] >= 5 else "warn", f"Money tied up for ~{o['days']:.0f} days",
            f"{o['roi']*100:.1f}% on the money in ≈ {o['yearly']:.1f}% per year.")
    manual = sorted({l["venue_name"] for l in o["legs"] if l["venue"] not in AUTO_VENUES})
    if manual:
        add("info", f"Place the {' / '.join(manual)} bets by hand", "This app can't send orders there.")
    bad = any(c["level"] == "bad" for c in checks)
    warn = any(c["level"] == "warn" for c in checks)
    verdict = "skip" if bad or o["ev"] <= 0 else "marginal" if warn or o["ev"] < 1 else "good"
    lad = {l["key"]: (books.get(l["key"]) or {}).get(l["side"], [])[:8] for l in o["legs"]}
    return {"opp": o, "checks": checks, "verdict": verdict, "curve": [], "ladders": lad,
            "rules": {l["key"]: details[l["key"]]["rules"] for l in o["legs"]},
            "confirmed": not o.get("unconfirmed"), "states": o["states"]}


# ================================================================== web routes
PUBLIC_PATHS = ("/login", "/manifest.json", "/static/icon.svg")


def public_path(p):
    return p in PUBLIC_PATHS or p.startswith("/m/")


PROXY_HEADERS = ("Cf-Connecting-Ip", "Cf-Ray", "X-Forwarded-For", "Cdn-Loop")


def is_local():
    """True only for requests made on this computer. Requests that arrive through the phone link
    also come from 127.0.0.1 (the tunnel program), but they carry Cloudflare's headers."""
    return phone.is_loopback(request.remote_addr or "") and not any(h in request.headers for h in PROXY_HEADERS)


def client_ip():
    return request.headers.get("Cf-Connecting-Ip") or request.remote_addr or "?"


@app.before_request
def guard():
    if is_local():
        # Requests from this computer: only accept our own hostnames (blocks DNS-rebinding tricks).
        if (request.host or "").split(":")[0] not in ("127.0.0.1", "localhost"):
            abort(403)
    else:
        # Requests from your phone / other devices: phone access must be on, and you must be logged in.
        if not S["settings"]["phone_access"]:
            abort(403)
        if not public_path(request.path) and not AUTH.valid(request.cookies.get("arb_session")):
            if request.path.startswith("/api/"):
                return jsonify(ok=False, error="Logged out — reload the page and enter your PIN."), 401
            return redirect("/login")
    if request.method == "POST" and request.path != "/login" and request.headers.get("X-Token") != TOKEN:
        abort(403)


LOGIN_HTML = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#0f1115"><link rel="manifest" href="/manifest.json"><title>Arb Scanner</title>
<style>body{margin:0;background:#0f1115;color:#e8eaf0;font:16px -apple-system,Segoe UI,Roboto,sans-serif;display:grid;place-items:center;min-height:100vh;padding:16px;box-sizing:border-box}
form{background:#171a21;border:1px solid #2a2f3a;border-radius:14px;padding:24px;width:100%;max-width:340px}
h1{font-size:20px;margin:0 0 6px}h1 span{color:#3ddc97}p{color:#9aa3b2;font-size:14px;margin:0 0 16px}
input{width:100%;box-sizing:border-box;font-size:24px;letter-spacing:6px;text-align:center;padding:12px;border-radius:10px;border:1px solid #2a2f3a;background:#0f1115;color:#e8eaf0}
button{margin-top:14px;width:100%;padding:12px;font-size:16px;font-weight:600;border:none;border-radius:10px;background:#3ddc97;color:#06140e}
.err{color:#ff6b6b;font-size:14px;margin-top:10px}</style></head><body>
<form method="post" action="/login"><h1>Arb<span>Scanner</span></h1><p>Scan the QR code in Settings on your laptop, or enter the PIN shown there.</p>
<input name="pin" inputmode="numeric" autocomplete="one-time-code" autofocus placeholder="••••••••"><button>Open</button>__ERR__</form></body></html>"""


@app.route("/login", methods=["GET", "POST"])
def login():
    if is_local():
        return redirect("/")
    err = ""
    if request.method == "POST":
        ip = client_ip()
        wait = AUTH.locked(ip)
        tok = None if wait else AUTH.login(ip, request.form.get("pin", ""))
        if tok:
            _save("phone.json", S["phone"])
            resp = make_response(redirect("/"))
            resp.set_cookie("arb_session", tok, max_age=AUTH.SESSION_DAYS * 86400, httponly=True, samesite="Lax",
                            secure=request.headers.get("X-Forwarded-Proto", "http") == "https" or "Cf-Ray" in request.headers)
            return resp
        wait = AUTH.locked(ip)
        err = f"Too many wrong PINs. Try again in {wait // 60 + 1} min." if wait else "Wrong PIN."
    return LOGIN_HTML.replace("__ERR__", f'<div class="err">{err}</div>' if err else "")


@app.get("/m/<tok>")
def magic(tok):
    """Scan-to-login: the QR code on the laptop carries a one-time token."""
    if is_local():
        return redirect("/")
    s = AUTH.use_magic(tok)
    if not s:
        return redirect("/login")
    _save("phone.json", S["phone"])
    resp = make_response(redirect("/"))
    resp.set_cookie("arb_session", s, max_age=AUTH.SESSION_DAYS * 86400, httponly=True, samesite="Lax",
                    secure="Cf-Ray" in request.headers)
    return resp


@app.get("/manifest.json")
def manifest():
    return jsonify(name="Arb Scanner", short_name="Arb", start_url="/", display="standalone",
                   background_color="#0f1115", theme_color="#0f1115",
                   icons=[{"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml"}])


def ok(**kw):
    return jsonify(ok=True, **kw)


def fail(msg, code=400):
    return jsonify(ok=False, error=str(msg)), code


@app.get("/")
def index():
    html = (HERE / "static" / "index.html").read_text()
    return html.replace("__TOKEN__", TOKEN).replace("__DEMO__", "true" if DEMO else "false")


@app.get("/static/<path:f>")
def static_files(f):
    return send_from_directory(HERE / "static", f)


@app.get("/api/state")
def state():
    with LOCK:
        st = S["settings"]
        allo = S["opps"]
        shown = [o for o in allo if passes(o, st)]
        # Arbitrage first, then hedged, then value bets; anything "too good to be true" sinks to the bottom.
        tie = {"soonest": lambda o: (o["days"] if o["days"] is not None else 9999, -o["ev"]),
               "score": lambda o: (-o["score"],),
               "profit": lambda o: (-o["ev"],)}[st.get("sort", "soonest")]
        rank = {"arb": 0, "multi-arb": 0, "hedged": 1, "multi-hedged": 1, "value": 2}
        shown.sort(key=lambda o: (o["suspicious"], rank[o["kind"]]) + tie(o))
        hidden = len(allo) - len(shown)
        conf = S["pairs"]["confirmed"]
        watch = [o for o in allo if o["pair"] in conf and not passes(o, st)][:20]
        if LINKS:
            LINKS.apply(shown[:100] + S["near"][:12] + watch, S["mk"])
        public_st = {k: v for k, v in st.items() if k not in ("odds_api_key", "notify_topic")}
        public_st["notify_topic_set"] = bool(st.get("notify_topic"))
        public_st["odds_api_key_set"] = bool(st.get("odds_api_key"))
        return jsonify(
            scan=S["scan"], settings=public_st, demo=DEMO, rh_err=S.get("rh_err"), opportunities=shown[:100], hidden=hidden,
            near=[o for o in S["near"] if o["usable"] and not (st["hide_sports"] and o["sport"])][:12],
            watchlist=watch,
            odds={"remaining": S["odds"]["remaining"], "error": S["odds"]["error"],
                  "last": S["odds"]["ts"] or None, "lines": len(S["odds"]["mk"])},
            accounts={v: {"connected": bool(S["clients"][v]), "error": S["acct_err"][v]} for v in ("kalshi", "poly", "gemini")},
            trades=S["trades"][:200], exits=_public_exits(),
            alerts=(S["notify"].get("log") or [])[:10],
            local=is_local(),
        )


@app.get("/api/accounts")
def accounts():
    out = {}
    for v in ("kalshi", "poly", "gemini"):
        c = S["clients"][v]
        if not c:
            out[v] = {"connected": False, "error": S["acct_err"][v]}
            continue
        try:
            out[v] = {"connected": True, "balance": c.balance(), "positions": c.positions()}
        except BrokerError as e:
            out[v] = {"connected": True, "error": str(e)}
    return jsonify(out)


@app.post("/api/connect/<venue>")
def connect(venue):
    if DEMO:
        return fail("Demo mode uses pretend accounts. Restart without --demo to connect real ones.")
    b = request.get_json(force=True)
    try:
        if venue == "kalshi":
            c = KalshiClient(b.get("key_id", ""), b.get("private_key", ""))
            creds = {"key_id": b["key_id"].strip(), "private_key": b["private_key"].strip()}
        elif venue == "poly":
            c = PolyUSClient(b.get("key_id", ""), b.get("secret_key", ""))
            creds = {"key_id": b["key_id"].strip(), "secret_key": b["secret_key"].strip()}
        elif venue == "gemini":
            c = gemini.GeminiClient(b.get("key_id", ""), b.get("secret_key", ""))
            creds = {"api_key": b["key_id"].strip(), "api_secret": b["secret_key"].strip()}
        else:
            return fail("Unknown account")
        bal = c.balance()
    except BrokerError as e:
        return fail(e)
    except Exception as e:
        return fail(f"Couldn't connect: {e}")
    with LOCK:
        S["clients"][venue], S["acct_err"][venue] = c, None
        S["creds"][venue] = creds
        _save("credentials.json", S["creds"])
    return ok(balance=bal)


@app.post("/api/disconnect/<venue>")
def disconnect(venue):
    with LOCK:
        S["clients"][venue] = None
        S["creds"].pop(venue, None)
        _save("credentials.json", S["creds"])
    return ok()


@app.post("/api/pair")
def mark_pair():
    b = request.get_json(force=True)
    verdict = b["verdict"]
    with LOCK:
        conf, rej = S["pairs"]["confirmed"], S["pairs"]["rejected"]
        for pk in (b.get("pairs") or [b["pair"]]):
            conf.pop(pk, None)
            if pk in rej:
                rej.remove(pk)
            if verdict == "confirm":
                conf[pk] = datetime.now(timezone.utc).isoformat()
            elif verdict == "reject":
                rej.append(pk)
        _save("pairs.json", S["pairs"])
    threading.Thread(target=compute, daemon=True).start()
    return ok()


@app.post("/api/quote")
def quote():
    b = request.get_json(force=True)
    try:
        oid = b["id"]
        kind, a, bb = oid.split("|")
        books = books_for([k for k in (a, bb) if k])
        o = find_opp(oid, books)
        if o and kind == "arb" and b.get("contracts"):
            side = o["legs"][0]["side"] if o["legs"][0]["key"] == a else O.other(o["legs"][0]["side"])
            r = O.arb(S["mk"][a], S["mk"][bb], books, S["settings"]["max_dollars"], 0.005, int(b["contracts"]), side)
            o = {**o, **r} if r else None
        if not o:
            return fail("It's no longer available at current prices.")
        return ok(quote=o)
    except BrokerError as e:
        return fail(e)
    except Exception as e:
        traceback.print_exc()
        return fail(f"Couldn't refresh prices: {e}")


@app.post("/api/analyze")
def analyze_route():
    try:
        return ok(analysis=analyze(request.get_json(force=True)["id"]))
    except BrokerError as e:
        return fail(e)
    except Exception as e:
        traceback.print_exc()
        return fail(f"Couldn't analyze: {e}")


@app.post("/api/trade")
def trade():
    b = request.get_json(force=True)
    live = bool(b.get("live")) and S["settings"]["live_trading"]
    try:
        return ok(trade=execute(b["id"], int(b.get("contracts") or 0) or None, live))
    except BrokerError as e:
        return fail(e)
    except Exception as e:
        traceback.print_exc()
        return fail(f"Unexpected error, check your accounts: {e}")


@app.post("/api/sell")
def sell():
    b = request.get_json(force=True)
    live = bool(b.get("live")) and S["settings"]["live_trading"]
    try:
        t = sell_trade(b["id"], live)
        threading.Thread(target=update_exits, daemon=True).start()
        return ok(trade=t)
    except BrokerError as e:
        return fail(e)
    except Exception as e:
        traceback.print_exc()
        return fail(f"Unexpected error while selling — check both accounts: {e}")


@app.post("/api/mark_sold")
def api_mark_sold():
    try:
        return ok(trade=mark_sold(request.get_json(force=True)["id"]))
    except BrokerError as e:
        return fail(e)


@app.post("/api/track")
def api_track():
    b = request.get_json(force=True)
    try:
        return ok(trade=track_manual(b["id"], b.get("legs")))
    except BrokerError as e:
        return fail(e)


@app.post("/api/retry_hedge")
def retry():
    try:
        return ok(trade=retry_hedge(request.get_json(force=True)["id"]))
    except (BrokerError, StopIteration) as e:
        return fail(e or "Nothing to retry.")


@app.post("/api/settings")
def settings():
    b = request.get_json(force=True)
    rediscover = recompute = False
    with LOCK:
        st = S["settings"]
        for key, typ, lo, hi in (("scan_seconds", int, 15, 3600), ("max_dollars", float, 1, 100000),
                                 ("min_similarity", float, 0.3, 1), ("max_close_gap_days", int, 0, 60),
                                 ("max_loss_pct", float, 0, 100), ("min_profit", float, -1000, 100000),
                                 ("min_return", float, -1000, 100000), ("max_days", int, 1, 5000),
                                 ("odds_refresh_hours", float, 1, 720), ("notify_min_chance", float, 0, 100),
                                 ("notify_min_profit", float, 0, 100000)):
            if key in b and b[key] is not None:
                st[key] = min(hi, max(lo, typ(b[key])))
        if "phone_access" in b or "live_trading" in b:
            if not is_local():
                return fail("Phone access and live trading can only be changed on the laptop itself.")
        if b.get("notify_enabled") and not st.get("notify_topic"):
            st["notify_topic"] = phone.new_topic()
        if "robinhood_gold" in b:
            st["robinhood_gold"] = bool(b["robinhood_gold"])
            robinhood.set_gold(S["mk"].values(), st["robinhood_gold"])
        for key in ("live_trading", "include_value", "hide_sports", "phone_access", "notify_enabled"):
            if key in b:
                st[key] = bool(b[key])
        if b.get("sort") in ("soonest", "score", "profit"):
            st["sort"] = b["sort"]
        if "venues" in b:
            st["venues"].update({k: bool(v) for k, v in b["venues"].items() if k in st["venues"]})
            if any(k in ("robinhood", "gemini") and v for k, v in b["venues"].items()):
                rediscover = True                  # these are only loaded while switched on
        if "odds_api_key" in b:
            st["odds_api_key"] = (b["odds_api_key"] or "").strip()
            S["odds"]["ts"] = 0
            rediscover = True
        if "odds_sports" in b:
            st["odds_sports"] = [s for s in b["odds_sports"] if isinstance(s, str)][:20]
            S["odds"]["ts"] = 0
            rediscover = True
        _save("settings.json", st)
        recompute = any(k in b for k in ("max_loss_pct", "include_value", "max_dollars", "robinhood_gold"))
    if "phone_access" in b and TUNNEL:
        TUNNEL.start() if S["settings"]["phone_access"] else TUNNEL.stop()
    if "min_similarity" in b or "max_close_gap_days" in b or rediscover:
        FORCE_DISCOVER.set()
        WAKE.set()
    elif recompute:
        threading.Thread(target=compute, daemon=True).start()
    return ok()


@app.get("/api/odds_sports")
def odds_sports():
    key = S["settings"].get("odds_api_key")
    if not key:
        return fail("Add your Odds API key first.")
    try:
        sports, rem = venues.odds_sports(key)
        S["odds"]["sports"] = sports
        return ok(sports=[{"key": s["key"], "title": s["title"], "group": s["group"],
                           "outrights": s.get("has_outrights", False)} for s in sports],
                  selected=S["settings"]["odds_sports"], remaining=rem)
    except venues.OddsAPIError as e:
        return fail(e)
    except Exception as e:
        return fail(f"Couldn't reach The Odds API: {e}")


@app.get("/api/phone")
def phone_info():
    st = S["settings"]
    out = {"phone_access": st["phone_access"], "notify_enabled": st["notify_enabled"], "local": is_local(),
           "alerts": (S["notify"].get("log") or [])[:20],
           "link_status": TUNNEL.status if TUNNEL else "off", "link_error": TUNNEL.error if TUNNEL else None}
    if not is_local():
        return ok(**out)                   # PIN, topic and login codes are only shown on the laptop
    url = phone_url()
    topic = st.get("notify_topic") or ""
    login = f"{url}/m/{AUTH.magic_link()}" if url else None
    out.update(url=url, login_url=login, qr=phone.qr_svg(login) if login else None,
               pin=AUTH.pin() if st["phone_access"] else None,
               topic=topic, topic_url=f"{phone.NTFY}/{topic}" if topic else None,
               topic_qr=phone.qr_svg(f"{phone.NTFY}/{topic}") if topic else None)
    _save("phone.json", S["phone"])
    return ok(**out)


@app.post("/api/phone/reset_pin")
def reset_pin():
    if not is_local():
        return fail("Only from the laptop.")
    AUTH.reset()
    _save("phone.json", S["phone"])
    return ok()


@app.post("/api/phone/new_topic")
def new_topic():
    if not is_local():
        return fail("Only from the laptop.")
    S["settings"]["notify_topic"] = phone.new_topic()
    _save("settings.json", S["settings"])
    return ok()


@app.post("/api/notify_test")
def notify_test():
    st = S["settings"]
    if not st.get("notify_topic"):
        st["notify_topic"] = phone.new_topic()
        _save("settings.json", st)
    err = phone.push(st["notify_topic"], "Arb Scanner test ✅",
                     f"Notifications work. You'll get alerts for bets with ≥{st['notify_min_chance']:.0f}% chance of profit "
                     f"and ≥${st['notify_min_profit']:.2f} expected.", phone_url(), priority=3, tags="white_check_mark")
    return fail(err) if err else ok()


@app.post("/api/scan_now")
def scan_now():
    if (request.get_json(silent=True) or {}).get("full"):
        FORCE_DISCOVER.set()
    WAKE.set()
    return ok()


# ================================================================== main
if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="fake markets and fake money")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--port", type=int, default=PORT)
    args = ap.parse_args()
    DEMO = args.demo
    if DEMO:
        DATA = DATA / "demo"
        S["settings"] = _settings()
        S["pairs"] = _pairs()
        S["trades"] = _load("trades.json", [])
        S["creds"] = {}
    PORT = args.port
    connect_from_saved()
    TUNNEL = tunnel.Tunnel(DATA / "bin", PORT, on_url=announce)
    LINKS = None if DEMO else links.LinkChecker()
    if S["settings"]["phone_access"]:
        TUNNEL.start()
    import atexit
    atexit.register(TUNNEL.stop)
    threading.Thread(target=scanner_loop, daemon=True).start()
    url = f"http://127.0.0.1:{args.port}"
    print(f"\n  Arb Scanner is running{' (DEMO)' if DEMO else ''}: {url}")
    if S["settings"]["phone_access"]:
        print("  Phone link: starting… (QR code in Settings → Phone & notifications)")
    print("  Close this window to stop it.\n")
    if not args.no_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=args.port, debug=False, use_reloader=False, threaded=True)
