"""
Gemini Predictions (Gemini Titan, its own CFTC exchange — a separate order book from Kalshi).

Public market data needs no key. Trading uses a Gemini API key + secret with the
"NewOrder" permission (create it at gemini.com → Settings → API).

Fees (contracts listed on/after 2026-03-18, https://www.gemini.com/fees/predictions):
taker = 0.07 × C × P × (1 − P), rounded up to the next cent; maker 0.0175×…; no settlement fee.
That is the same shape as Kalshi's, so these markets use fee_model="pq", fee_rate=0.07.
"""
import base64, hashlib, hmac, json, math, threading, time, urllib.error, urllib.request

from brokers import BrokerError
from engine import UA, Mkt, fdate, fnum, http_json

API = "https://api.gemini.com"
EVENTS = "/v1/prediction-markets/events"
WEB = "https://www.gemini.com/predictions"
TAKER_RATE = 0.07


# ================================================================== public market data
def _price(x):
    v = fnum(x)
    return v if v is not None and 0 < v < 1 else None


def _contract_text(ev, c):
    title = (ev.get("title") or "").strip()
    label = (c.get("label") or c.get("abbreviatedName") or "").strip()
    if ev.get("type") == "categorical" or (label and label.lower() not in ("yes", title.lower())):
        return f"{title} — {label}" if label else title
    return title


def _to_mkt(ev, c):
    sym = c.get("instrumentSymbol")
    if not sym:
        return None
    if (c.get("status") or "active").lower() not in ("active", "open"):
        return None
    prices = c.get("prices") or {}
    buy = prices.get("buy") or {}
    yes, no = _price(buy.get("yes")), _price(buy.get("no"))
    if yes is None and no is None:
        return None
    label = (c.get("label") or "").strip()
    m = Mkt(
        venue="gemini", id=sym, text=_contract_text(ev, c),
        yes_ask=yes, no_ask=no,
        close=fdate(c.get("expiryDate")) or fdate(ev.get("expiryDate")),
        url=WEB, fee_rate=TAKER_RATE, fee_model="pq",
        tick=fnum(c.get("priceIncrement")) or 0.01,
        yes_label=label or "Yes", venue_name="Gemini",
        sport=(ev.get("category") or "").lower() == "sports" or bool(ev.get("sportsMarket")),
    )
    m.event = ev.get("ticker") or ev.get("id")
    m.exclusive = ev.get("type") == "categorical"
    m.qty_min = fnum(c.get("quantityMinimum")) or 1.0
    m.qty_step = fnum(c.get("quantityIncrement")) or 1.0
    return m


_EVENT_CACHE = {}          # instrumentSymbol -> raw event (for the order book helper)


def _walk_events(ev):
    """Game events can carry child events; yield the event and every child."""
    yield ev
    for child in ev.get("events") or []:
        yield from _walk_events(child)


def fetch_gemini(progress=None, max_pages=60, page=500):
    out = []
    for i in range(max_pages):
        d = http_json(API + EVENTS, {"status": "active", "limit": page, "offset": i * page}, timeout=60)
        rows = d.get("data") or []
        for top in rows:
            for ev in _walk_events(top):
                for c in ev.get("contracts") or []:
                    m = _to_mkt(ev, c)
                    if m:
                        out.append(m)
                        _EVENT_CACHE[m.id] = ev
        if progress:
            progress(f"Loading Gemini markets… {len(out):,}")
        total = (d.get("pagination") or {}).get("total")
        if len(rows) < page or (total is not None and (i + 1) * page >= total):
            break
    return out


def gemini_quotes(symbols):
    """Fresh prices for specific contracts. The events list is the only public price source, so this
    re-reads events (cheap: one call per 500 events) and keeps the requested symbols."""
    want = set(symbols)
    if not want:
        return {}
    return {m.id: m for m in fetch_gemini() if m.id in want}


# ---------------------------------------------------------------- order book
def _levels(rows, yes_side_bids=False):
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            p, q = fnum(r.get("price")), fnum(r.get("quantity") or r.get("amount"))
        else:
            p, q = fnum(r[0]), fnum(r[1])
        if p is None or q is None or q <= 0:
            continue
        out.append((round(1 - p, 4) if yes_side_bids else p, q))
    return sorted(o for o in out if 0 < o[0] < 1)


def _book_from_entry(entry):
    """Order book entry → ladders. Gemini quotes the YES side: asks are YES for sale; a YES bid at p
    is a NO for sale at 1 − p (the same convention as Kalshi / Polymarket US)."""
    if not isinstance(entry, dict):
        return None
    if "yes" in entry and "no" in entry and isinstance(entry["yes"], dict):
        return {"yes": _levels(entry["yes"].get("asks")), "no": _levels(entry["no"].get("asks"))}
    asks, bids = entry.get("asks"), entry.get("bids")
    if asks is None and bids is None:
        return None
    return {"yes": _levels(asks), "no": _levels(bids, yes_side_bids=True)}


def gemini_book(symbol, mkt=None):
    """Full depth when Gemini publishes it with the event (contractOrderbooks); otherwise only the best
    price, with size unknown (Gemini has no documented public order-book endpoint for predictions)."""
    ev = _EVENT_CACHE.get(symbol)
    books = (ev or {}).get("contractOrderbooks") or {}
    entry = None
    if isinstance(books, dict):
        c = next((c for c in (ev or {}).get("contracts", []) if c.get("instrumentSymbol") == symbol), {})
        for k in (symbol, c.get("id"), c.get("ticker"), c.get("instrumentSymbol")):
            if k and k in books:
                entry = books[k]
                break
    elif isinstance(books, list):
        entry = next((b for b in books if symbol in (b.get("symbol"), b.get("instrumentSymbol"))), None)
    book = _book_from_entry(entry)
    if book and (book["yes"] or book["no"]):
        book["depth_known"] = True
        return book
    m = mkt
    if m is None:
        c = next((c for c in (ev or {}).get("contracts", []) if c.get("instrumentSymbol") == symbol), None)
        m = _to_mkt(ev, c) if ev and c else None
    if not m:
        return {"yes": [], "no": [], "depth_known": False}
    # size unknown: report one contract so callers never assume depth that may not exist
    return {"yes": [(m.yes_ask, 1.0)] if m.yes_ask else [], "no": [(m.no_ask, 1.0)] if m.no_ask else [],
            "depth_known": False}


# ================================================================== trading
class GeminiClient:
    _nonce_lock = threading.Lock()
    _last_nonce = 0

    def __init__(self, api_key: str, api_secret: str):
        self.key = (api_key or "").strip()
        self.secret = (api_secret or "").strip().encode()
        if not self.key or not self.secret:
            raise BrokerError("Paste both the Gemini API key and the API secret.")

    # ------------------------------------------------------------ signing
    @classmethod
    def _nonce(cls):
        with cls._nonce_lock:
            n = max(int(time.time() * 1000), cls._last_nonce + 1)
            cls._last_nonce = n
            return n

    def _headers(self, path, params=None):
        payload = {"request": path, "nonce": self._nonce(), **(params or {})}
        b64 = base64.b64encode(json.dumps(payload).encode())
        sig = hmac.new(self.secret, b64, hashlib.sha384).hexdigest()
        return {"Content-Type": "text/plain", "Content-Length": "0", "Cache-Control": "no-cache",
                "X-GEMINI-APIKEY": self.key, "X-GEMINI-PAYLOAD": b64.decode(), "X-GEMINI-SIGNATURE": sig}

    def _post(self, path, params=None):
        req = urllib.request.Request(API + path, data=b"", method="POST",
                                     headers={**UA, **self._headers(path, params)})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode() or "{}")
            except Exception:
                body = {}
            reason = str(body.get("reason") or body.get("error") or "")
            msg = str(body.get("message") or reason or f"HTTP {e.code}")
            low = (reason + " " + msg).lower()
            if "term" in low:
                raise BrokerError("Gemini needs you to accept the Prediction Markets terms first. Open "
                                  "gemini.com, go to Predictions, accept the terms, then try again.")
            if e.code == 403 or "invalidapikey" in low or "invalidsignature" in low:
                raise BrokerError("Gemini rejected the key. Check the API key and secret, and that the key has "
                                  "the NewOrder permission (and Fund Management/balances read).")
            if "invalidnonce" in low:
                raise BrokerError("Gemini rejected the request time. Make sure this computer's clock is correct.")
            if "insufficient" in low:
                raise BrokerError("Gemini: not enough USD available for this order.")
            raise BrokerError(f"Gemini: {msg}")
        except urllib.error.URLError as e:
            raise BrokerError(f"Couldn't reach Gemini: {e.reason}")

    # ------------------------------------------------------------ account
    def balance(self) -> float:
        rows = self._post("/v1/balances")
        usd = next((r for r in rows or [] if (r.get("currency") or "").upper() == "USD"), None)
        if not usd:
            return 0.0
        v = fnum(usd.get("available"))
        return v if v is not None else (fnum(usd.get("amount")) or 0.0)

    def positions(self):
        d = self._post("/v1/prediction-markets/positions")
        out = []
        for p in d.get("positions") or []:
            qty = fnum(p.get("totalQuantity")) or 0.0
            if not qty:
                continue
            meta = p.get("contractMetadata") or {}
            out.append({"market": meta.get("eventName") or meta.get("contractName") or p.get("symbol"),
                        "side": (p.get("outcome") or "").upper(), "contracts": qty,
                        "value": fnum(p.get("marketValue")), "url": WEB})
        return out

    def buy(self, symbol: str, side: str, price: float, count: float, tick: float = 0.01):
        """Immediate-or-cancel limit buy of YES or NO at no more than `price` each. Gemini prices each
        outcome directly (outcome=no, price = the NO price), so no 1 − p conversion is needed."""
        if side not in ("yes", "no"):
            raise BrokerError("Side must be yes or no.")
        px = math.floor(round(price / tick, 6)) * tick         # never round a buy price up
        qty = math.floor(count)
        if qty < 1 or not (0 < px < 1):
            raise BrokerError("Order too small or price out of range.")
        d = self._post("/v1/prediction-markets/order", {
            "symbol": symbol, "orderType": "limit", "side": "buy", "outcome": side,
            "quantity": str(qty), "price": f"{px:.4f}".rstrip("0").rstrip("."),
            "timeInForce": "immediate-or-cancel",
        })
        filled = fnum(d.get("filledQuantity")) or 0.0
        avg = fnum(d.get("avgExecutionPrice"))
        fee = math.ceil(round(TAKER_RATE * filled * (avg or px) * (1 - (avg or px)) * 100, 6)) / 100 if filled else 0.0
        return {"order_id": d.get("orderId"), "filled": filled, "avg_price": avg, "fee": fee}


def _gemini_sell(self, symbol: str, side: str, price: float, count: float, tick: float = 0.01):
    """Immediate-or-cancel limit sell of YES or NO you hold, getting at least `price` each."""
    if side not in ("yes", "no"):
        raise BrokerError("Side must be yes or no.")
    px = math.ceil(round(price / tick, 6)) * tick            # never round a sell price down
    qty = math.floor(count)
    if qty < 1 or not (0 < px < 1):
        raise BrokerError("Order too small or price out of range.")
    d = self._post("/v1/prediction-markets/order", {
        "symbol": symbol, "orderType": "limit", "side": "sell", "outcome": side,
        "quantity": str(qty), "price": f"{px:.4f}".rstrip("0").rstrip("."),
        "timeInForce": "immediate-or-cancel",
    })
    filled = fnum(d.get("filledQuantity")) or 0.0
    avg = fnum(d.get("avgExecutionPrice"))
    fee = math.ceil(round(TAKER_RATE * filled * (avg or px) * (1 - (avg or px)) * 100, 6)) / 100 if filled else 0.0
    return {"order_id": d.get("orderId"), "filled": filled, "avg_price": avg, "fee": fee}


GeminiClient.sell = _gemini_sell
