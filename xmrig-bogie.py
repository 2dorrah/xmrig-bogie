#!/usr/bin/env python3
"""
XMRig Control Platform — single-file, local-only controller.

Default mode is PAPER: it does not launch a miner or connect to a pool.
Live mining requires BOTH:
  1) config.json: "mode": "live"
  2) config.json: "live_enabled": true
and a configured pool URL + wallet/worker username.

Designed for Termux/Linux. XMRig itself is a separate executable.
Dashboard binds to 127.0.0.1 only.
"""

from __future__ import annotations

import json
import os
import platform
import secrets
import shutil
import signal
import subprocess
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "xmrig_platform.json"
LOG_PATH = ROOT / "xmrig_platform.log"
XMRIG_CONFIG_PATH = ROOT / "xmrig.generated.json"
AUDIT_PATH = ROOT / "xmrig_audit.jsonl"

DEFAULT_CONFIG: dict[str, Any] = {
    "mode": "paper",
    "live_enabled": False,
    "xmrig_path": "xmrig",
    "algorithm": "ghostrider",
    "threads": max(1, (os.cpu_count() or 2) - 1),
    "max_cpu_usage": 50,
    "auto_restart": True,
    "restart_delay_seconds": 10,
    "pool": {
        "url": "",
        "user": "",
        "password": "x",
        "tls": False,
        "keepalive": True
    },
    "dashboard": {"host": "127.0.0.1", "port": 8765},
    "xmrig_api": {
        "host": "127.0.0.1",
        "port": 18080,
        "token": secrets.token_urlsafe(24)
    }
}

_lock = threading.RLock()
_process: subprocess.Popen | None = None
_started_at: float | None = None
_last_exit: int | None = None
_last_error = ""
_last_api: dict[str, Any] = {}
_stop_event = threading.Event()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def audit(event: str, detail: str = "") -> None:
    row = {"time": utc_now(), "event": event, "detail": detail}
    with AUDIT_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        save_config(DEFAULT_CONFIG)
        return json.loads(json.dumps(DEFAULT_CONFIG))
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        cfg = json.load(f)
    # Fill missing keys without overwriting user values.
    for key, value in DEFAULT_CONFIG.items():
        if key not in cfg:
            cfg[key] = value
    for section in ("pool", "dashboard", "xmrig_api"):
        for key, value in DEFAULT_CONFIG[section].items():
            cfg.setdefault(section, {})
            cfg[section].setdefault(key, value)
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_PATH)


def resolve_xmrig(cfg: dict[str, Any]) -> str | None:
    raw = str(cfg.get("xmrig_path", "xmrig"))
    candidate = Path(raw).expanduser()
    if candidate.is_file():
        return str(candidate.resolve())
    return shutil.which(raw)


def live_ready(cfg: dict[str, Any]) -> tuple[bool, str]:
    if cfg.get("mode") != "live" or cfg.get("live_enabled") is not True:
        return False, "Paper mode is active. Explicitly enable live mining in the config."
    pool = cfg.get("pool", {})
    if not pool.get("url") or not pool.get("user"):
        return False, "Pool URL and wallet/worker username are required."
    if "YOUR_WALLET" in str(pool.get("user")) or "<" in str(pool.get("user")):
        return False, "Replace the placeholder pool username with your own wallet/worker."
    if not resolve_xmrig(cfg):
        return False, "XMRig executable not found. Install/build XMRig and set xmrig_path."
    return True, "Ready"


def write_xmrig_config(cfg: dict[str, Any]) -> None:
    pool = cfg["pool"]
    api = cfg["xmrig_api"]
    xcfg = {
        "autosave": True,
        "algo": cfg.get("algorithm", "ghostrider"),
        "background": False,
        "colors": False,
        "title": False,
        "randomx": {"init": -1, "mode": "auto", "1gb-pages": False, "rdmsr": False, "wrmsr": False},
        "cpu": {
            "enabled": True,
            "huge-pages": False,
            "priority": 1,
            "max-threads-hint": int(cfg.get("max_cpu_usage", 50)),
            "yield": True
        },
        "opencl": {"enabled": False},
        "cuda": {"enabled": False},
        "pools": [{
            "url": pool["url"],
            "user": pool["user"],
            "pass": pool.get("password", "x"),
            "keepalive": bool(pool.get("keepalive", True)),
            "tls": bool(pool.get("tls", False)),
            "enabled": True
        }],
        "http": {
            "enabled": True,
            "host": api["host"],
            "port": int(api["port"]),
            "access-token": api["token"],
            "restricted": True
        }
    }
    XMRIG_CONFIG_PATH.write_text(json.dumps(xcfg, indent=2), encoding="utf-8")


def fetch_xmrig_summary(cfg: dict[str, Any]) -> dict[str, Any]:
    api = cfg["xmrig_api"]
    url = f"http://{api['host']}:{int(api['port'])}/2/summary"
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + api["token"]})
    try:
        with urllib.request.urlopen(req, timeout=1.5) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:
        return {}


def miner_state() -> dict[str, Any]:
    global _last_api
    cfg = load_config()
    with _lock:
        proc = _process
        running = proc is not None and proc.poll() is None
        pid = proc.pid if running else None
        uptime = int(time.time() - _started_at) if running and _started_at else 0
        exit_code = _last_exit
        error = _last_error
    api = fetch_xmrig_summary(cfg) if running else {}
    if api:
        _last_api = api
    hashrate = api.get("hashrate", {}).get("total", [])
    total_hashrate = hashrate[0] if hashrate else None
    results = api.get("results", {})
    return {
        "mode": cfg.get("mode"),
        "live_enabled": cfg.get("live_enabled"),
        "running": running,
        "pid": pid,
        "uptime_seconds": uptime,
        "last_exit_code": exit_code,
        "last_error": error,
        "algorithm": cfg.get("algorithm"),
        "threads": cfg.get("threads"),
        "hashrate_hs": total_hashrate,
        "accepted": results.get("shares_good"),
        "rejected": results.get("shares_total", 0) - results.get("shares_good", 0)
                    if isinstance(results.get("shares_total"), int) and isinstance(results.get("shares_good"), int)
                    else None,
        "pool": cfg.get("pool", {}).get("url", ""),
        "platform": platform.platform(),
        "time": utc_now()
    }


def start_miner() -> tuple[bool, str]:
    global _process, _started_at, _last_error, _last_exit
    cfg = load_config()
    ok, reason = live_ready(cfg)
    if not ok:
        audit("start_blocked", reason)
        return False, reason
    with _lock:
        if _process is not None and _process.poll() is None:
            return True, "XMRig is already running."
        binary = resolve_xmrig(cfg)
        write_xmrig_config(cfg)
        try:
            log = LOG_PATH.open("a", encoding="utf-8")
            _process = subprocess.Popen(
                [binary, "--config", str(XMRIG_CONFIG_PATH), "--threads", str(int(cfg["threads"]))],
                cwd=str(ROOT),
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL
            )
            _started_at = time.time()
            _last_error = ""
            _last_exit = None
            audit("miner_started", f"pid={_process.pid}; pool={cfg['pool']['url']}")
            return True, f"XMRig started (PID {_process.pid})."
        except Exception as exc:
            _last_error = str(exc)
            audit("start_error", _last_error)
            return False, _last_error


def stop_miner() -> tuple[bool, str]:
    global _process, _last_exit
    with _lock:
        proc = _process
        if proc is None or proc.poll() is not None:
            return True, "XMRig is not running."
        try:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
            _last_exit = proc.returncode
            audit("miner_stopped", f"exit={proc.returncode}")
            return True, "XMRig stopped."
        except Exception as exc:
            audit("stop_error", str(exc))
            return False, str(exc)


def supervisor() -> None:
    global _last_exit, _last_error
    while not _stop_event.is_set():
        time.sleep(2)
        cfg = load_config()
        with _lock:
            proc = _process
        if proc is not None and proc.poll() is not None:
            with _lock:
                _last_exit = proc.returncode
                _process_ref = _process
                # Keep the last process reference for state reporting; start_miner replaces it.
            audit("miner_exit", f"exit={proc.returncode}")
            if cfg.get("auto_restart") and cfg.get("mode") == "live" and cfg.get("live_enabled") is True:
                time.sleep(max(3, int(cfg.get("restart_delay_seconds", 10))))
                ok, message = start_miner()
                if not ok:
                    _last_error = message


HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>XMRig Control</title>
<style>
:root{color-scheme:dark}body{margin:0;background:#07101d;color:#e8f4ff;font:15px system-ui}
main{max-width:920px;margin:auto;padding:22px}.hero{border:1px solid #0acbff;border-radius:16px;padding:18px;background:linear-gradient(135deg,#09233a,#10102d)}
h1{margin:0 0 6px;color:#69e5ff}small,.muted{color:#9ab4c9}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin:14px 0}
.card{background:#0c1a2b;border:1px solid #21445e;border-radius:12px;padding:14px}.v{font-size:23px;font-weight:700;color:#7ef5d0}
button{padding:12px 18px;border:0;border-radius:9px;margin:5px 8px 5px 0;font-weight:700;background:#13bde8;color:#03111c}
.stop{background:#ff5574}.note{padding:12px;border-left:3px solid #ffca57;background:#201d15;border-radius:7px}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#050b13;padding:12px;border-radius:8px}
</style></head><body><main>
<div class="hero"><h1>XMRig Mining Platform</h1><div>Local control • process supervision • live telemetry</div>
<p class="muted">Dashboard: 127.0.0.1 only. Mining is disabled by default.</p></div>
<div class="note" id="modeNote">Loading mode…</div>
<div class="grid">
<div class="card">Status<div class="v" id="status">—</div></div>
<div class="card">Hashrate<div class="v" id="hash">—</div></div>
<div class="card">Accepted shares<div class="v" id="accepted">—</div></div>
<div class="card">Uptime<div class="v" id="uptime">—</div></div>
<div class="card">Algorithm<div class="v" id="algo">—</div></div>
<div class="card">CPU threads<div class="v" id="threads">—</div></div>
</div>
<button onclick="act('start')">Start XMRig</button><button class="stop" onclick="act('stop')">Stop XMRig</button>
<h3>Runtime details</h3><pre id="details">Loading…</pre>
<p class="muted">Edit xmrig_platform.json to configure pool, wallet/worker, algorithm, threads, and live mode. See the setup notes printed at startup.</p>
</main><script>
async function refresh(){try{let r=await fetch('/api/status');let s=await r.json();
document.getElementById('status').textContent=s.running?'RUNNING':'STOPPED';
document.getElementById('hash').textContent=s.hashrate_hs==null?'—':Number(s.hashrate_hs).toFixed(2)+' H/s';
document.getElementById('accepted').textContent=s.accepted??'—';
document.getElementById('uptime').textContent=s.uptime_seconds+' s';
document.getElementById('algo').textContent=s.algorithm;
document.getElementById('threads').textContent=s.threads;
document.getElementById('modeNote').textContent=s.mode==='live'&&s.live_enabled?'LIVE MINING ENABLED — pool traffic may occur.':'PAPER MODE — no mining process will start.';
document.getElementById('details').textContent=JSON.stringify(s,null,2);
}catch(e){document.getElementById('details').textContent=String(e)}}
async function act(a){let r=await fetch('/api/'+a,{method:'POST'});let d=await r.json();alert(d.message);refresh()}
refresh();setInterval(refresh,3000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, data: bytes, content_type: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path == "/":
            self._send(200, HTML.encode(), "text/html")
        elif self.path == "/api/status":
            self._send(200, json.dumps(miner_state()).encode())
        else:
            self._send(404, b'{"error":"not found"}')

    def do_POST(self) -> None:
        if self.path == "/api/start":
            ok, message = start_miner()
        elif self.path == "/api/stop":
            ok, message = stop_miner()
        else:
            self._send(404, b'{"error":"not found"}')
            return
        self._send(200 if ok else 400, json.dumps({"ok": ok, "message": message}).encode())

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep HTTP requests out of the terminal; miner output goes to its own log.
        return


def main() -> None:
    cfg = load_config()
    host = cfg["dashboard"]["host"]
    port = int(cfg["dashboard"]["port"])
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("Security stop: dashboard must bind to localhost only.")
    threading.Thread(target=supervisor, daemon=True).start()
    server = ThreadingHTTPServer((host, port), Handler)
    print("XMRig Control Platform")
    print(f"Dashboard: http://{host}:{port}")
    print(f"Config:    {CONFIG_PATH}")
    print(f"XMRig log: {LOG_PATH}")
    print(f"Mode:      {cfg.get('mode')} (live_enabled={cfg.get('live_enabled')})")
    print("\nDefault is PAPER mode. To enable real mining, edit xmrig_platform.json:")
    print('  "mode": "live", "live_enabled": true')
    print("Then set your pool URL and wallet/worker username. Start from the dashboard.")
    print("\nTermux build prerequisites (run separately in Termux):")
    print("  pkg update && pkg install git cmake clang make automake libtool")
    print("  git clone https://github.com/xmrig/xmrig.git")
    print("  cd xmrig && mkdir build && cd build")
    print("  cmake .. && make -j2")
    print("Set xmrig_path in the JSON config to the resulting build/xmrig executable.")
    audit("platform_started", f"dashboard=http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down dashboard…")
    finally:
        _stop_event.set()
        stop_miner()
        server.server_close()
        audit("platform_stopped")


if __name__ == "__main__":
    main()
