#!/usr/bin/env python3
"""AgentOps Console - monitor AI agent runs (logs, estimated cost, alerts).

Stdlib-only, built for Hack-mas 2026. Runs anywhere Python 3.10+,
including Fly.io Sprites / Machines with no extra dependencies.

Data honesty rules:
- Every run carries `source`: "simulated" (seed/demo rows generated here)
  or "real" (rows ingested from a connector). The UI badges them
  SIMULATED / REAL so demo data is never mistaken for real activity.
- `cost_usd` is an ESTIMATE, not billing: tokens x COST_RATE_USD_PER_TOKEN
  (an illustrative $3 per 1M tokens). The basis is stated in the UI,
  README, and /api/summary (`cost_basis`). Real rows should carry the
  provider-reported cost when available.
- State persists to disk (JSON) so restarts keep runs. Path comes from
  AGENTOPS_STATE_FILE (default ./agentops-state.json in main()).
- POST /api/run (simulation) is DISABLED by default and returns 403.
  Enable only for local demo filming with AGENTOPS_ENABLE_SIMULATE=1.
  Never enable it on a public deployment.
- POST /api/ingest (REAL rows) is DISABLED by default and returns 403.
  It is enabled by setting AGENTOPS_INGEST_TOKEN; callers must send the
  same value in the X-AgentOps-Ingest-Token header (else 401). Body: one
  JSON object, at most 16 KiB. source is always forced to "real".
"""
import hmac, json, math, os, random, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dataclasses import dataclass, asdict

COST_RATE_USD_PER_TOKEN = 0.000003  # illustrative estimate: $3 / 1M tokens
COST_BASIS = ("estimated: tokens x $0.000003 ($3 per 1M tokens, illustrative "
              "rate, not provider billing)")

INGEST_MAX_BODY = 16 * 1024
INGEST_DRAIN_MAX = 4 * INGEST_MAX_BODY  # rejected bodies read and discarded
INGEST_READ_TIMEOUT_S = 10  # a short body must not pin a thread forever
INGEST_REQUIRED = ("agent", "status", "duration_s", "tokens")
INGEST_OPTIONAL = ("error", "cost_usd", "started")


@dataclass
class Run:
    id: str
    agent: str
    status: str  # running|ok|failed
    started: float
    duration_s: float
    tokens: int
    cost_usd: float
    error: str = ""
    source: str = "simulated"  # simulated|real


def _finite(value, name):
    """Return value as a finite float; bools and non-numbers are rejected."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be finite") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def validate_ingest(payload):
    """Check one connector row; return Run fields (without id and source)."""
    if not isinstance(payload, dict):
        raise ValueError("body must be a JSON object")
    unknown = set(payload) - set(INGEST_REQUIRED) - set(INGEST_OPTIONAL)
    if unknown:
        raise ValueError(f"unknown fields: {sorted(unknown)}")
    missing = [k for k in INGEST_REQUIRED if k not in payload]
    if missing:
        raise ValueError(f"missing fields: {missing}")
    agent = payload["agent"]
    if not isinstance(agent, str) or not agent.strip() or len(agent) > 64:
        raise ValueError("agent must be a non-empty string of at most 64 chars")
    status = payload["status"]
    if status not in ("ok", "failed"):
        raise ValueError("status must be ok or failed")
    duration_s = _finite(payload["duration_s"], "duration_s")
    if not 0 <= duration_s <= 86400:
        raise ValueError("duration_s must be between 0 and 86400")
    tokens = payload["tokens"]
    if type(tokens) is not int or not 0 <= tokens <= 10_000_000:
        raise ValueError("tokens must be an integer between 0 and 10000000")
    error = payload.get("error", "")
    if not isinstance(error, str) or len(error) > 500:
        raise ValueError("error must be a string of at most 500 chars")
    if "cost_usd" in payload:
        cost_usd = _finite(payload["cost_usd"], "cost_usd")
        if cost_usd < 0:
            raise ValueError("cost_usd must be >= 0")
    else:
        cost_usd = round(tokens * COST_RATE_USD_PER_TOKEN, 4)
    if "started" in payload:
        started = _finite(payload["started"], "started")
        if started <= 0:
            raise ValueError("started must be > 0")
    else:
        started = time.time()
    return {"agent": agent, "status": status, "started": started,
            "duration_s": duration_s, "tokens": tokens,
            "cost_usd": cost_usd, "error": error}


class Store:
    """Run store with optional JSON disk persistence.

    state_path=None keeps everything in memory (tests). main() passes a
    real path so the deployed agent survives restarts.
    """

    def __init__(self, state_path=None):
        self.state_path = state_path
        self._lock = threading.Lock()
        self.runs = []
        if state_path and os.path.exists(state_path):
            self._load()
        if not self.runs:
            self._seed()
            self._save()

    def _seed(self):
        rng = random.Random(42)
        agents = ["scout", "builder", "checker", "poster"]
        now = time.time()
        for i in range(24):
            failed = rng.random() < 0.18
            tokens = rng.randint(800, 24000)
            self.runs.append(Run(
                id=f"run-{1000+i}", agent=rng.choice(agents),
                status="failed" if failed else "ok",
                started=now - rng.randint(60, 86400),
                duration_s=round(rng.uniform(4, 320), 1),
                tokens=tokens,
                cost_usd=round(tokens * COST_RATE_USD_PER_TOKEN, 4),
                error="timeout: upstream 504" if failed else "",
                source="simulated"))
        self.runs.sort(key=lambda r: -r.started)

    def _load(self):
        try:
            with open(self.state_path, encoding="utf-8") as f:
                rows = json.load(f)
            self.runs = [Run(**row) for row in rows]
        except (OSError, ValueError, TypeError):
            self.runs = []  # corrupt state -> reseed rather than crash

    def _save(self):
        if not self.state_path:
            return
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump([asdict(r) for r in self.runs], f)
        os.replace(tmp, self.state_path)  # atomic: no half-written state

    def summary(self):
        total = len(self.runs)
        failed = sum(1 for r in self.runs if r.status == "failed")
        return {
            "runs": total, "failed": failed,
            "failure_rate": round(failed / total, 3) if total else 0,
            "cost_usd": round(sum(r.cost_usd for r in self.runs), 4),
            "cost_basis": COST_BASIS,
            "tokens": sum(r.tokens for r in self.runs),
            "data_sources": {
                "simulated": sum(1 for r in self.runs
                                 if r.source == "simulated"),
                "real": sum(1 for r in self.runs if r.source == "real"),
            },
            "alerts": [asdict(r) for r in self.runs
                       if r.status == "failed"][:5],
        }

    def add_run(self, agent="manual", fail=False, source="simulated"):
        with self._lock:
            tokens = random.randint(1000, 9000)
            r = Run(id=f"run-{1000+len(self.runs)}", agent=agent,
                    status="failed" if fail else "ok", started=time.time(),
                    duration_s=round(random.uniform(3, 60), 1), tokens=tokens,
                    cost_usd=round(tokens * COST_RATE_USD_PER_TOKEN, 4),
                    error="simulated failure" if fail else "",
                    source=source)
            self.runs.insert(0, r)
            self._save()
            return r

    def ingest_real(self, payload):
        """Validate and persist one REAL row. On error nothing changes."""
        fields = validate_ingest(payload)
        with self._lock:
            # two huge finite costs can sum to inf, which is not valid JSON
            if not math.isfinite(sum(r.cost_usd for r in self.runs)
                                 + fields["cost_usd"]):
                raise ValueError("cost_usd would overflow the total")
            used = {r.id for r in self.runs}
            run_id = f"run-real-{uuid.uuid4().hex[:12]}"
            while run_id in used:
                run_id = f"run-real-{uuid.uuid4().hex[:12]}"
            r = Run(id=run_id, source="real", **fields)
            self.runs.insert(0, r)
            try:
                self._save()
            except OSError:
                self.runs.remove(r)  # keep memory consistent with disk
                raise
            return r


STORE = Store()  # in-memory until main() swaps in the persistent store
AUTO_SYNC = None  # set by main() when the connector environment is present


def simulate_enabled():
    return os.environ.get("AGENTOPS_ENABLE_SIMULATE") == "1"


def render_page():
    if simulate_enabled():
        controls = ('<button onclick="run(false)">Simulate run</button>\n'
                    '<button onclick="run(true)">Simulate failure</button>')
    else:
        controls = ('<p class=note>Simulation endpoint disabled on this '
                    'deployment (local demo only).</p>')
    return PAGE.replace("<!--CONTROLS-->", controls)


PAGE = """<!doctype html><html lang=en><head><meta charset=utf-8>
<title>AgentOps Console</title><style>
body{font-family:system-ui;margin:2rem;background:#0b1020;color:#e8ecf8}
.card{display:inline-block;background:#161d38;border-radius:12px;padding:1rem 1.4rem;margin:.4rem}
.big{font-size:2rem;font-weight:700}.fail{color:#ff7a7a}.ok{color:#7affb0}
table{border-collapse:collapse;margin-top:1rem;width:100%}
td,th{padding:.4rem .8rem;border-bottom:1px solid #2a3358;text-align:left;vertical-align:top}
th{white-space:nowrap}td:last-child{word-break:break-word;min-width:12rem}
button{background:#5b6cff;color:#fff;border:0;border-radius:8px;padding:.6rem 1rem;cursor:pointer}
.badge{border-radius:6px;padding:.1rem .45rem;font-size:.75rem;font-weight:700}
.sim{background:#5a4a12;color:#ffd75e}.real{background:#123f24;color:#7affb0}
.note{color:#9aa6cc;font-size:.85rem}
</style></head><body>
<h1>AgentOps Console</h1>
<p>AI agent runs: logs, estimated cost, failure alerts. Built for Hack-mas 2026 on Fly.io.</p>
<p class=note><span class="badge sim">SIMULATED</span> seed/demo rows generated by this app.
<span class="badge real">REAL</span> rows ingested via a Sprites connector.
Cost is an estimate (tokens x $3 per 1M tokens, illustrative rate) — not provider billing.
GitHub Actions rows report no tokens, so they add $0; totals mix SIMULATED and REAL rows.</p>
<div id=cards></div>
<div id=alerts></div>
<!--CONTROLS-->
<table id=t></table>
<script>
const esc=v=>String(v).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function load(){
 const s=await(await fetch('/api/summary')).json();
 cards.innerHTML=[['Runs',s.runs],['Failure rate',(s.failure_rate*100).toFixed(1)+'%'],
  ['Est. cost*','$'+s.cost_usd],['Tokens',s.tokens.toLocaleString()],
  ['Data',s.data_sources.real+' real / '+s.data_sources.simulated+' simulated']]
  .map(x=>`<div class=card><div>${esc(x[0])}</div><div class=big>${esc(x[1])}</div></div>`).join('');
 document.getElementById('alerts').innerHTML=s.alerts.length?'<h2>Failure alerts (latest 5)</h2><ul>'+
  s.alerts.map(a=>`<li class=fail><span class="badge ${a.source==='real'?'real':'sim'}">${a.source==='real'?'REAL':'SIMULATED'}</span> ${esc(a.id)} ${esc(a.agent)}: ${esc(a.error)}</li>`).join('')+'</ul>':'';
 const runs=await(await fetch('/api/runs')).json();
 t.innerHTML='<tr><th>Run</th><th>Source</th><th>Agent</th><th>Status</th><th>Duration</th><th>Tokens</th><th>Est. cost*</th><th>Error</th></tr>'+
  runs.map(r=>{const real=r.source==='real';
   return `<tr><td>${esc(r.id)}</td>
   <td><span class="badge ${real?'real':'sim'}">${real?'REAL':'SIMULATED'}</span></td>
   <td>${esc(r.agent)}</td><td class=${r.status==='failed'?'fail':'ok'}>${esc(r.status)}</td>
   <td>${esc(r.duration_s)}s</td><td>${esc(r.tokens)}</td><td>$${esc(r.cost_usd)}</td>
   <td>${esc(r.error)}</td></tr>`;}).join('');
}
async function run(fail){await fetch('/api/run?fail='+(fail?1:0),{method:'POST'});load();}
load();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, ctype="application/json", status=200):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers(); self.wfile.write(data)

    def do_GET(self):
        if self.path == "/":
            self._send(render_page(), "text/html; charset=utf-8")
        elif self.path == "/api/summary":
            if AUTO_SYNC:
                AUTO_SYNC()  # the request that wakes the Sprite pulls news
            self._send(json.dumps(STORE.summary()))
        elif self.path == "/api/runs":
            self._send(json.dumps([asdict(r) for r in STORE.runs[:50]]))
        elif self.path == "/healthz":
            self._send(json.dumps({"ok": True}))
        else:
            self.send_response(404); self.end_headers()

    def _error(self, status, message):
        self._send(json.dumps({"error": message}), status=status)

    def _ingest(self):
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        # Read before replying, so that closing does not reset the client.
        body = b""
        if 0 <= length <= INGEST_DRAIN_MAX:
            self.connection.settimeout(INGEST_READ_TIMEOUT_S)
            try:
                body = self.rfile.read(length)
            except TimeoutError:
                self.close_connection = True
                return
        token = os.environ.get("AGENTOPS_INGEST_TOKEN", "")
        if not token:
            return self._error(403, "ingest disabled")
        given = self.headers.get("X-AgentOps-Ingest-Token", "")
        # bytes: compare_digest raises on non-ASCII str
        if not hmac.compare_digest(given.encode("latin-1", "replace"),
                                   token.encode()):
            return self._error(401, "invalid ingest token")
        if length > INGEST_MAX_BODY:
            return self._error(413, "body too large")
        if length < 0 or len(body) != length:
            return self._error(400, "missing or wrong Content-Length")
        try:
            r = STORE.ingest_real(json.loads(body.decode("utf-8")))
        except RecursionError:
            return self._error(400, "JSON nested too deeply")
        except ValueError as e:  # includes bad JSON and bad UTF-8
            return self._error(400, str(e))
        except OSError:
            return self._error(500, "could not persist state")
        self._send(json.dumps(asdict(r)))

    def do_POST(self):
        if self.path == "/api/ingest":
            self._ingest()
        elif self.path.startswith("/api/run"):
            if not simulate_enabled():
                self._send(json.dumps({
                    "error": "simulation disabled; set "
                             "AGENTOPS_ENABLE_SIMULATE=1 for local demo only"}),
                    status=403)
                return
            r = STORE.add_run(fail="fail=1" in self.path)
            self._send(json.dumps(asdict(r)))
        else:
            self.send_response(404); self.end_headers()

    def log_message(self, *a):
        pass


def main():
    global STORE, AUTO_SYNC
    state_path = os.environ.get("AGENTOPS_STATE_FILE",
                                "agentops-state.json")
    STORE = Store(state_path)
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    import agent  # here so the dashboard alone needs only this file
    AUTO_SYNC = agent.auto_sync(f"http://127.0.0.1:{port}")
    print(f"AgentOps Console listening on port {port} "
          f"({len(STORE.runs)} runs loaded)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
