"""
Account connections and order placement.

Your keys never leave your computer: they are only used to sign requests that go
straight to Kalshi and Polymarket US.
"""
import base64, math, time, uuid, urllib.error

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding

from engine import KALSHI_API, KALSHI_PATH_PREFIX, fnum, http_json, kalshi_url


class BrokerError(Exception):
    pass


def _http_error_text(e):
    try:
        return f"HTTP {e.code}: {e.read().decode()[:300]}"
    except Exception:
        return str(e)


def _round_to_tick(px, tick):
    return round(round(px / tick) * tick, 4)


# ================================================================== Kalshi
class KalshiClient:
    def __init__(self, key_id: str, private_key_pem: str):
        self.key_id = key_id.strip()
        try:
            self.key = serialization.load_pem_private_key(private_key_pem.strip().encode(), password=None)
        except Exception as e:
            raise BrokerError("That private key couldn't be read. Paste the whole file, "
                              "including the BEGIN and END lines.") from e

    def _sign(self, msg: bytes) -> str:
        if isinstance(self.key, ed25519.Ed25519PrivateKey):
            sig = self.key.sign(msg)
        else:
            sig = self.key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                 salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        return base64.b64encode(sig).decode()

    def _req(self, method, path, params=None, body=None):
        ts = str(int(time.time() * 1000))
        full_path = KALSHI_PATH_PREFIX + path
        headers = {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": self._sign((ts + method + full_path).encode()),
        }
        try:
            return http_json(KALSHI_API + path, params, method, body, headers)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise BrokerError("Kalshi rejected the key (401). Check the Key ID and private key.")
            raise BrokerError(f"Kalshi: {_http_error_text(e)}")

    def balance(self) -> float:
        d = self._req("GET", "/portfolio/balance")
        if "balance_dollars" in d:
            return fnum(d["balance_dollars"]) or 0.0
        return (fnum(d.get("balance")) or 0.0) / 100          # integer cents

    def positions(self):
        d = self._req("GET", "/portfolio/positions", {"limit": 200, "count_filter": "position"})
        out = []
        for p in d.get("market_positions", []):
            qty = fnum(p.get("position_fp"))
            if qty is None:
                qty = fnum(p.get("position")) or 0.0
            if not qty:
                continue
            exposure = fnum(p.get("market_exposure_dollars"))
            if exposure is None:
                exposure = (fnum(p.get("market_exposure")) or 0) / 100
            out.append({"market": p.get("ticker"), "side": "YES" if qty > 0 else "NO",
                        "contracts": abs(qty), "value": exposure,
                        "url": kalshi_url(p.get("event_ticker") or p.get("ticker", "").rsplit("-", 1)[0])})
        return out

    def buy(self, ticker: str, side: str, price: float, count: float, tick: float = 0.01):
        """Buy `count` YES or NO contracts, paying at most `price` each. Immediate-or-cancel:
        whatever doesn't fill right now is cancelled, so nothing is left resting."""
        # The V2 order endpoint quotes from the YES side: buying NO at q == selling YES at 1-q.
        yes_px = price if side == "yes" else 1 - price
        body = {
            "ticker": ticker,
            "side": "bid" if side == "yes" else "ask",
            "count": f"{math.floor(count * 100) / 100:.2f}",
            "price": f"{round(yes_px, 4):.4f}",
            "time_in_force": "immediate_or_cancel",
            "self_trade_prevention_type": "taker_at_cross",
            "client_order_id": str(uuid.uuid4()),
        }
        d = self._req("POST", "/portfolio/events/orders", body=body)
        filled = fnum(d.get("fill_count")) or 0.0
        avg_yes = fnum(d.get("average_fill_price"))
        avg = None if avg_yes is None else (avg_yes if side == "yes" else round(1 - avg_yes, 4))
        fee = (fnum(d.get("average_fee_paid")) or 0.0) * filled
        return {"order_id": d.get("order_id"), "filled": filled, "avg_price": avg, "fee": round(fee, 2)}


    def sell(self, ticker: str, side: str, price: float, count: float, tick: float = 0.01):
        """Sell `count` YES or NO contracts you hold, getting at least `price` each (immediate-or-cancel).
        Selling YES at p = an ask at p; selling NO at q = a YES bid at 1 − q (Kalshi nets it against your NO)."""
        yes_px = price if side == "yes" else 1 - price
        body = {
            "ticker": ticker,
            "side": "ask" if side == "yes" else "bid",
            "count": f"{math.floor(count * 100) / 100:.2f}",
            "price": f"{round(yes_px, 4):.4f}",
            "time_in_force": "immediate_or_cancel",
            "self_trade_prevention_type": "taker_at_cross",
            "client_order_id": str(uuid.uuid4()),
        }
        d = self._req("POST", "/portfolio/events/orders", body=body)
        filled = fnum(d.get("fill_count")) or 0.0
        avg_yes = fnum(d.get("average_fill_price"))
        avg = None if avg_yes is None else (avg_yes if side == "yes" else round(1 - avg_yes, 4))
        fee = (fnum(d.get("average_fee_paid")) or 0.0) * filled
        return {"order_id": d.get("order_id"), "filled": filled, "avg_price": avg, "fee": round(fee, 2)}


# ================================================================== Polymarket US
class PolyUSClient:
    def __init__(self, key_id: str, secret_key: str):
        try:
            from polymarket_us import PolymarketUS
        except ImportError as e:
            raise BrokerError("The polymarket-us package isn't installed. Re-run the start script.") from e
        self.c = PolymarketUS(key_id=key_id.strip(), secret_key=secret_key.strip())

    def _call(self, fn, *a):
        from polymarket_us import AuthenticationError, PolymarketUSError
        try:
            return fn(*a)
        except AuthenticationError:
            raise BrokerError("Polymarket US rejected the key. Check the Key ID and Secret Key.")
        except PolymarketUSError as e:
            raise BrokerError(f"Polymarket US: {getattr(e, 'message', e)}")
        except Exception as e:
            raise BrokerError(f"Polymarket US: {e}")

    def balance(self) -> float:
        d = self._call(self.c.account.balances)
        bals = d.get("balances") or []
        usd = next((b for b in bals if b.get("currency") == "USD"), bals[0] if bals else {})
        bp = fnum(usd.get("buyingPower"))
        return bp if bp is not None else (fnum(usd.get("currentBalance")) or 0.0)

    def positions(self):
        d = self._call(self.c.portfolio.positions)
        out = []
        for slug, p in (d.get("positions") or {}).items():
            qty = fnum(p.get("netPositionDecimal"))
            if qty is None:
                qty = fnum(p.get("netPosition")) or 0.0
            if not qty:
                continue
            meta = p.get("marketMetadata") or {}
            out.append({"market": meta.get("title") or slug, "side": "YES" if qty > 0 else "NO",
                        "contracts": abs(qty), "value": fnum(p.get("cost")),
                        "url": f"https://polymarket.us/event/{'-'.join(slug.split('-')[1:-1]) or slug}"})
        return out

    def net_position(self, slug: str) -> float:
        d = self._call(self.c.portfolio.positions, {"market": slug})
        p = (d.get("positions") or {}).get(slug) or {}
        q = fnum(p.get("netPositionDecimal"))
        return q if q is not None else (fnum(p.get("netPosition")) or 0.0)

    def buy(self, slug: str, side: str, price: float, count: float, tick: float = 0.01):
        """Immediate-or-cancel limit buy. Polymarket US quotes prices on the YES side,
        so buying NO at q is sent as BUY_SHORT at the YES-equivalent price 1 - q."""
        yes_px = price if side == "yes" else 1 - price
        params = {
            "marketSlug": slug,
            "intent": "ORDER_INTENT_BUY_LONG" if side == "yes" else "ORDER_INTENT_BUY_SHORT",
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": f"{_round_to_tick(yes_px, tick):.4f}".rstrip("0").rstrip("."),
                      "currency": "USD"},
            "quantity": math.floor(count),
            "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_MANUAL",
            "synchronousExecution": True,
            "maxBlockTime": "5",
        }
        before = self.net_position(slug)
        d = self._call(self.c.orders.create, params)
        # Position change is the most reliable fill count; executions are a fallback.
        after = self.net_position(slug)
        filled = abs(after - before)
        if not filled:
            filled = sum(fnum(e.get("lastShares")) or 0 for e in d.get("executions") or []
                         if e.get("type") in ("EXECUTION_TYPE_FILL", "EXECUTION_TYPE_PARTIAL_FILL"))
        fee = sum(fnum(e.get("commissionNotionalCollected")) or 0 for e in d.get("executions") or [])
        return {"order_id": d.get("id"), "filled": filled, "avg_price": None, "fee": round(fee, 2)}


def _poly_sell(self, slug: str, side: str, price: float, count: float, tick: float = 0.01):
    """Immediate-or-cancel limit sell of a position you hold. Selling YES = SELL_LONG at ≥ price;
    selling NO at ≥ q = SELL_SHORT at the YES-equivalent price ≤ 1 − q."""
    yes_px = price if side == "yes" else 1 - price
    params = {
        "marketSlug": slug,
        "intent": "ORDER_INTENT_SELL_LONG" if side == "yes" else "ORDER_INTENT_SELL_SHORT",
        "type": "ORDER_TYPE_LIMIT",
        "price": {"value": f"{_round_to_tick(yes_px, tick):.4f}".rstrip("0").rstrip("."), "currency": "USD"},
        "quantity": math.floor(count),
        "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
        "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_MANUAL",
        "synchronousExecution": True,
        "maxBlockTime": "5",
    }
    before = self.net_position(slug)
    d = self._call(self.c.orders.create, params)
    after = self.net_position(slug)
    filled = abs(after - before)
    if not filled:
        filled = sum(fnum(e.get("lastShares")) or 0 for e in d.get("executions") or []
                     if e.get("type") in ("EXECUTION_TYPE_FILL", "EXECUTION_TYPE_PARTIAL_FILL"))
    fee = sum(fnum(e.get("commissionNotionalCollected")) or 0 for e in d.get("executions") or [])
    return {"order_id": d.get("id"), "filled": filled, "avg_price": None, "fee": round(fee, 2)}


PolyUSClient.sell = _poly_sell


# ================================================================== Demo (no real money)
class DemoClient:
    """Pretend account used by --demo and paper trading. Fills at the quoted price."""
    def __init__(self, venue, balance=500.0):
        self.venue, self.cash, self.pos = venue, balance, {}

    def balance(self):
        return round(self.cash, 2)

    def positions(self):
        return [{"market": k, "side": s.upper(), "contracts": q, "value": None, "url": ""}
                for (k, s), q in self.pos.items() if q]

    def buy(self, market, side, price, count, tick=0.01):
        n = math.floor(count)
        self.cash -= n * price
        self.pos[(market, side)] = self.pos.get((market, side), 0) + n
        return {"order_id": f"demo-{uuid.uuid4().hex[:8]}", "filled": n, "avg_price": price, "fee": 0.0}

    def sell(self, market, side, price, count, tick=0.01):
        n = min(math.floor(count), self.pos.get((market, side), math.floor(count)))
        self.cash += n * price
        self.pos[(market, side)] = self.pos.get((market, side), 0) - n
        return {"order_id": f"demo-{uuid.uuid4().hex[:8]}", "filled": n, "avg_price": price, "fee": 0.0}
