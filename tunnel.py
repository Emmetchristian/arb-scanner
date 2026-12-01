"""
Secure phone link through a Cloudflare "quick tunnel" (free, no account).

When phone access is on, this downloads Cloudflare's official `cloudflared` program once (into
~/.arb-scanner/bin) and runs it. It gives an https://<random>.trycloudflare.com address that forwards
to this app, so your phone can open it from anywhere. Nothing on your computer is opened to the
internet except this app, and the app still requires login for anything coming through the link.
The address changes each time the app restarts; the app sends you the new one through ntfy.
"""
import platform, re, shutil, stat, subprocess, tarfile, threading, time, urllib.request
from pathlib import Path

RELEASES = "https://github.com/cloudflare/cloudflared/releases/latest/download/"
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def _asset():
    sysname, arch = platform.system(), platform.machine().lower()
    a64 = arch in ("arm64", "aarch64")
    if sysname == "Windows":
        return "cloudflared-windows-amd64.exe", "cloudflared.exe"
    if sysname == "Darwin":
        return ("cloudflared-darwin-arm64.tgz" if a64 else "cloudflared-darwin-amd64.tgz"), "cloudflared"
    return ("cloudflared-linux-arm64" if a64 else "cloudflared-linux-amd64"), "cloudflared"


class Tunnel:
    def __init__(self, bin_dir: Path, port: int, on_url=None):
        self.bin_dir, self.port, self.on_url = Path(bin_dir), port, on_url
        self.proc = None
        self.url = None
        self.status = "off"          # off | downloading | starting | on | error
        self.error = None
        self.want = False
        self._lock = threading.Lock()

    def binary(self):
        found = shutil.which("cloudflared")
        if found:
            return found
        asset, name = _asset()
        path = self.bin_dir / name
        if path.exists() and path.stat().st_size > 1_000_000:
            return str(path)
        self.status = "downloading"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.bin_dir / (asset + ".part")
        req = urllib.request.Request(RELEASES + asset, headers={"User-Agent": "arb-scanner"})
        with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
        if asset.endswith(".tgz"):
            with tarfile.open(tmp) as t:
                member = next(m for m in t.getmembers() if m.name.endswith("cloudflared"))
                with t.extractfile(member) as src, open(path, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            tmp.unlink()
        else:
            tmp.replace(path)
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return str(path)

    def start(self):
        with self._lock:
            self.want = True
            if self.proc and self.proc.poll() is None:
                return
            threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        with self._lock:
            self.want = False
            p, self.proc = self.proc, None
            self.url, self.status = None, "off"
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(5)
            except Exception:
                p.kill()

    def _run(self):
        backoff = 5
        while self.want:
            try:
                exe = self.binary()
                self.status, self.error, self.url = "starting", None, None
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                self.proc = subprocess.Popen(
                    [exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.port}"],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, creationflags=flags)
                for line in self.proc.stdout:
                    if not self.url:
                        m = URL_RE.search(line)
                        if m:
                            self.url, self.status = m.group(0), "on"
                            backoff = 5
                            if self.on_url:
                                try:
                                    self.on_url(self.url)
                                except Exception:
                                    pass
                    if not self.want:
                        break
                self.proc.wait()
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
            if not self.want:
                break
            self.status, self.url = "error", None
            self.error = self.error or "The secure link stopped; reconnecting…"
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)
        self.status = "off"
