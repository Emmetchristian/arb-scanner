"""
Phone access and push notifications.

Phone access: the app normally only answers this computer. With "phone access" on it also answers
other devices on your Wi-Fi (or your Tailscale network), but only after they enter your PIN.

Notifications: sent through ntfy (free app, no account). The app posts to https://ntfy.sh/<your topic>;
your phone, subscribed to that topic, shows the alert. The topic name is long and random so nobody
else can guess it.
"""
import hmac, json, secrets, socket, time, urllib.request

NTFY = "https://ntfy.sh"


# ---------------------------------------------------------------- network
def lan_ip():
    """This computer's address on the local network (no traffic is actually sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return None
    finally:
        s.close()


def all_ips():
    """Every IPv4 address this computer has (includes a Tailscale 100.x address if installed)."""
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    ip = lan_ip()
    if ip:
        ips.add(ip)
    return sorted(i for i in ips if not i.startswith("127."))


def is_loopback(addr):
    return addr in ("127.0.0.1", "::1") or (addr or "").startswith("127.")


def qr_svg(text):
    """QR code as an SVG string, or None if the qrcode package isn't installed."""
    try:
        import qrcode
        import qrcode.image.svg
    except ImportError:
        return None
    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    out = img.to_string()
    return out.decode() if isinstance(out, bytes) else out


# ---------------------------------------------------------------- PIN login
class Auth:
    MAX_TRIES = 5
    LOCKOUT = 300            # seconds after MAX_TRIES wrong PINs
    SESSION_DAYS = 30

    GLOBAL_MAX = 20          # wrong PINs from everyone, per hour, before remote logins shut off

    def __init__(self, store):
        self.store = store   # dict persisted by the app: {"pin": "...", "sessions": {token: expiry}}
        self.fails = {}      # ip -> (count, first_fail_time)
        self.all_fails = []  # times of every wrong PIN
        self.magic = {}      # one-time login token -> expiry

    @staticmethod
    def new_pin():
        return f"{secrets.randbelow(10**8):08d}"

    def pin(self):
        if not self.store.get("pin"):
            self.store["pin"] = self.new_pin()
        return self.store["pin"]

    def reset(self):
        self.store["pin"] = self.new_pin()
        self.store["sessions"] = {}
        self.magic = {}
        self.all_fails = []

    def magic_link(self, ttl=900):
        """One-time login token for the QR code (valid 15 minutes, single use)."""
        now = time.time()
        self.magic = {k: v for k, v in self.magic.items() if v > now}
        live = [k for k, v in self.magic.items() if v - now > 300]
        if live:
            return live[0]
        tok = secrets.token_urlsafe(24)
        self.magic[tok] = now + ttl
        return tok

    def use_magic(self, tok):
        exp = self.magic.pop(tok or "", None)
        if not exp or exp < time.time():
            return None
        return self._session()

    def _session(self):
        tok = secrets.token_urlsafe(32)
        sess = self.store.setdefault("sessions", {})
        sess[tok] = time.time() + self.SESSION_DAYS * 86400
        for k in [k for k, exp in sess.items() if exp < time.time()]:
            sess.pop(k)
        return tok

    def locked(self, ip):
        self.all_fails = [t for t in self.all_fails if time.time() - t < 3600]
        if len(self.all_fails) >= self.GLOBAL_MAX:
            return 3600
        n, t = self.fails.get(ip, (0, 0))
        if n >= self.MAX_TRIES and time.time() - t < self.LOCKOUT:
            return int(self.LOCKOUT - (time.time() - t))
        if n >= self.MAX_TRIES:
            self.fails.pop(ip, None)
        return 0

    def login(self, ip, pin):
        if self.locked(ip):
            return None
        if hmac.compare_digest(str(pin).strip().replace(" ", ""), self.pin()):
            self.fails.pop(ip, None)
            return self._session()
        self.all_fails.append(time.time())
        n, t = self.fails.get(ip, (0, time.time()))
        self.fails[ip] = (n + 1, t if n else time.time())
        return None

    def valid(self, tok):
        exp = (self.store.get("sessions") or {}).get(tok or "")
        return bool(exp and exp > time.time())


# ---------------------------------------------------------------- notifications
def new_topic():
    return "arb-" + secrets.token_urlsafe(18).replace("_", "x").replace("-", "y").lower()


def push(topic, title, body, url=None, priority=4, tags="moneybag"):
    """Send one notification through ntfy. Returns None on success, or an error message."""
    if not topic:
        return "No notification topic set."
    headers = {"Title": title.encode("utf-8").decode("latin-1", "ignore")[:200],
               "Priority": str(priority), "Tags": tags}
    if url:
        headers["Click"] = url
    req = urllib.request.Request(f"{NTFY}/{topic}", data=body.encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
        return None
    except Exception as e:
        return f"Couldn't send the notification: {e}"


def win_chance(o):
    """Chance this bet ends in profit: 100% for arbitrage; otherwise the fair probability of the
    outcome(s) where you come out ahead."""
    oc = o.get("outcomes") or {}
    if o["kind"] == "arb":
        return 1.0 if o.get("contracts") else None
    q = o.get("fair")
    if q is None:
        return None
    p = 0.0
    if oc.get("happens", 0) > 0:
        p += q
    if oc.get("doesnt", 0) > 0:
        p += 1 - q
    return round(p, 4)


class Notifier:
    """Decides which opportunities are new enough to alert about, and remembers what it already sent."""
    REPEAT_AFTER = 12 * 3600     # same bet can alert again after this long if it's still there
    MAX_PER_SCAN = 4

    def __init__(self, store):
        self.store = store       # {"sent": {opp_id: [time, ev]}, "log": [...]}

    def pick(self, opps, min_chance, min_profit):
        sent = self.store.setdefault("sent", {})
        now = time.time()
        new = []
        for o in opps:
            if o.get("suspicious") or o.get("thin"):
                continue
            c = o.get("chance")
            if c is None or c < min_chance or o["ev"] < min_profit:
                continue
            last = sent.get(o["id"])
            if last and now - last[0] < self.REPEAT_AFTER and o["ev"] < last[1] * 1.5:
                continue
            new.append(o)
        return new

    def mark(self, opps):
        sent = self.store.setdefault("sent", {})
        now = time.time()
        for o in opps:
            sent[o["id"]] = [now, o["ev"]]
        for k in [k for k, v in sent.items() if now - v[0] > 7 * 86400]:
            sent.pop(k)

    def log(self, entry):
        lg = self.store.setdefault("log", [])
        lg.insert(0, entry)
        del lg[50:]


def describe(o):
    kind = {"arb": "Arbitrage", "hedged": f"{round((o.get('hedge_pct') or 0) * 100)}% hedged", "value": "Value bet"}[o["kind"]]
    chance = o.get("chance")
    head = f"{kind}: {'+' if o['ev'] >= 0 else '-'}${abs(o['ev']):.2f} " + ("locked in" if o["kind"] == "arb" else "expected")
    if chance is not None:
        head += f" · {round(chance * 100)}% chance of profit"
    legs = "\n".join(f"• {l['venue_name']}: buy {l['count']} {l['side'].upper()} @ ${l['avg']:.2f} — {l['text'][:90]}"
                     for l in o["legs"])
    days = o.get("days")
    when = "" if days is None else ("pays out within a day" if days < 1.5 else f"pays out in ~{round(days)} days")
    oc = o.get("outcomes") or {}
    tail = (f"\nIf it happens {oc.get('happens', 0):+.2f} · if not {oc.get('doesnt', 0):+.2f} · "
            f"${o['money_in']:.2f} in{(' · ' + when) if when else ''}")
    review = "\n⚠ Pair not confirmed yet: check both rulebooks." if o.get("status") == "review" else ""
    return head, legs + tail + review
