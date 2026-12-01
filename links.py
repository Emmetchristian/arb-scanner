"""
Double-checks the "Open ↗" link on every bet, so it lands on that exact market on the site.

How each site is checked (in the background; results are cached):
- Kalshi: asks Kalshi's API for the event, takes its real series ticker and title, and builds
  kalshi.com/markets/<series>/<slug>/<event> (the only form that loads a market page).
- Polymarket US: finds which event the market belongs to through Polymarket's events API (only events
  that really contain this market are accepted) and links polymarket.us/event/<event>.
- Robinhood: loads the event page and accepts it only if Robinhood answers with the page (not a 404);
  if Robinhood redirects to the right category, the final address is used.
- PredictIt: the address comes from PredictIt's own API; it's checked to answer.
- Gemini / sportsbooks: no per-market page we can verify, so the link goes to the site and is marked
  as such.

Each leg gets  l["link"] = {"status": "ok" | "checking" | "fallback" | "none", "note": "..."}.
"""
import json, threading, time, urllib.error, urllib.parse, urllib.request

import engine

TTL_OK = 12 * 3600
TTL_BAD = 1800
BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/130.0 Safari/537.36", "Accept": "text/html,*/*;q=0.8"}


def _status(url, timeout=20):
    """(HTTP status, final URL after redirects) for a web page."""
    req = urllib.request.Request(url, headers=BROWSER_UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(2048)
            return r.status, r.geturl()
    except urllib.error.HTTPError as e:
        return e.code, url


class LinkChecker:
    def __init__(self):
        self.cache = {}          # market key -> {"url", "status", "note", "ts"}
        self.queue = {}          # market key -> info needed to check it
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.ev_cache = {}       # kalshi event ticker -> (series, title)
        threading.Thread(target=self._loop, daemon=True).start()

    # ------------------------------------------------------------------ public
    def apply(self, opps, markets):
        """Put checked links on every leg; queue unchecked ones."""
        now = time.time()
        added = False
        with self.lock:
            for o in opps:
                for l in o["legs"]:
                    c = self.cache.get(l["key"])
                    fresh = c and now - c["ts"] < (TTL_OK if c["status"] == "ok" else TTL_BAD)
                    if fresh:
                        l["url"] = c["url"] or l.get("url")
                        l["link"] = {"status": c["status"], "note": c["note"]}
                        continue
                    m = markets.get(l["key"])
                    if l["key"] not in self.queue and m is not None:
                        self.queue[l["key"]] = {"venue": m.venue, "id": m.id, "url": m.url,
                                                "event": getattr(m, "event", None), "text": m.text}
                        added = True
                    l["link"] = {"status": "checking", "note": "Checking this link…"} if not c else \
                        {"status": c["status"], "note": c["note"]}
                    if c:
                        l["url"] = c["url"] or l.get("url")
        if added:
            self.wake.set()

    def get(self, key):
        return self.cache.get(key)

    # ------------------------------------------------------------------ worker
    def _loop(self):
        while True:
            self.wake.wait(30)
            self.wake.clear()
            with self.lock:
                todo, self.queue = dict(self.queue), {}
            if not todo:
                continue
            by_venue = {}
            for k, info in todo.items():
                by_venue.setdefault(info["venue"].split(":")[0], {})[k] = info
            for venue, items in by_venue.items():
                try:
                    res = getattr(self, f"_check_{venue}", self._check_other)(items)
                except Exception as e:
                    res = {k: (i["url"], "fallback", f"Couldn't check this link ({type(e).__name__}).")
                           for k, i in items.items()}
                with self.lock:
                    for k, (url, status, note) in res.items():
                        self.cache[k] = {"url": url, "status": status, "note": note, "ts": time.time()}

    # ------------------------------------------------------------------ per site
    def _check_kalshi(self, items):
        out = {}
        for k, i in items.items():
            ev = i["event"] or i["id"].rsplit("-", 1)[0]
            if ev not in self.ev_cache:
                try:
                    d = engine.http_json(f"{engine.KALSHI_API}/events/{urllib.parse.quote(ev)}", timeout=15)
                    e = d.get("event") or {}
                    self.ev_cache[ev] = (e.get("series_ticker"), e.get("title"))
                except urllib.error.HTTPError as e:
                    self.ev_cache[ev] = (None, None) if e.code == 404 else None
                except Exception:
                    self.ev_cache[ev] = None
                time.sleep(0.1)
            got = self.ev_cache.get(ev)
            if got is None:
                self.ev_cache.pop(ev, None)
                out[k] = (i["url"], "fallback", "Couldn't reach Kalshi to check this link; it may still work.")
            elif not got[0]:
                out[k] = ("https://kalshi.com", "fallback",
                          "Kalshi doesn't list this event any more (it may have closed); opens Kalshi's home page.")
            else:
                out[k] = (engine.kalshi_url(ev, got[0], got[1]), "ok", f"Opens Kalshi's page for {ev}.")
        return out

    def _check_poly(self, items):
        want = {k: engine.poly_event_guesses(i["id"]) for k, i in items.items()}
        cands = sorted({c for cs in want.values() for c in cs})
        found = {}                               # event slug -> set(market slugs)
        for n in range(0, len(cands), 20):
            chunk = cands[n:n + 20]
            d = engine.http_json(f"{engine.POLY_GATEWAY}/v1/events", {"slug": chunk, "limit": 20}, timeout=30)
            for e in d.get("events") or []:
                found[e.get("slug")] = {m.get("slug") for m in e.get("markets") or []}
        out = {}
        for k, cs in want.items():
            slug = items[k]["id"]
            ev = next((c for c in cs if slug in found.get(c, ())), None)
            if ev:
                out[k] = (engine.poly_url(ev), "ok", "Opens the Polymarket US event this market belongs to.")
            else:
                out[k] = ("https://polymarket.us", "fallback",
                          "Couldn't find this market's event page; opens Polymarket US — search for the market there.")
        return out

    def _check_robinhood(self, items):
        out, seen = {}, {}
        for k, i in items.items():
            url = i["url"]
            if url not in seen:
                try:
                    seen[url] = _status(url)
                except Exception:
                    seen[url] = (None, url)
                time.sleep(0.2)
            code, final = seen[url]
            if code == 200:
                out[k] = (final, "ok", "Opens this event in Robinhood. Place the bet in the Robinhood app or site.")
            elif code is None:
                out[k] = (url, "fallback", "Couldn't reach Robinhood to check this link; it may still work.")
            else:
                out[k] = ("https://robinhood.com/us/en/prediction-markets/", "fallback",
                          "Robinhood's page for this event wasn't found; opens Robinhood prediction markets — "
                          "search for the event there.")
        return out

    def _check_predictit(self, items):
        out = {}
        for k, i in items.items():
            url = i["url"] or ""
            if not url.startswith("https://www.predictit.org/markets/detail/"):
                out[k] = ("https://www.predictit.org/markets", "fallback", "Opens PredictIt's market list.")
                continue
            try:
                code, final = _status(url)
            except Exception:
                code, final = None, url
            out[k] = (final, "ok", "Opens this market on PredictIt.") if code == 200 else \
                (url, "fallback", "PredictIt didn't confirm this page; it may still work.")
        return out

    def _check_gemini(self, items):
        return {k: ("https://www.gemini.com/predictions", "fallback",
                    "Gemini has no per-market link we can verify; opens Gemini Predictions — search for the event.")
                for k in items}

    def _check_other(self, items):
        return {k: (i["url"] or None, "none" if not i["url"] else "fallback",
                    "Sportsbook bet: open the book's app and find this game." if not i["url"] else "Not checked.")
                for k, i in items.items()}
