"""
Market data, matching and arbitrage math for Kalshi <-> Polymarket US.
Public data only; nothing in this file needs your keys.
"""
import heapq, json, math, re, urllib.parse, urllib.request
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher

KALSHI_API = "https://external-api.kalshi.com/trade-api/v2"
KALSHI_PATH_PREFIX = "/trade-api/v2"
POLY_GATEWAY = "https://gateway.polymarket.us"
UA = {"User-Agent": "arb-scanner-app/1.0", "Accept": "application/json"}

STOP = set("""will the a an of in on by to be is for and or at as vs v before after
than this that with from does do any get win wins who which what party election""".split())

# The two exchanges word the same thing differently ("Pro Baseball Championship" vs
# "World Series Champion"), so both sides are rewritten into one vocabulary before matching.
PHRASES = [
    ("world series", "mlb champion"), ("pro baseball", "mlb"), ("major league baseball", "mlb"),
    ("super bowl", "nfl champion"), ("pro football", "nfl"),
    ("nba finals", "nba champion"), ("pro basketball", "nba"),
    ("stanley cup", "nhl champion"), ("pro hockey", "nhl"),
    ("major league soccer", "mls"), ("pro soccer", "mls"),
    ("most valuable player", "mvp"), ("cy young award", "cy young"), ("rookie of the year", "roy"),
    ("national league", "nl"), ("american league", "al"),
    ("united states", "us"), ("u.s.", "us"), ("u.s ", "us "),
    ("house of representatives", "house"),
    ("year-over-year", "yoy"), ("year over year", "yoy"), ("month-over-month", "mom"), ("month over month", "mom"),
    ("over/under", "total"), ("o/u", "total"),
    # politics wording differences between Kalshi and PredictIt
    ("which party will win", "win"), ("which party will control", "win"), ("will control the", "win the"),
    ("senate race", "senate"), ("senate election", "senate"), ("us senate", "senate"), ("u.s. senate", "senate"),
    ("house race", "house"), ("house election", "house"), ("presidential election", "president"),
    ("for the presidency", "president"), ("presidential nomination", "president nomination"),
]
# Words that change WHAT is being bet on. If one market has one of these and the other
# doesn't, they're different bets (e.g. "Team A beats Team B" vs "Team A wins the conference").
QUALIFIERS = set("""beat beats defeat spread score exact total over under margin seat seats series game games
map maps round set sets half quarter period inning first last nfc afc conference division league pennant
playoff playoffs qualify qualifies undefeated regular mvp cy roy rookie award leader most fewest least
point points rebound assist yard yards touchdown goal goals strikeout hit hits run runs record wins losses
nominee nomination primary runoff popular electoral control majority margin percent above below between
price close high low""".split())

WORD_MAP = {"championship": "champion", "champions": "champion", "champ": "champion",
            "winner": "champion", "title": "champion",
            "democrat": "democratic", "democrats": "democratic", "democratics": "democratic", "dem": "democratic",
            "dems": "democratic", "republicans": "republican", "gop": "republican", "rep": "republican",
            "nominee": "nomination", "presidency": "president", "presidential": "president"}


VENUE_NAMES = {"kalshi": "Kalshi", "poly": "Polymarket US", "predictit": "PredictIt", "gemini": "Gemini", "robinhood": "Robinhood"}

SPORT_PREFIXES = ("KXNFL", "KXNBA", "KXWNBA", "KXMLB", "KXNHL", "KXNCAA", "KXMLS", "KXEPL", "KXUCL", "KXUEL",
                  "KXATP", "KXWTA", "KXITF", "KXPGA", "KXLPGA", "KXUFC", "KXBOX", "KXF1", "KXNASCAR", "KXINDY",
                  "KXBUNDES", "KXLALIGA", "KXSERIEA", "KXLIGUE", "KXLIGA", "KXBRASIL", "KXCS2", "KXLOL", "KXDOTA",
                  "KXVAL", "KXOW", "KXESOCCER", "KXEFOOTBALL", "KXEBASKET", "KXDARTS", "KXCRICKET", "KXRUGBY",
                  "KXGOLF", "KXTENNIS", "KXSOCCER", "KXFIFA", "KXWC", "KXOLY", "KXHEISMAN", "KXSB", "KXSUPERBOWL",
                  "KXWORLDSERIES", "KXSTANLEY", "KXMARMAD", "KXCFB", "KXCBB", "KXKBO", "KXNPB", "KXAFL", "KXNRL")


def kalshi_is_sport(ticker):
    t = ticker.upper()
    return t.startswith(SPORT_PREFIXES) or bool(re.search(r"GAME|MATCH|SERIES-|TOTAL|SPREAD", t.split("-")[0]))


# ---------------------------------------------------------------- helpers
def http_json(url, params=None, method="GET", body=None, headers=None, timeout=20):
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    data = json.dumps(body).encode() if body is not None else None
    h = dict(UA)
    if data is not None:
        h["Content-Type"] = "application/json"
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode()
        return json.loads(raw) if raw else {}


def fnum(x):
    if isinstance(x, dict):            # Amount objects {"value": "0.55", "currency": "USD"}
        x = x.get("value")
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def fdate(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def ceil_cent(x):
    return math.ceil(round(x * 100, 6)) / 100


# ---------------------------------------------------------------- data model
@dataclass
class Mkt:
    venue: str                 # "kalshi" | "poly"
    id: str                    # Kalshi ticker / Polymarket US slug
    text: str                  # question used for matching and display
    yes_ask: float | None      # cost to buy YES (dollars)
    no_ask: float | None       # cost to buy NO (dollars)
    yes_size: float = 0.0      # contracts available at yes_ask (0 = unknown)
    no_size: float = 0.0
    close: datetime | None = None
    url: str = ""
    fee_rate: float = 0.07     # taker fee coefficient: fee = rate * n * p * (1-p)
    tick: float = 0.01
    yes_label: str = "Yes"
    fee_model: str = "pq"      # "pq": fee = rate*p*(1-p) up front · "profit10": 10% of winnings · "none"
    kind: str = "exchange"     # "exchange" | "sportsbook" | "predictit"
    sport: bool = False
    fair: float | None = None  # no-vig probability, when the source gives one (sportsbooks)
    group: str = ""            # same outcome at several books (Odds API) shares a group
    venue_name: str = ""

    @property
    def key(self):
        return f"{self.venue}:{self.id}"

    def public(self):
        d = asdict(self)
        d["close"] = self.close.isoformat() if self.close else None
        d["key"] = self.key
        d["venue_name"] = self.venue_name or VENUE_NAMES.get(self.venue, self.venue)
        return d


# ---------------------------------------------------------------- Kalshi (public)
def _kalshi_year(event_ticker, title):
    """Kalshi often leaves the year out of the title ("Will Democrats win the Senate race in Georgia?")
    and puts it in the ticker (SENATEGA-26, CONTROLH-2026, KXPRESNOMR-28)."""
    if re.search(r"\b20\d\d\b", title):
        return None
    parts = (event_ticker or "").split("-")
    if len(parts) < 2:
        return None
    m4 = re.match(r"(20\d\d)", parts[1])
    if m4:
        return m4.group(1)
    m2 = re.match(r"(\d\d)", parts[1])
    if m2 and 24 <= int(m2.group(1)) <= 40:
        return "20" + m2.group(1)
    return None


def _slug(s, n=60):
    return (re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:n].strip("-")) or "market"


def kalshi_url(event_ticker, series_ticker=None, title=None):
    """Kalshi's market pages live at /markets/<series>/<any-slug>/<event>. (/markets/<event> alone
    only shows a blank loading page.) The series is the event ticker's first part unless told otherwise."""
    ev = (event_ticker or "").lower()
    series = (series_ticker or ev.split("-")[0]).lower()
    return f"https://kalshi.com/markets/{series}/{_slug(title)}/{ev}"


def poly_url(event_slug):
    return f"https://polymarket.us/event/{event_slug}"


def poly_event_guesses(market_slug):
    """Polymarket US market slugs are '<prefix>-<event slug>-<outcome / line>', e.g.
    tec-mlb-champ-2026-09-27-tb → mlb-champ-2026-09-27, asc-nfl-dal-phi-2026-10-26-2h-pos-14pt5 →
    nfl-dal-phi-2026-10-26, tec-wnba-champion-2026-10-31-w-atl → wnba-champion-2026-10-31-w.
    Returns candidates, most likely first (the link checker confirms which one really holds the market)."""
    parts = (market_slug or "").split("-")
    rest = parts[1:]
    out = []
    d = next((i for i in range(len(rest) - 2) if re.fullmatch(r"20\d\d", rest[i])
              and re.fullmatch(r"\d\d", rest[i + 1]) and re.fullmatch(r"\d\d", rest[i + 2])), None)
    cands = []
    if d is not None:
        cands += ["-".join(rest[:d + 3]), "-".join(rest[:d + 4])]
    cands += ["-".join(rest[:-1]), "-".join(rest), market_slug]
    for c in cands:
        if c and c not in out:
            out.append(c)
    return out


def _kalshi_mkt_base(m):
    t = m.get("ticker", "")
    title = m.get("title") or ""
    yr = _kalshi_year(m.get("event_ticker"), title)
    if yr:
        title = title.rstrip("?") + f" ({yr})?" if title.endswith("?") else f"{title} ({yr})"
    sub = m.get("yes_sub_title") or m.get("subtitle") or ""
    text = title if not sub or sub.lower() in title.lower() else f"{title} — {sub}"
    return Mkt(
        venue="kalshi", id=t, text=text,
        yes_ask=fnum(m.get("yes_ask_dollars")),
        no_ask=fnum(m.get("no_ask_dollars")),
        yes_size=fnum(m.get("yes_ask_size_fp")) or 0.0,
        no_size=fnum(m.get("no_ask_size_fp")) or 0.0,
        close=fdate(m.get("expected_expiration_time")) or fdate(m.get("close_time")),
        url=kalshi_url(m.get("event_ticker") or t.rsplit("-", 1)[0], m.get("series_ticker"), m.get("title")),
        fee_rate=0.07, yes_label=sub or "Yes", sport=kalshi_is_sport(t),
    )


def _kalshi_mkt(m):
    x = _kalshi_mkt_base(m)  # noqa
    if (m.get("event_ticker") or x.id).upper().startswith("KXSTATELEG"):
        # "Who will win the Florida Senate?" here means the STATE senate, not Florida's U.S. Senate seat.
        if "state" not in x.text.lower():
            x.text = re.sub(r"\b(Senate|House|Assembly)\b", r"State \1", x.text, count=1)
    x.event = m.get("event_ticker") or x.id.rsplit("-", 1)[0]
    return x


def fetch_kalshi(max_pages=150, progress=None):
    """Every open Kalshi market (parlay combos excluded by the server). Large: ~2 MB per page."""
    out, cursor = [], None
    for _ in range(max_pages):
        p = {"status": "open", "limit": 1000, "mve_filter": "exclude"}
        if cursor:
            p["cursor"] = cursor
        d = http_json(f"{KALSHI_API}/markets", p, timeout=60)
        for m in d.get("markets", []):
            if m.get("ticker", "").startswith("KXMVE"):
                continue
            if m.get("yes_ask_dollars") is None and m.get("no_ask_dollars") is None:
                continue                      # nobody selling either side: can't be traded
            out.append(_kalshi_mkt(m))
        if progress:
            progress(f"Loading Kalshi markets… {len(out):,}")
        cursor = d.get("cursor")
        if not cursor:
            break
    return out


def kalshi_quotes(tickers):
    """Fresh prices for specific Kalshi markets, 100 per request."""
    out, tickers = {}, list(tickers)
    for i in range(0, len(tickers), 100):
        d = http_json(f"{KALSHI_API}/markets", {"tickers": ",".join(tickers[i:i + 100]), "limit": 1000})
        for m in d.get("markets", []):
            out[m["ticker"]] = _kalshi_mkt(m)
    return out


def refresh_kalshi(m: Mkt):
    """Live top of book. Kalshi lists bids only: YES ask = 1 - best NO bid, and vice versa."""
    d = http_json(f"{KALSHI_API}/markets/{m.id}/orderbook", {"depth": 5})
    ob = d.get("orderbook_fp") or {}
    yes_bids = [(fnum(p), fnum(q)) for p, q in (ob.get("yes_dollars") or [])]
    no_bids = [(fnum(p), fnum(q)) for p, q in (ob.get("no_dollars") or [])]
    best_yes_bid = max(yes_bids, default=None, key=lambda x: x[0])
    best_no_bid = max(no_bids, default=None, key=lambda x: x[0])
    m.yes_ask, m.yes_size = (round(1 - best_no_bid[0], 4), best_no_bid[1]) if best_no_bid else (None, 0.0)
    m.no_ask, m.no_size = (round(1 - best_yes_bid[0], 4), best_yes_bid[1]) if best_yes_bid else (None, 0.0)
    return m


# ---------------------------------------------------------------- Polymarket US (public)
def _poly_fee_rate(m):
    fc = fnum(m.get("feeCoefficient"))
    if fc is None:
        return 0.05
    return fc / 100 if fc > 1 else fc          # accept 5 or 0.05


def _poly_mkt(m):
    sides = m.get("marketSides") or []
    if len(sides) != 2:
        return None
    status = m.get("status") or ""
    if status and status != "MARKET_STATUS_OPEN":
        return None
    long_side = next((s for s in sides if s.get("long")), sides[0])
    label = (long_side.get("description") or "Yes").strip()
    q = (m.get("question") or "").strip()
    title = (m.get("title") or "").strip()
    sub = (m.get("subtitle") or "").strip()
    text = q or title
    if title and title.lower() not in text.lower():
        text += f" — {title}"
    # subtitles like "10-2-2" are team records, not part of the question
    if sub and not re.fullmatch(r"[\d\s\-–/.]+", sub) and sub.lower() not in text.lower():
        text += f" ({sub})"
    if label.lower() != "yes" and label.lower() not in text.lower():
        text += f" — {label}"
    # Polymarket US quotes everything on the YES (long) side: buying NO costs 1 - best YES bid.
    bid, ask = fnum(m.get("bestBidQuote")), fnum(m.get("bestAskQuote"))
    return Mkt(
        venue="poly", id=m.get("slug", ""), text=text,
        yes_ask=ask, no_ask=(round(1 - bid, 4) if bid is not None else None),
        close=fdate(m.get("endDate")),
        url=poly_url(poly_event_guesses(m.get("slug", ""))[0]),
        fee_rate=_poly_fee_rate(m),
        tick=fnum(m.get("orderPriceMinTickSize")) or 0.01,
        yes_label=label,
        sport=(m.get("category") or "").lower() == "sports" or bool(m.get("sportsMarketType")),
    )


def fetch_poly(max_pages=200, page=200, progress=None):
    out = []
    for i in range(max_pages):
        d = http_json(f"{POLY_GATEWAY}/v1/markets",
                      {"active": "true", "closed": "false", "limit": page, "offset": i * page}, timeout=60)
        rows = d.get("markets", []) if isinstance(d, dict) else d
        if not rows:
            break
        out += [x for x in map(_poly_mkt, rows) if x]
        if progress:
            progress(f"Loading Polymarket US markets… {len(out):,}")
        if len(rows) < page:
            break
    return out


def poly_quotes(slugs):
    """Fresh prices for specific Polymarket US markets, 50 per request."""
    out, slugs = {}, list(slugs)
    for i in range(0, len(slugs), 50):
        d = http_json(f"{POLY_GATEWAY}/v1/markets", {"slug": slugs[i:i + 50], "limit": 50})
        for m in d.get("markets", []):
            x = _poly_mkt(m)
            if x:
                out[x.id] = x
    return out


def refresh_poly(m: Mkt):
    d = http_json(f"{POLY_GATEWAY}/v1/markets/{m.id}/bbo")
    md = d.get("marketData", d)
    bid, ask = fnum(md.get("bestBid")), fnum(md.get("bestAsk"))
    m.yes_ask = ask
    m.yes_size = fnum(md.get("askDepth")) or 0.0
    m.no_ask = round(1 - bid, 4) if bid is not None else None
    m.no_size = fnum(md.get("bidDepth")) or 0.0
    return m


# ---------------------------------------------------------------- matching
def tokens(s):
    s = " " + s.lower().replace("’", "'") + " "
    for a, b in PHRASES:
        s = s.replace(a, b)
    s = re.sub(r"[^a-z0-9.$% ]+", " ", s)
    out = []
    for t in s.split():
        t = t.strip(".")
        if not re.fullmatch(r"[\d.]+%?", t):
            t = t.replace(".", "")              # "j.d." -> "jd"
        if not t or t in STOP:
            continue
        t = WORD_MAP.get(t, t)
        if len(t) > 4 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]                       # brewers -> brewer, so plurals match
        out.append(t)
    return out


# Words that mean "gets to a stage" rather than "wins the whole thing". A finalist / conference
# champion / playoff team is a different bet from the overall winner, so pairs whose stage differs
# are never matched or traded.
STAGE_PHRASES = [
    (r"\bnfc\b|\bafc\b|\bconference (champion|championship|winner|title|finals?)\b|\b(eastern|western|east|west) conference\b", "conference"),
    (r"\b(al|nl|american league|national league) (champion|pennant|winner)\b|\bpennant\b|\balcs\b|\bnlcs\b", "league-pennant"),
    (r"\bdivision (champion|winner|title)\b|\bwin(s)? the [a-z ]*division\b", "division"),
    (r"\bsemi-?finals?\b|\bsemifinalist\b|\bfinal four\b", "semifinal"),
    (r"\bquarter-?finals?\b", "quarterfinal"),
    (r"\bfinalists?\b|\b(reach|reaches|reached|make|makes|advance|advances|advance to|play in|appear in|get to|gets to)\b[a-z0-9' .]{0,40}?\b(final|finals|championship game|title game|super bowl|world series|cup final)\b|\bruns?[- ]up\b|\brunner[- ]up\b", "finalist"),
    (r"\bmake(s)? (the )?playoffs\b|\bplayoff (berth|spot|team)\b|\bqualif(y|ies) for\b|\bpostseason\b", "playoffs"),
    (r"\btop[ -]?(2|3|4|5|6|8|10)\b|\btop (two|three|four|five|six|eight|ten)\b|\bpodium\b|\bplace\b", "top-n"),
    (r"\brelegat", "relegation"),
    (r"\b[a-z.]+ beats [a-z.]+\b|\bvs\.? [a-z]+ (in the )?(final|championship)\b|\bexact (matchup|finalists)\b", "matchup"),
]


def stage(text):
    """Which stage-of-competition words a question contains (empty = plain 'who wins' or non-sports)."""
    t = " " + text.lower() + " "
    return frozenset(name for pat, name in STAGE_PHRASES if re.search(pat, t))


# ---------------------------------------------------------------- "is this the same bet?"
# Every question gets a TYPE: the kind of thing being bet on. Two markets can only be paired when
# their types are identical, they name the same US states / districts, the same years, and their
# outcome labels (the part after " — ", or the market's YES label) name the same team / person / party.
# A plain "who wins X" question has an empty type.
_QTYPE_PATTERNS = [
    ("closest", r"\b(closest|tightest|narrowest|most competitive)\b"),
    ("margin", r"\bmargins?\b|\bby (more|less|fewer) than\b|\bby at (least|most)\b|\bwins? by\b|\bwinning by\b"
               r"|\bspreads?\b|\bpoint spread\b|\b\d+(\.\d+)?\s*(-|–|to)\s*\d+(\.\d+)?\s*(%|points?|pts)"),
    ("turnout", r"\bturnout\b"),
    ("popular-vote", r"\bpopular vote\b"),
    ("electoral-votes", r"\belectoral (college|votes?)\b"),
    ("flip", r"\bflip(s|ped|ping)?\b|\bswitch(es|ed)? part(y|ies)\b|\bchange(s)? hands\b|\bpick(s|ed)? up\b"),
    ("first-called", r"\bfirst to\b|\bcalled (by|for|before)\b|\bfirst (called|projected|declared)\b"
                     r"|\bannounced by\b|\bprojected by\b|\bconcede"),
    ("recount", r"\brecount\b"),
    ("runoff", r"\brun-?offs?\b"),
    ("primary", r"\bprimar(y|ies)\b|\bcaucus(es)?\b"),
    ("nomination", r"\bnominee\b|\bnominat(ion|ed|e)\b"),
    ("count", r"\bhow many\b|\bnumber of\b|\b\d+ or (more|fewer|less)\b|\b\d+\s*(to|-|–)\s*\d+ seats\b"
              r"|\bseats? (won|held|will)\b|\b(house|senate) seats\b"),
    ("threshold", r"\babove\b|\bbelow\b|\bover\b|\bunder\b|\bat least\b|\bat most\b|\bmore than\b|\bless than\b"
                  r"|\bfewer than\b|\bor (higher|lower|more|fewer|less)\b|\bexceed|\bgreater than\b|\bhigher than\b"
                  r"|\blower than\b|[<>≥≤]"),
    ("mention", r"\bsays?\b|\bsaid\b|\bmention(s|ed)?\b|\butter(s|ed)?\b|\btweets?\b|\bpost(s|ed)? on\b"),
    ("vote-share", r"\bvote share\b|\bshare of (the )?vote\b|\b(percent|percentage|%) of (the )?vote\b"),
    ("leave-office", r"\bresign|\bleaves? office\b|\bleave (his|her|their) (post|office|job)\b|\bout (as|by|before)\b"
                     r"|\bdepart(s|ure)?\b|\bremoved\b|\bimpeach|\bfired\b|\bstep(s)? down\b|\bterm ends?\b"),
    ("approval", r"\bapproval\b|\bfavorability\b|\bapprove\b"),
    ("debate", r"\bdebates?\b"),
    ("cabinet", r"\bconfirm(ed|ation)?\b|\bappoint(ed|ment)?\b|\bnominates\b"),
    ("mvp", r"\bmvp\b|\bmost valuable\b"),
    ("cy-young", r"\bcy young\b"),
    ("roy", r"\brookie of the year\b|\broy\b"),
    ("award", r"\b(award|trophy|heisman|ballon d'?or|golden boot|coach of the year|defensive player)\b"),
    ("stat-leader", r"\bmost\b|\bfewest\b|\b(league |stat |scoring |home run |passing |rushing )?leaders?\b"
                    r"|\bleads? the (league|nfl|nba|mlb|nhl)\b|\btop scorer\b"),
    ("player-prop", r"\b\d+\+|\bpoints?\b|\brebounds?\b|\bassists?\b|\byards?\b|\btouchdowns?\b|\bstrikeouts?\b"
                    r"|\bhome runs?\b|\bsteals?\b|\bblocks?\b|\bthrees\b|\b3-pointers?\b|\bgoals?\b|\bsaves?\b"),
    ("total", r"\btotals?\b|\bover/under\b|\bo/u\b|\bcombined\b"),
    ("exact", r"\bexact\b|\bcorrect score\b|\bscore (be|exactly)\b"),
    ("first-half", r"\b(1st|first|2nd|second) (half|quarter|period|inning|set|map|round)\b|\bhalftime\b"),
    ("draw", r"\bdraw\b|\btie\b|\btied\b"),
]
for _pat, _name in STAGE_PHRASES:                # finalist / conference / playoffs / top-N / matchup …
    _QTYPE_PATTERNS.append(("stage-" + _name, _pat))
_QTYPE_RE = [(n, re.compile(p)) for n, p in _QTYPE_PATTERNS]

_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO",
    "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID",
    "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY", "louisiana": "LA",
    "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY", "north carolina": "NC",
    "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA",
    "rhode island": "RI", "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX",
    "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY", "district of columbia": "DC",
}
_STATE_NAME_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, _STATES), key=len, reverse=True)) + r")\b")
# Two-letter codes only count when written in capitals, and never the ones that are also common words
# or sports abbreviations (AL = American League, LA = Los Angeles, IN / OR / ME / OK / HI …).
_CODE_SKIP = {"AL", "LA", "IN", "OR", "ME", "OK", "HI", "ID", "DE", "MS", "CO", "US", "OH", "MA", "PA", "GA", "MD"}
_CODE_OK = set(_STATES.values()) - _CODE_SKIP | {"PA", "GA", "MA", "OH"}
_STATE_CODE_RE = re.compile(r"(?<![A-Za-z])(" + "|".join(sorted(_CODE_OK)) + r")(?![A-Za-z])")
# Team names that contain a state name but aren't about that state's politics.
_TEAM_STATE = re.compile(r"\b(kansas city|carolina panthers|texas rangers|minnesota (vikings|twins|timberwolves|wild)"
                         r"|arizona (cardinals|diamondbacks|coyotes)|colorado (rockies|avalanche)|utah (jazz|hockey)"
                         r"|indiana pacers|florida panthers|tennessee titans|washington (commanders|nationals|capitals|wizards|mystics)"
                         r"|new york (yankees|mets|giants|jets|knicks|rangers|islanders|liberty)|vegas golden knights"
                         r"|oklahoma city|golden state|new jersey devils|new england)\b")
_DISTRICT_RE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\s+(?:congressional\s+)?district\b|\bdistrict\s+(\d{1,2})\b"
                          r"|\b(?:[A-Z]{2})-(\d{1,2})\b|\bat-large\b", re.I)

_PARTY = {"democratic": "democratic", "democrat": "democratic", "democrats": "democratic", "democratics": "democratic",
          "dem": "democratic", "dems": "democratic", "d": "democratic", "republican": "republican",
          "republicans": "republican", "gop": "republican", "rep": "republican", "r": "republican",
          "independent": "independent", "libertarian": "libertarian", "green": "green"}
_LABEL_DROP = {"the", "party", "yes", "wins", "win", "to", "will", "fc", "cf", "sc", "club", "de", "of", "and"}


def _clean(text):
    t = (text or "").lower().replace("’", "'")
    for a, b in (("year-over-year", "yoy"), ("year over year", "yoy"), ("month-over-month", "mom"),
                 ("month over month", "mom")):
        t = t.replace(a, b)
    return t


def qtype(text):
    """The kind of bet a question is (empty set = plain 'who/what wins')."""
    t = _clean(text)
    tags = {n for n, rx in _QTYPE_RE if rx.search(t)}
    if "nomination" in tags or "primary" in tags:
        tags.discard("cabinet")
    if "closest" in tags:
        tags.discard("stat-leader")               # "most competitive" is a closeness question
    if tags & {"mvp", "cy-young", "roy"}:
        tags.discard("award")
        tags.discard("stat-leader")               # "most valuable player"
    if "count" in tags:
        tags.discard("player-prop")
    if "margin" in tags:
        tags.discard("player-prop")
    return frozenset(tags)


def states(text):
    """US states named in a question (full names; capitalized two-letter codes)."""
    raw = text or ""
    low = _TEAM_STATE.sub(" ", raw.lower())
    found = {_STATES[m] for m in _STATE_NAME_RE.findall(low)}
    raw_no_team = _TEAM_STATE.sub(" ", raw) if raw.islower() else raw
    found |= set(_STATE_CODE_RE.findall(raw_no_team))
    if "west virginia" in low and not re.search(r"(?<!west )\bvirginia\b", low):
        found.discard("VA")
    return frozenset(found)


def districts(text):
    out = set()
    for m in _DISTRICT_RE.finditer(text or ""):
        out.add(next((g for g in m.groups() if g), "at-large").lstrip("0") or "0")
    return frozenset(out)


def _label_of(text, label=None):
    if label and label.strip().lower() not in ("yes", ""):
        return label
    if " — " in (text or ""):
        return text.rsplit(" — ", 1)[1]
    return None


def _label_tokens(label):
    t = re.sub(r"\(.*?\)", " ", (label or "").lower())
    t = t.replace(".", "").replace("'", "")
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    out = set()
    for w in t.split():
        if w in _LABEL_DROP:
            continue
        out.add(_PARTY.get(w, w))
    return out


def _party_in(text):
    return {_PARTY[w] for w in re.findall(r"[a-z]+", (text or "").lower()) if w in _PARTY and len(w) > 1}


class BetSig:
    __slots__ = ("qtype", "states", "districts", "years", "label", "ltoks", "parties", "body")

    def __init__(self, text, label=None):
        self.qtype = qtype(text)
        self.states = states(text)
        self.districts = districts(text)
        self.years = _years(text)
        self.label = _label_of(text, label)
        self.ltoks = _label_tokens(self.label) if self.label else set()
        body = text.rsplit(" — ", 1)[0] if " — " in (text or "") else (text or "")
        self.parties = _party_in(body)
        self.body = body


def compatible(a: "BetSig", b: "BetSig"):
    """(ok, reason). Hard rules that two markets must pass to be the same bet."""
    if a.qtype != b.qtype:
        only_a, only_b = sorted(a.qtype - b.qtype), sorted(b.qtype - a.qtype)
        return False, ("different kind of bet: " + ", ".join(only_a or ["plain winner"]) + " vs "
                       + ", ".join(only_b or ["plain winner"]))
    if a.states and b.states and a.states != b.states:
        return False, f"different states: {', '.join(sorted(a.states))} vs {', '.join(sorted(b.states))}"
    if bool(a.states) != bool(b.states) and (a.qtype or a.parties or b.parties) and \
            not (a.ltoks & b.ltoks and not (a.parties or b.parties)):
        # one side is about a specific state's race, the other isn't (e.g. a seat vs control of the chamber)
        return False, "one is about a specific state, the other isn't"
    if a.districts and b.districts and a.districts != b.districts:
        return False, "different districts"
    if bool(a.districts) != bool(b.districts):
        return False, "one is about a district, the other isn't"
    if a.years and b.years and not (a.years & b.years):
        return False, f"different years: {', '.join(sorted(a.years))} vs {', '.join(sorted(b.years))}"
    if a.ltoks and b.ltoks and not (a.ltoks & b.ltoks):
        # Allowed only when one label is a party and the other side's question names that party
        # (Kalshi: "Will Democrats win … — Jon Ossoff" vs PredictIt "… — Democratic").
        pa, pb = a.ltoks & set(_PARTY.values()), b.ltoks & set(_PARTY.values())
        if not ((pa and pa <= b.parties) or (pb and pb <= a.parties)):
            return False, f"different outcome: “{a.label}” vs “{b.label}”"
    if a.parties and b.parties and a.parties != b.parties and not (a.ltoks & b.ltoks):
        return False, "different party"
    return True, "ok"


_PERIOD_RE = [
    ("1st half", r"\b(1st|first)[ -]half\b|\b1h\b"), ("2nd half", r"\b(2nd|second)[ -]half\b|\b2h\b"),
    ("quarter", r"\b(1st|2nd|3rd|4th|first|second|third|fourth)[ -]quarter\b|\bq[1-4]\b"),
    ("period", r"\b(1st|2nd|3rd|first|second|third)[ -]period\b"),
    ("innings", r"\b(first|1st)[ -](5|five)[ -]innings?\b|\bf5\b|\b1st inning\b|\bfirst inning\b"),
    ("set", r"\b(1st|2nd|3rd|first|second|third)[ -]set\b"), ("map", r"\bmap [1-5]\b"),
]


def _periods(text):
    t = (text or "").lower()
    return frozenset(name for name, rx in _PERIOD_RE if re.search(rx, t))


def _legs(m):
    """How many separate conditions a market bundles. Kalshi combo markets read
    "Carolina wins 1st Half / Carolina wins game" — two conditions, both must happen."""
    text = m.text if hasattr(m, "text") else str(m)
    label = getattr(m, "yes_label", "") or ""
    head = text.split(" — ")[0]
    return max(len([p for p in re.split(r"\s/\s|\s&\s|\sAND\s", x) if p.strip()]) for x in (head, label or head))


_OFFICES = [
    ("lt-governor", r"\b(lt\.?|lieutenant) governor\b"),
    ("state-leg", r"\bstate (senate|house|assembly|legislature)\b|\b(general )?assembly\b|\bhouse of delegates\b|"
                  r"\blegislature\b|\bstate leg"),
    ("governor", r"\bgovernor\b|\bgubernatorial\b"),
    ("us-senate", r"\bsenate\b|\bsenator\b"),
    ("us-house", r"\bhouse\b|\bcongressional district\b|\b[a-z]{2}-\d{1,2}\b"),
    ("mayor", r"\bmayor"), ("attorney-general", r"\battorney general\b"),
    ("sec-state", r"\bsecretary of state\b"), ("president", r"\bpresiden"),
]


def _office(text):
    """Which elected office an election question is about (first match wins, most specific first)."""
    t = (text or "").lower()
    if not re.search(r"\b(win|winner|control|elect|race|seat|party|nominee|majority)", t):
        return None
    for name, rx in _OFFICES:
        if re.search(rx, t):
            return name
    return None


def same_bet(a, b):
    """Final gate before two markets are treated as the same bet. Accepts Mkt objects or plain question
    strings. Returns (True, "ok") or (False, reason)."""
    sa = BetSig(a.text, getattr(a, "yes_label", None)) if hasattr(a, "text") else BetSig(a)
    sb = BetSig(b.text, getattr(b, "yes_label", None)) if hasattr(b, "text") else BetSig(b)
    ok, why = compatible(sa, sb)
    if ok and _legs(a) != _legs(b):
        return False, "one is a combo of several conditions, the other a single bet"
    ta = (a.text + " " + (getattr(a, "yes_label", "") or "")) if hasattr(a, "text") else str(a)
    tb = (b.text + " " + (getattr(b, "yes_label", "") or "")) if hasattr(b, "text") else str(b)
    oa, ob = _office(ta), _office(tb)
    if ok and oa and ob and oa != ob:
        return False, f"different office ({oa} vs {ob})"
    if ok and _periods(ta) != _periods(tb):
        return False, "different part of the game (e.g. 1st half vs full game)"
    if ok and stage(sa.body + " " + (sa.label or "")) != stage(sb.body + " " + (sb.label or "")):
        return False, "different stage (e.g. finalist vs winner)"
    return ok, why


def numbers(s):
    # standalone numbers only: "49ers" or "3pt" aren't thresholds
    return set(re.findall(r"(?<![a-z\d])\d+(?:\.\d+)?(?![a-z\d])", s.lower().replace(",", "")))


class _Prep:
    __slots__ = ("m", "toks", "joined", "nums", "quals", "_sig", "_stg")

    def __init__(self, m):
        self.m = m
        self.toks = frozenset(tokens(m.text))
        self.joined = " ".join(sorted(self.toks))
        self.nums = numbers(m.text)
        self.quals = frozenset(_qual(t) for t in self.toks if _qual(t))
        self._sig = None
        self._stg = None

    @property
    def stg(self):
        if self._stg is None:
            self._stg = stage(self.m.text)
        return self._stg

    @property
    def sig(self):
        if self._sig is None:                     # computed only for markets that reach the shortlist
            self._sig = BetSig(self.m.text, getattr(self.m, "yes_label", None))
        return self._sig


def _qual(t):
    if t in QUALIFIERS:
        return t
    if t.endswith("s") and t[:-1] in QUALIFIERS:
        return t[:-1]
    return None


def _sim(a: _Prep, b: _Prep, floor=0.0):
    """Similarity 0..1. With floor > 0, returns early (a value below floor) as soon as the score
    provably can't reach it, skipping the slow string compare."""
    if not a.toks or not b.toks:
        return 0.0
    jac = len(a.toks & b.toks) / len(a.toks | b.toks)
    if jac < 0.2:                               # cheap reject before the slow string compare
        return jac
    factor = 1.0
    if a.nums and b.nums and a.nums != b.nums:  # different strikes / years / lines
        factor *= 0.4
    elif bool(a.nums) != bool(b.nums) and (a.nums - {"2026", "2027", "2028"} or b.nums - {"2026", "2027", "2028"}):
        factor *= 0.5                            # a threshold/line on one side only (e.g. "at least 254 seats")
    if a.quals != b.quals:                      # different kind of bet
        factor *= 0.3
    if (0.6 * jac + 0.4) * factor < floor:
        return (0.6 * jac + 0.4) * factor       # can't reach the floor even with a perfect string match
    seq = SequenceMatcher(None, a.joined, b.joined).ratio()
    return (0.6 * jac + 0.4 * seq) * factor


def similarity(a: Mkt, b: Mkt):
    return _sim(_Prep(a), _Prep(b))


def pair_id(k, p):
    return f"{k.id}|{p.id}"


def _loose_ok(a, b, max_days):
    """Robinhood gives long-dated contracts a far-off "latest possible" expiry (e.g. elections: a year
    out). Allow that side to be later than the other by up to ~13 months; years are still checked."""
    for x, y in ((a, b), (b, a)):
        if getattr(x, "close_loose", False) and x.close >= y.close - timedelta(days=max_days) \
                and (x.close - y.close).days <= 400:
            return True
    return False


def _prep(m):
    """_Prep cached on the market, so a market matched against several sites is tokenized once."""
    p = m.__dict__.get("_prep_cache")
    if p is None or p.m is not m:
        p = _Prep(m)
        m.__dict__["_prep_cache"] = p
    return p


def match(kalshi, poly, min_sim=0.55, max_days=14, top_k=12):
    """For each market in the first list, the most similar market in the second (if similar enough).
    Candidates come from shared words, weighted so rare words (names, places) count more than common ones."""
    P = [_prep(p) for p in poly]
    idx = {}
    for j, pp in enumerate(P):
        for t in pp.toks:
            idx.setdefault(t, []).append(j)
    n = max(1, len(P))
    cap = max(1500, n // 10)                      # words in a huge share of markets don't count as evidence
    weight = {t: math.log(1 + n / len(js)) for t, js in idx.items()}
    idx = {t: js for t, js in idx.items() if len(js) <= cap}
    tw = [math.sqrt(sum(weight[t] for t in pp.toks) or 1.0) for pp in P]   # favour compact, close wordings
    pairs = []
    for k in kalshi:
        kp = _prep(k)
        usable = sorted((t for t in kp.toks if t in idx), key=lambda t: len(idx[t]))
        if len(usable) < 2:
            continue                              # needs two shared, not-too-common words
        # Find candidates through this market's rarest words only (names, places, tickers), so cost stays
        # small even when the other site has thousands of look-alike player props.
        seeds = [t for t in usable[:3] if len(idx[t]) <= 600] or usable[:2]
        cand = {}
        for t in seeds:
            w = weight[t]
            for j in idx[t]:
                cand[j] = cand.get(j, 0) + w
        top = heapq.nlargest(150, cand, key=lambda j: cand[j] / tw[j]) if len(cand) > 150 else list(cand)
        useset = set(usable)
        scored = []
        for j in top:
            common = useset & P[j].toks
            if len(common) >= 2:
                scored.append((sum(weight[t] for t in common) / tw[j], j))
        scored.sort(reverse=True)
        shortlist = [j for _, j in scored[:top_k]]
        best, best_s = None, 0.0
        for j in shortlist:
            p = P[j].m
            if k.close and p.close and abs((k.close - p.close).days) > max_days \
                    and not _loose_ok(k, p, max_days):
                continue
            if kp.stg != P[j].stg:
                continue                          # "reaches the final" vs "wins it all": never the same bet
            s = _sim(kp, P[j], max(min_sim, best_s + 1e-9))
            if s <= best_s or s < min_sim:
                continue
            if not compatible(kp.sig, P[j].sig)[0]:
                continue                          # different kind of bet / state / year / outcome
            if s > best_s:
                best, best_s = p, s
        if best and best_s >= min_sim:
            pairs.append((k, best, best_s))
    best_for_p = {}
    for k, p, sc in pairs:
        if p.id not in best_for_p or sc > best_for_p[p.id][2]:
            best_for_p[p.id] = (k, p, sc)
    return list(best_for_p.values())


# ---------------------------------------------------------------- arb math
def taker_fee(rate, price, n):
    return ceil_cent(rate * n * price * (1 - price))


def evaluate(k: Mkt, p: Mkt, max_dollars=50.0, contracts=None):
    """Best of the two hedges. Each pair of contracts pays exactly $1 at settlement."""
    best = None
    legs = [
        ("yes", k.yes_ask, k.yes_size, "no", p.no_ask, p.no_size),
        ("no", k.no_ask, k.no_size, "yes", p.yes_ask, p.yes_size),
    ]
    for k_side, k_px, k_sz, p_side, p_px, p_sz in legs:
        if k_px is None or p_px is None or not (0 < k_px < 1 and 0 < p_px < 1):
            continue
        depths = [s for s in (k_sz, p_sz) if s and s > 0]
        cap = max_dollars / (k_px + p_px)
        n = contracts if contracts else min(depths + [cap])
        n = max(1, math.floor(n))
        k_fee, p_fee = taker_fee(k.fee_rate, k_px, n), taker_fee(p.fee_rate, p_px, n)
        cost = n * (k_px + p_px)
        profit = n - cost - k_fee - p_fee
        r = dict(
            kalshi_side=k_side, kalshi_px=k_px, poly_side=p_side, poly_px=p_px,
            contracts=n, max_contracts=math.floor(min(depths)) if depths else None,
            cost=round(cost, 2), kalshi_fee=k_fee, poly_fee=p_fee,
            fees=round(k_fee + p_fee, 2), profit=round(profit, 2),
            edge=round(profit / n, 4),
            roi=round(profit / (cost + k_fee + p_fee), 4) if cost else 0.0,
            depth_known=len(depths) == 2,
        )
        if best is None or r["edge"] > best["edge"]:
            best = r
    return best


# ---------------------------------------------------------------- order books & depth
# A "ladder" is a list of (price, contracts) you could buy, cheapest first.

def kalshi_book(ticker, depth=30):
    """Kalshi lists bids only. Someone bidding p for YES is effectively selling NO at 1-p."""
    d = http_json(f"{KALSHI_API}/markets/{ticker}/orderbook", {"depth": depth})
    ob = d.get("orderbook_fp") or {}
    yes_bids = [(fnum(p), fnum(q)) for p, q in (ob.get("yes_dollars") or [])]
    no_bids = [(fnum(p), fnum(q)) for p, q in (ob.get("no_dollars") or [])]
    return {
        "yes": sorted((round(1 - p, 4), q) for p, q in no_bids if p and q),
        "no": sorted((round(1 - p, 4), q) for p, q in yes_bids if p and q),
    }


def poly_book(slug):
    """Polymarket US quotes on the YES side: offers are YES asks, a YES bid at p is a NO ask at 1-p."""
    d = http_json(f"{POLY_GATEWAY}/v1/markets/{slug}/book")
    md = d.get("marketData", d)
    offers = [(fnum(o.get("px")), fnum(o.get("qty"))) for o in md.get("offers") or []]
    bids = [(fnum(o.get("px")), fnum(o.get("qty"))) for o in md.get("bids") or []]
    stats = md.get("stats") or {}
    return {
        "yes": sorted((p, q) for p, q in offers if p and q),
        "no": sorted((round(1 - p, 4), q) for p, q in bids if p and q),
        "traded": fnum(stats.get("sharesTraded")), "open_interest": fnum(stats.get("openInterest")),
    }


def book_from_top(m: Mkt):
    """Fallback ladder when only the top quote is known (size unknown → treated as 1 contract)."""
    return {"yes": [(m.yes_ask, m.yes_size or 1)] if m.yes_ask else [],
            "no": [(m.no_ask, m.no_size or 1)] if m.no_ask else []}


def walk(k_ladder, p_ladder, k_rate, p_rate, max_dollars, min_edge=0.0, cap=None, whole=True):
    """Buy matched pairs level by level while each extra pair still clears min_edge after fees.
    Returns the fills on each side. Stops at max_dollars, at `cap` contracts, or when the books run out."""
    i = j = 0
    k_left = k_ladder[0][1] if k_ladder else 0
    p_left = p_ladder[0][1] if p_ladder else 0
    n = spent = 0.0
    k_fills, p_fills = [], []
    stop = "books ran out"
    while i < len(k_ladder) and j < len(p_ladder):
        kp, pp = k_ladder[i][0], p_ladder[j][0]
        unit = kp + pp + k_rate * kp * (1 - kp) + p_rate * pp * (1 - pp)
        if 1 - unit < min_edge:
            stop = "next price level isn't profitable"
            break
        q = min(k_left, p_left)
        if cap is not None:
            q = min(q, cap - n)
        q = min(q, (max_dollars - spent) / (kp + pp))
        if q <= 1e-9:
            stop = "hit your max-per-trade limit" if cap is None or n < cap else "hit the size you chose"
            break
        k_fills.append((kp, q)); p_fills.append((pp, q))
        n += q; spent += q * (kp + pp)
        k_left -= q; p_left -= q
        if k_left <= 1e-9:
            i += 1; k_left = k_ladder[i][1] if i < len(k_ladder) else 0
        if p_left <= 1e-9:
            j += 1; p_left = p_ladder[j][1] if j < len(p_ladder) else 0
    if whole and n % 1 > 1e-9:                 # Polymarket US needs whole contracts: redo for floor(n)
        if math.floor(n) == 0:
            return {"n": 0, "k_fills": [], "p_fills": [], "stop": stop, "fractional": round(n, 2)}
        return {**walk(k_ladder, p_ladder, k_rate, p_rate, max_dollars, min_edge, math.floor(n), False),
                "stop": stop}
    return {"n": n, "k_fills": k_fills, "p_fills": p_fills, "stop": stop}


def _summ(fills, rate):
    n = sum(q for _, q in fills)
    cost = sum(p * q for p, q in fills)
    fee = ceil_cent(sum(rate * q * p * (1 - p) for p, q in fills)) if n else 0.0
    return n, cost, fee, (cost / n if n else None), (max(p for p, _ in fills) if fills else None)


def evaluate_depth(k: Mkt, p: Mkt, kb, pb, max_dollars=50.0, min_edge=0.0, contracts=None):
    """Like evaluate(), but using every price level on both books: only what you could really fill."""
    best = None
    for k_side, p_side in (("yes", "no"), ("no", "yes")):
        kl, pl = kb.get(k_side) or [], pb.get(p_side) or []
        top = None
        if kl and pl:
            kp, pp = kl[0][0], pl[0][0]
            top = 1 - kp - pp - k.fee_rate * kp * (1 - kp) - p.fee_rate * pp * (1 - pp)
        w = walk(kl, pl, k.fee_rate, p.fee_rate, max_dollars, min_edge, contracts)
        n, k_cost, k_fee, k_avg, k_worst = _summ(w["k_fills"], k.fee_rate)
        _, p_cost, p_fee, p_avg, p_worst = _summ(w["p_fills"], p.fee_rate)
        profit = n - k_cost - p_cost - k_fee - p_fee
        r = dict(
            kalshi_side=k_side, poly_side=p_side,
            kalshi_px=round(k_avg, 4) if k_avg else (kl[0][0] if kl else None),
            poly_px=round(p_avg, 4) if p_avg else (pl[0][0] if pl else None),
            kalshi_limit=k_worst, poly_limit=p_worst,
            contracts=int(round(n)), max_contracts=int(round(n)),
            cost=round(k_cost + p_cost, 2), kalshi_fee=k_fee, poly_fee=p_fee, fees=round(k_fee + p_fee, 2),
            profit=round(profit, 2), edge=round(profit / n, 4) if n else round(top or -1, 4),
            roi=round(profit / (k_cost + p_cost + k_fee + p_fee), 4) if n else 0.0,
            top_edge=round(top, 4) if top is not None else None,
            top_kalshi=kl[0] if kl else None, top_poly=pl[0] if pl else None,
            levels_used=(len(w["k_fills"]), len(w["p_fills"])), stop=w["stop"],
            fractional=w.get("fractional"), depth_known=True, depth_checked=True,
        )
        key = (r["profit"] if n else -1, r["top_edge"] or -1)
        if best is None or key > best[0]:
            best = (key, r)
    return best[1] if best else None


def size_curve(k: Mkt, p: Mkt, kb, pb, side, max_dollars):
    """Profit at different trade sizes, to show where the gap runs out."""
    kl, pl = kb.get(side[0]) or [], pb.get(side[1]) or []
    full = walk(kl, pl, k.fee_rate, p.fee_rate, 1e9, -1.0)      # everything, even unprofitable
    total = int(full["n"])
    out, seen = [], set()
    for n in [1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 2500]:
        if n > max(total, 1) or n in seen:
            continue
        seen.add(n)
        w = walk(kl, pl, k.fee_rate, p.fee_rate, 1e9, -1.0, n)
        if not w["n"]:
            continue
        m, kc, kf, *_ = _summ(w["k_fills"], k.fee_rate)
        _, pc, pf, *_ = _summ(w["p_fills"], p.fee_rate)
        out.append({"contracts": int(m), "cost": round(kc + pc + kf + pf, 2),
                    "profit": round(m - kc - pc - kf - pf, 2), "within_limit": kc + pc <= max_dollars})
    return out


# ---------------------------------------------------------------- full analysis of one pair
def kalshi_details(ticker):
    m = http_json(f"{KALSHI_API}/markets/{ticker}").get("market", {})
    return {"rules": " ".join(x for x in (m.get("rules_primary"), m.get("rules_secondary")) if x),
            "volume": fnum(m.get("volume_fp")), "open_interest": fnum(m.get("open_interest_fp")),
            "settles": m.get("expected_expiration_time") or m.get("close_time"),
            "yes_means": m.get("yes_sub_title") or m.get("title")}


def poly_details(slug):
    rows = http_json(f"{POLY_GATEWAY}/v1/markets", {"slug": [slug], "limit": 1}).get("markets") or [{}]
    m = rows[0]
    return {"rules": m.get("description") or "", "volume": fnum(m.get("volume")),
            "settles": m.get("endDate"), "yes_means": m.get("title") or m.get("question")}


def _years(s):
    s = s or ""
    out = set(re.findall(r"\b(20\d\d)\b", s))
    for a, b in re.findall(r"\b(20\d\d)\s*[-–/]\s*(\d\d(?:\d\d)?)\b", s):   # "2026-27", "2026-2027"
        out |= {a, a[:2] + b[-2:]}
    return out


def analyze(k: Mkt, p: Mkt, kb, pb, kd, pd, max_dollars, min_edge, suspicious_edge=0.08):
    r = evaluate_depth(k, p, kb, pb, max_dollars, min_edge)
    checks = []

    def add(level, title, detail):
        checks.append({"level": level, "title": title, "detail": detail})

    if not r:
        add("bad", "No prices", "One side has no sellers at all right now.")
        return {"result": None, "checks": checks, "verdict": "skip", "curve": []}

    # 1. Is it the same bet?
    ky, py = _years(kd["rules"] + " " + k.text), _years(pd["rules"] + " " + p.text)
    if ky and py and not (ky & py):
        add("bad", "Different season or year", f"Kalshi mentions {', '.join(sorted(ky))}; Polymarket mentions {', '.join(sorted(py))}.")
    kn, pn = numbers(k.text) - _years(k.text), numbers(p.text) - _years(p.text)
    if kn != pn and (kn or pn):
        add("warn", "Different numbers in the questions",
            f"Kalshi: {', '.join(sorted(kn)) or 'none'} · Polymarket: {', '.join(sorted(pn)) or 'none'}. Make sure the thresholds or lines match.")
    add("info", "What YES means on each site",
        f"Kalshi YES = “{kd['yes_means']}”. Polymarket YES = “{pd['yes_means']}”. "
        "These must be the same outcome. If they name different teams or people, it's not a hedge.")

    # 2. Settlement timing
    ks, ps = fdate(kd["settles"]), fdate(pd["settles"])
    if ks and ps:
        gap = abs((ks - ps).days)
        if gap <= 3:
            add("ok", "Settle at the same time", f"Both expected around {ks:%b %d, %Y}.")
        elif gap <= 14:
            add("warn", f"Settlement dates {gap} days apart", f"Kalshi {ks:%b %d, %Y} vs Polymarket {ps:%b %d, %Y}. Check that the deadlines in the rules match.")
        else:
            add("bad", f"Settlement dates {gap} days apart", f"Kalshi {ks:%b %d, %Y} vs Polymarket {ps:%b %d, %Y}. Probably different events.")

    # 3. Is the gap real at size?
    if r["contracts"] and r["edge"] > suspicious_edge:
        add("bad", f"Gap too big to be real ({r['edge']*100:.0f}¢)", "Real gaps between these sites are a few cents. This almost always means the two markets aren't the same bet.")
    top_k, top_p = r["top_kalshi"], r["top_poly"]
    tiny = [f"{v} has only {q:g} contract{'s' if q != 1 else ''} at ${px:.2f}"
            for v, (px, q) in (("Kalshi", top_k or (0, 99)), ("Polymarket", top_p or (0, 99))) if q < 5]
    if r["contracts"] == 0:
        detail = "At current prices no whole contract can be bought on both sides for a profit after fees."
        if r.get("fractional"):
            detail += f" (Only {r['fractional']} of a contract would qualify.)"
        add("bad", "Nothing you can actually fill", detail + (" " + "; ".join(tiny) + "." if tiny else ""))
    else:
        add("ok" if r["profit"] >= 1 else "warn",
            f"Fillable: {r['contracts']} contracts for {'$' if r['profit'] >= 0 else '-$'}{abs(r['profit']):.2f} profit",
            f"Average prices: Kalshi {r['kalshi_side'].upper()} ${r['kalshi_px']:.3f}, Polymarket {r['poly_side'].upper()} ${r['poly_px']:.3f} "
            f"(uses {r['levels_used'][0]} and {r['levels_used'][1]} price levels). Stopped because: {r['stop']}.")
    if r["top_edge"] is not None and r["contracts"] and r["top_edge"] - r["edge"] > 0.03:
        add("warn", "Top price is misleading",
            f"The best quotes suggest {r['top_edge']*100:.1f}¢ per contract, but at a fillable size it's {r['edge']*100:.1f}¢. "
            + ("; ".join(tiny) + "." if tiny else ""))

    # 4. Liquidity
    kv, pv = kd.get("volume") or 0, pb.get("traded") or pd.get("volume") or 0
    if kv < 500 or pv < 500:
        add("warn", "Thin market", f"Traded so far: Kalshi {kv:,.0f} contracts, Polymarket {pv:,.0f}. Quotes may be stale, and exiting early could be hard.")
    else:
        add("ok", "Actively traded", f"Traded so far: Kalshi {kv:,.0f} contracts, Polymarket {pv:,.0f}.")

    # 5. Money tied up
    if ks and r["contracts"]:
        days = max(1, (ks - datetime.now(ks.tzinfo)).days)
        yearly = r["roi"] * 365 / days
        add("ok" if yearly >= 0.05 else "warn", f"Money tied up for ~{days} days",
            f"{r['roi']*100:.1f}% total return ≈ {yearly*100:.1f}% per year. Both legs pay out only when the event settles.")

    bad = sum(c["level"] == "bad" for c in checks)
    warn = sum(c["level"] == "warn" for c in checks)
    verdict = "skip" if bad or r["contracts"] == 0 or r["profit"] <= 0 else ("marginal" if warn or r["profit"] < 1 else "good")
    side = (r["kalshi_side"], r["poly_side"])
    return {"result": r, "checks": checks, "verdict": verdict, "curve": size_curve(k, p, kb, pb, side, max_dollars),
            "books": {"kalshi": (kb.get(side[0]) or [])[:8], "poly": (pb.get(side[1]) or [])[:8]},
            "rules": {"kalshi": kd["rules"], "poly": pd["rules"]}}


# ---------------------------------------------------------------- Kalshi event info
_KX_EXCL = {}


def kalshi_exclusive(event_tickers, limit=400):
    """Which Kalshi events are 'exactly one outcome wins' (cached; events don't change)."""
    out = set()
    for t in list(event_tickers)[:limit]:
        if t not in _KX_EXCL:
            try:
                ev = http_json(f"{KALSHI_API}/events/{t}").get("event", {})
                _KX_EXCL[t] = bool(ev.get("mutually_exclusive"))
            except Exception:
                continue
        if _KX_EXCL[t]:
            out.add(t)
    return out


# ---------------------------------------------------------------- demo data
def demo_markets_all():
    """Fake data covering every kind of opportunity, for --demo."""
    kalshi, poly = demo_markets()
    t = datetime.fromisoformat("2026-11-04T05:00:00+00:00")
    g = datetime.fromisoformat("2026-10-26T17:00:00+00:00")
    kalshi.append(Mkt("kalshi", "KXCONTROLH-26-D", "Which party will win the U.S. House in 2026? — Democratic Party",
                      0.86, 0.17, 300, 300, t, "https://kalshi.com/markets/kxcontrolh-26", 0.07, yes_label="Democratic Party"))
    pi = [Mkt("predictit", "31951", "Which party will win the House in the 2026 election? — Democratic", 0.79, 0.23,
              close=None, url="https://www.predictit.org/markets/detail/demo", fee_model="profit10", kind="predictit",
              yes_label="Democratic", venue_name="PredictIt")]
    poly.append(Mkt("poly", "nfl-buf-kc-2026-10-26-buf", "Kansas City Chiefs at Buffalo Bills — Buffalo Bills",
                    0.47, 0.56, 200, 200, g, "https://polymarket.us/market/demo", 0.05, yes_label="Buffalo Bills", sport=True))
    odds = []
    for book, name, yes, no, kind in (("draftkings", "DraftKings", 0.62, 0.42, "sportsbook"),
                                      ("fanduel", "FanDuel", 0.61, 0.43, "sportsbook"),
                                      ("novig", "Novig", 0.595, 0.415, "exchange")):
        fair = round(yes / (yes + no), 4)
        odds.append(Mkt(f"odds:{book}", "e1:h2h:Buffalo Bills", "NFL: Buffalo Bills to win — Kansas City Chiefs at Buffalo Bills",
                        yes, no, 0, 0, g, "", 0.0, fee_model="none", kind=kind, sport=True, fair=fair,
                        group="e1:h2h:Buffalo Bills", yes_label="Buffalo Bills", venue_name=name))
    # A 3-way event listed on Kalshi and PredictIt, with an "Other" outcome, priced so that buying the
    # cheapest YES on every outcome costs less than $1 (a multi-bet arbitrage).
    n = datetime.fromisoformat("2026-11-20T05:00:00+00:00")
    for tk, lab, y, nn in (("KXDEMOMAYOR-26-ALV", "Alvarez", 0.47, 0.55), ("KXDEMOMAYOR-26-BRK", "Brooks", 0.36, 0.66),
                           ("KXDEMOMAYOR-26-OTH", "Other", 0.15, 0.87)):
        m = Mkt("kalshi", tk, f"Who will win the 2026 Springfield mayoral election? — {lab}", y, nn, 300, 300, n,
                "https://kalshi.com/markets/kxdemomayor-26", 0.07, yes_label=lab)
        m.event = "KXDEMOMAYOR-26"
        kalshi.append(m)
    for cid, lab, y, nn in (("9001", "Alvarez", 0.41, 0.61), ("9002", "Brooks", 0.40, 0.62), ("9003", "Other", 0.12, 0.90)):
        m = Mkt("predictit", cid, f"Who will win the 2026 Springfield mayoral election? — {lab}", y, nn, close=n,
                url="https://www.predictit.org/markets/detail/demo", fee_model="profit10", kind="predictit",
                yes_label=lab, venue_name="PredictIt")
        m.event, m.exclusive = "9000", True
        pi.append(m)
    return kalshi, poly, pi, odds


def demo_robinhood():
    """Fake Robinhood (Rothera) contracts for --demo: one Fed bet and one long-dated election bet."""
    dec = datetime.fromisoformat("2026-12-10T19:00:00+00:00")
    late = datetime.fromisoformat("2027-11-03T15:00:00+00:00")
    out = []
    for iid, text, lab, y, n, ys, ns, close in (
            ("rh-demo-fed", "Will the Federal Reserve Cut rates by 25bps at their December 2026 meeting?", "Cut 25bps",
             0.47, 0.52, 600, 600, dec),
            ("rh-demo-house", "Will the Democratic Party win the U.S. House?", "Democratic Party",
             0.78, 0.24, 1000, 1000, late)):
        m = Mkt("robinhood", iid, text, y, n, ys, ns, close,
                "https://robinhood.com/us/en/prediction-markets/", 0.10, fee_model="rh",
                yes_label=lab, venue_name="Robinhood")
        m.event, m.exclusive, m.exchange = iid, False, "Rothera"
        m.close_loose = close == late
        out.append(m)
    return out


def demo_markets():
    now = datetime.fromisoformat("2026-12-10T19:00:00+00:00")
    K = lambda i, t, y, n, ys=400, ns=400: Mkt("kalshi", i, t, y, n, ys, ns, now,
                                               f"https://kalshi.com/markets/{i.lower()}", 0.07)
    P = lambda i, t, y, n, ys=250, ns=250, fr=0.04: Mkt("poly", i, t, y, n, ys, ns, now,
                                                        f"https://polymarket.us/market/{i}", fr)
    kalshi = [
        K("KXFEDDECISION-26DEC-C25", "Will the Fed cut rates by 25bps at the December 2026 meeting?", 0.41, 0.61),
        K("KXBTCD-26DEC31-T100000", "Bitcoin above $100,000 on Dec 31, 2026?", 0.55, 0.47),
        K("KXCPI-26NOV-T3.0", "CPI year-over-year above 3.0% in November 2026?", 0.33, 0.69),
        K("KXGOVSHUT-26DEC", "Government shutdown before December 31, 2026?", 0.18, 0.84),
        K("KXBUNDESLIGATOP-27TOP4-RBL", "Will Leipzig finish in the top 4 in the Bundesliga season?", 0.64, 0.44, 1, 100),
    ]
    poly = [
        P("fed-cuts-25bps-december-2026", "Fed cuts 25bps at December 2026 meeting?", 0.44, 0.55),
        P("bitcoin-above-120k-dec-31-2026", "Bitcoin above $120,000 on Dec 31, 2026?", 0.30, 0.71),
        P("cpi-above-3-0-november-2026", "November 2026 CPI YoY above 3.0%?", 0.36, 0.635),
        P("us-government-shutdown-by-dec-31-2026", "US government shutdown by December 31, 2026?", 0.19, 0.82),
        P("arankc-bun-2027-05-22-top4-rbl", "Bundesliga Top 4 Finishers — RB Leipzig", 0.38, 0.63, 0.11, 760),
    ]
    return kalshi, poly
