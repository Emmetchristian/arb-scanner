"""
Robinhood prediction markets — read-only price source. Bets on Robinhood are placed by hand in the
Robinhood app (Robinhood has no public trading API for event contracts).

Where the prices come from (no login needed):
- Each category page on robinhood.com/us/en/prediction-markets/<category>/ carries its events,
  contracts and current quotes in the page's built-in data (__NEXT_DATA__).
- Fresh quotes: api.robinhood.com/marketdata/event/contract/quotes/v1/?ids=<up to 20 ids>.

Robinhood lists contracts from several exchanges. Ones routed to Kalshi are the same order book as
Kalshi itself (plus Robinhood's fee), so they are skipped — you'd always do better on Kalshi directly.
Contracts on Rothera (Robinhood + Susquehanna's exchange), ForecastEx (Interactive Brokers) and
Crypto.com's exchange are separate order books and are what this module brings in.

Fees (robinhood.com/us/en/support/articles/event-contracts-overview, from June 1, 2026):
  commission = k × p × (1 − p) per contract, k = 10% (5% with Robinhood Gold), capped at $0.01 per
  contract, rounded up to the cent per trade; plus an exchange fee of up to $0.01 per contract.
  → fee_model "rh" in opps.py (we assume the full 1¢ exchange fee to stay conservative).
"""
import copy, json, re, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone

from engine import Mkt, fdate, fnum

SITE = "https://robinhood.com"
QUOTES = "https://api.robinhood.com/marketdata/event/contract/quotes/v1/"
BASE = "/us/en/prediction-markets/"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/130.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
# Category pages that carry non-Kalshi contracts (others are almost all Kalshi-routed). Unknown slugs
# fall back to the featured page, which is detected and skipped.
CATEGORIES = ["midterms", "elections", "politics", "economics", "financial", "commodities", "metals",
              "climate", "crypto", "education", "companies", "entertainment",
              "nfl", "nba", "nhl", "baseball", "college-football", "soccer", "wnba"]
SKIP_EXCHANGES = {"EXCHANGE_SOURCE_KALSHI"}
EXCHANGE_NAMES = {"EXCHANGE_SOURCE_ROTHERA": "Rothera", "EXCHANGE_SOURCE_FORECASTEX": "ForecastEx",
                  "EXCHANGE_SOURCE_CDNA": "Crypto.com", "EXCHANGE_SOURCE_KALSHI": "Kalshi"}
NEXT_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
COMMISSION = {False: 0.10, True: 0.05}          # by "has Robinhood Gold"
LOOSE_DAYS = 60                                  # long-dated expiry = a deadline, not the payout date


class RobinhoodError(Exception):
    pass


def _get(url, timeout=40, tries=3):
    """GET with a couple of retries: Robinhood's site sometimes answers an automated request with an
    error (e.g. 404 / 403 / 429) and then serves the same page fine a few seconds later."""
    last = None
    for i in range(tries):
        req = urllib.request.Request(url, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (403, 404, 408, 429, 500, 502, 503, 504):
                raise
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
        time.sleep(2 + 4 * i)
    raise last


def _page_props(slug):
    html = _get(SITE + BASE + (slug + "/" if slug else ""))
    m = NEXT_RE.search(html)
    if not m:
        raise RobinhoodError("Robinhood's page layout changed (no page data found).")
    return (json.loads(m.group(1)).get("props") or {}).get("pageProps") or {}


def _slugify(s):
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower().replace("'", "")).strip("-")


def _price(x):
    v = fnum(x)
    return v if v is not None and 0 < v < 1 else None


def _text(ev, c, n_contracts):
    """Question used for matching: the contract's own 'Will …?' sentence when it has one."""
    desc = (c.get("description") or "").strip()
    if desc.endswith("?") and len(desc) < 220:
        return desc
    name = (ev.get("name") or "").strip()
    label = (c.get("displayLongName") or c.get("name") or "").strip()
    return f"{name} — {label}" if label and n_contracts > 1 else name


def _apply_quote(m, q):
    m.yes_ask = _price(q.get("yes_ask_price"))
    m.no_ask = _price(q.get("no_ask_price"))
    m.yes_size = fnum(q.get("ask_size")) or 0.0        # YES offered at the ask
    m.no_size = fnum(q.get("bid_size")) or 0.0         # a YES bid at p = a NO for sale at 1 − p
    return m


def _to_mkt(ev, c, quote, gold=False, now=None):
    if c.get("exchange") in SKIP_EXCHANGES:
        return None
    if "TRADABLE" not in (c.get("tradability") or "") or "UNTRADABLE" in (c.get("tradability") or ""):
        return None
    if not quote or (quote.get("state") or "active") != "active":
        return None
    contracts = ev.get("eventContracts") or {}
    label = (c.get("displayLongName") or c.get("name") or "Yes").strip()
    slug = (ev.get("urlSlugs") or [""])[0]
    close = fdate(c.get("expectedExpirationTime")) or fdate(c.get("expirationDate"))
    exch = EXCHANGE_NAMES.get(c.get("exchange"), (c.get("exchange") or "").replace("EXCHANGE_SOURCE_", "").title())
    m = Mkt(
        venue="robinhood", id=c["id"], text=_text(ev, c, len(contracts)),
        yes_ask=None, no_ask=None, close=close,
        url=f"{SITE}{BASE}{_slugify(ev.get('category'))}/events/{slug}/" if slug else SITE + BASE,
        fee_rate=COMMISSION[bool(gold)], fee_model="rh", tick=0.01,
        yes_label=label, kind="exchange", sport=bool(ev.get("isSports")),
        venue_name="Robinhood",
    )
    _apply_quote(m, quote)
    if m.yes_ask is None and m.no_ask is None:
        return None
    m.event = ev.get("id")
    m.exclusive = bool(ev.get("mutuallyExclusive")) and len(contracts) > 1
    m.exchange = exch
    m.symbol = c.get("symbol")
    now = now or datetime.now(timezone.utc)
    m.close_loose = bool(close and (close - now).days > LOOSE_DAYS)
    return m


def parse_page(pp, gold=False, seen=None):
    """Page data → markets (skips Kalshi-routed contracts and events already seen)."""
    seen = set() if seen is None else seen
    quotes = pp.get("quotes") or {}
    out, now = [], datetime.now(timezone.utc)
    for ev in pp.get("events") or []:
        if ev.get("id") in seen:
            continue
        seen.add(ev.get("id"))
        for c in (ev.get("eventContracts") or {}).values():
            m = _to_mkt(ev, c, quotes.get(c.get("id")), gold, now)
            if m:
                out.append(m)
    return out


def fetch_robinhood(gold=False, progress=None, categories=CATEGORIES):
    """Every non-Kalshi Robinhood contract. Returns (markets, problem) — problem is None or a short
    note about pages Robinhood didn't serve this time."""
    seen, out, failed = set(), [], []
    fallback = set()
    try:
        featured = _page_props("")
        fallback = {e.get("id") for e in (featured.get("events") or [])[:15]}
        out += parse_page(featured, gold, seen)
    except Exception as e:
        failed.append(f"home page ({_why(e)})")
    for slug in categories:
        if progress:
            progress(f"Loading Robinhood ({slug})… {len(out):,} contracts")
        try:
            pp = _page_props(slug)
        except Exception as e:
            failed.append(f"{slug} ({_why(e)})")
            if len(failed) >= 5 and not out:
                break                                 # Robinhood is refusing us right now; don't hammer it
            continue
        ids = [e.get("id") for e in (pp.get("events") or [])[:15]]
        if fallback and ids and set(ids) == fallback:
            continue                                  # unknown category → Robinhood showed the featured page
        out += parse_page(pp, gold, seen)
        time.sleep(0.5)
    problem = None
    if failed:
        problem = (f"Robinhood didn't serve {len(failed)} of {len(categories) + 1} pages"
                   f" (e.g. {failed[0]})")
    if not out:
        raise RobinhoodError(problem or "Robinhood returned no contracts.")
    return out, problem


def _why(e):
    return f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__


# ---------------------------------------------------------------- cache of the last good list
_KEEP = ("id", "text", "close", "url", "yes_label", "sport", "fee_rate")
_EXTRA = ("event", "exclusive", "exchange", "symbol", "close_loose")


def save_cache(path, markets):
    rows = []
    for m in markets:
        r = {k: getattr(m, k) for k in _KEEP}
        r["close"] = m.close.isoformat() if m.close else None
        r.update({k: getattr(m, k, None) for k in _EXTRA})
        rows.append(r)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"saved": time.time(), "markets": rows}))
    tmp.replace(path)


def load_cache(path, gold=False):
    """Markets from the last good load (prices are refreshed separately). Returns (markets, saved_time)."""
    try:
        d = json.loads(path.read_text())
    except Exception:
        return [], None
    out = []
    for r in d.get("markets") or []:
        m = Mkt(venue="robinhood", id=r["id"], text=r["text"], yes_ask=None, no_ask=None,
                close=fdate(r.get("close")), url=r.get("url") or SITE + BASE,
                fee_rate=COMMISSION[bool(gold)], fee_model="rh", tick=0.01, yes_label=r.get("yes_label") or "Yes",
                kind="exchange", sport=bool(r.get("sport")), venue_name="Robinhood")
        for k in _EXTRA:
            setattr(m, k, r.get(k))
        out.append(m)
    return out, d.get("saved")


def robinhood_quotes(markets):
    """Fresh prices for {instrument_id: Mkt}. Returns updated copies (closed/missing ones left out)."""
    ids, out = list(markets), {}
    for i in range(0, len(ids), 20):
        chunk = ids[i:i + 20]
        try:
            d = json.loads(_get(QUOTES + "?" + urllib.parse.urlencode({"ids": ",".join(chunk)}), timeout=20))
        except Exception:
            for k in chunk:                          # keep the old price rather than dropping the market
                out[k] = markets[k]
            continue
        for row in d.get("data") or []:
            q = row.get("data") if isinstance(row, dict) else None
            if not q or q.get("state") != "active":
                continue
            iid = q.get("instrument_id")
            if iid in markets:
                m = _apply_quote(copy.copy(markets[iid]), q)
                if m.yes_ask is not None or m.no_ask is not None:
                    out[iid] = m
    return out


def set_gold(markets, gold):
    for m in markets:
        if m.venue == "robinhood":
            m.fee_rate = COMMISSION[bool(gold)]
