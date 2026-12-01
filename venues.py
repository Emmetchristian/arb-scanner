"""
Extra price sources beyond Kalshi and Polymarket US.

- PredictIt: public, free, no key. Mostly US elections. Trades are placed by hand on predictit.org.
- The Odds API (the-odds-api.com): one free key gives ~25 US sportsbooks plus the Novig and
  ProphetX exchanges. Used as extra lines and as a "fair price" reference.
"""
import json, re, urllib.parse, urllib.request

from engine import UA, Mkt, fdate, fnum, http_json

PREDICTIT_URL = "https://www.predictit.org/api/marketdata/all/"
ODDS_API = "https://api.the-odds-api.com/v4"

# Odds API books that are exchanges (both sides tradable) rather than sportsbooks.
ODDS_EXCHANGES = {"novig", "prophetx", "betopenly", "limitless"}
# Already covered directly, so skipped from the Odds API feed.
ODDS_SKIP = {"kalshi", "polymarket", "polymarket_us"}


# ---------------------------------------------------------------- PredictIt
def fetch_predictit():
    d = http_json(PREDICTIT_URL)
    out = []
    for m in d.get("markets", []):
        if m.get("status") != "Open":
            continue
        contracts = [c for c in m.get("contracts", []) if c.get("status") == "Open"]
        for c in contracts:
            name = (c.get("name") or "").strip()
            text = m["name"] if len(contracts) == 1 else f"{m['name']} — {name}"
            yes, no = fnum(c.get("bestBuyYesCost")), fnum(c.get("bestBuyNoCost"))
            x = Mkt(
                venue="predictit", id=str(c["id"]), text=text,
                yes_ask=yes if yes and 0 < yes < 1 else None,
                no_ask=no if no and 0 < no < 1 else None,
                close=fdate(c.get("dateEnd")) if c.get("dateEnd") not in (None, "NA") else None,
                url=m.get("url", ""), fee_model="profit10", kind="predictit",
                yes_label=name or "Yes", venue_name="PredictIt",
            )
            x.event = str(m.get("id"))
            x.exclusive = len(contracts) > 1        # one contract per candidate/bracket: exactly one wins
            out.append(x)
    return out


# ---------------------------------------------------------------- The Odds API
class OddsAPIError(Exception):
    pass


def _odds_get(path, params):
    url = f"{ODDS_API}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode() or "null")
            remaining = r.headers.get("x-requests-remaining")
            return data, (int(float(remaining)) if remaining not in (None, "") else None)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise OddsAPIError("The Odds API rejected the key (or this month's free credits are used up).")
        if e.code == 429:
            raise OddsAPIError("The Odds API rate limit or monthly quota was hit.")
        raise OddsAPIError(f"The Odds API: HTTP {e.code}")


def odds_sports(key):
    """List of sports (free: doesn't use credits)."""
    data, rem = _odds_get("/sports", {"apiKey": key})
    return [s for s in data if s.get("active")], rem


def _pretty_book(k):
    return {"draftkings": "DraftKings", "fanduel": "FanDuel", "betmgm": "BetMGM", "betrivers": "BetRivers",
            "williamhill_us": "Caesars", "fanatics": "Fanatics", "espnbet": "ESPN BET", "hardrockbet": "Hard Rock",
            "novig": "Novig", "prophetx": "ProphetX", "bovada": "Bovada", "betonlineag": "BetOnline",
            "mybookieag": "MyBookie", "lowvig": "LowVig", "ballybet": "Bally Bet", "betparx": "betPARX",
            "fliff": "Fliff", "betopenly": "BetOpenly", "limitless": "Limitless"}.get(k, k)


def fetch_odds(key, sports, outright_sports=(), regions="us,us_ex"):
    """Moneyline (h2h) odds for the chosen sports, plus outrights (futures) where the sport has them.
    Cost: 1 credit per region per sport per call (2 with the default regions)."""
    out, remaining = [], None
    for sport in sports:
        mkt = "outrights" if sport in outright_sports else "h2h"
        events, rem = _odds_get(f"/sports/{sport}/odds",
                                {"apiKey": key, "regions": regions, "markets": mkt, "oddsFormat": "decimal"})
        remaining = rem if rem is not None else remaining
        for ev in events or []:
            home, away = ev.get("home_team"), ev.get("away_team")
            title = ev.get("sport_title") or sport
            start = fdate(ev.get("commence_time"))
            for bk in ev.get("bookmakers", []):
                bkey = bk.get("key", "")
                if bkey in ODDS_SKIP:
                    continue
                for m in bk.get("markets", []):
                    outs = [o for o in m.get("outcomes", []) if fnum(o.get("price")) and fnum(o["price"]) > 1]
                    if len(outs) < 2:
                        continue
                    implied = [1 / fnum(o["price"]) for o in outs]
                    total = sum(implied)
                    for i, o in enumerate(outs):
                        name = o["name"]
                        if m["key"] == "h2h":
                            text = f"{title}: {name} to win — {away} at {home}" if away and home else f"{title}: {name} to win"
                        else:
                            text = f"{title}: {name}"
                        # Two-way market: betting "NO" on one side = betting the other side.
                        no = implied[1 - i] if len(outs) == 2 else None
                        out.append(Mkt(
                            venue=f"odds:{bkey}", id=f"{ev['id']}:{m['key']}:{name}", text=text,
                            yes_ask=round(implied[i], 4), no_ask=round(no, 4) if no else None,
                            close=start if m["key"] == "h2h" else None,
                            url="", fee_model="none",
                            kind="exchange" if bkey in ODDS_EXCHANGES else "sportsbook",
                            sport=True, fair=round(implied[i] / total, 4),
                            group=f"{ev['id']}:{m['key']}:{name}", yes_label=name,
                            venue_name=_pretty_book(bkey),
                        ))
    return out, remaining
