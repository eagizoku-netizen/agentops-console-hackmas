#!/usr/bin/env python3
"""Personal agent: connector -> failure check -> AgentOps ingest.

Reads completed GitHub Actions runs through a Sprites connector gateway and
posts each new one to the dashboard's POST /api/ingest. The gateway holds the
credential, so this process sends no Authorization header. Stdlib only.

Environment:
  AGENTOPS_GATEWAY_URL       gateway prefix for the GitHub connector (required)
  AGENTOPS_GITHUB_REPO       owner/repo to watch (required)
  AGENTOPS_INGEST_TOKEN      same value the app was started with (required)
  AGENTOPS_APP_URL           default http://127.0.0.1:8080
  AGENTOPS_AGENT_STATE_FILE  ids already ingested; default
                             ./agentops-agent-state.json

GitHub reports no token usage for a workflow run, so tokens (and therefore the
estimated cost) are 0 for these rows.
"""
import argparse, json, os, sys, threading, time, urllib.request
from datetime import datetime

TIMEOUT_S = 15
FAILED = {"failure", "timed_out", "startup_failure"}


def _epoch(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def to_row(run):
    """Map one Actions run to (key, ingest row); None if it has no verdict."""
    conclusion = run.get("conclusion")
    if conclusion == "success":
        status, error = "ok", ""
    elif conclusion in FAILED:
        status = "failed"
        error = f"{conclusion}: run #{run.get('run_number', '?')}"
    else:  # in progress, cancelled, skipped, neutral, action_required
        return None
    started = _epoch(run.get("run_started_at") or run["created_at"])
    duration = min(max(_epoch(run["updated_at"]) - started, 0), 86400)
    name = str(run.get("name") or "").strip()[:64] or "workflow"
    key = f"{run['id']}:{run.get('run_attempt', 1)}"
    return key, {"agent": name, "status": status, "duration_s": duration,
                 "tokens": 0, "error": error[:500], "started": started}


def fetch_runs(gateway, repo):
    url = f"{gateway.rstrip('/')}/repos/{repo}/actions/runs?per_page=30"
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "agentops-console"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as res:
        runs = json.load(res).get("workflow_runs")
    if not isinstance(runs, list):
        raise ValueError("gateway response has no workflow_runs list")
    return runs


def post_row(app_url, token, row):
    req = urllib.request.Request(
        f"{app_url.rstrip('/')}/api/ingest", data=json.dumps(row).encode(),
        headers={"X-AgentOps-Ingest-Token": token}, method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as res:
        res.read()


def real_rows(app_url):
    """(agent, started) of REAL rows the app already holds (latest 50)."""
    with urllib.request.urlopen(f"{app_url.rstrip('/')}/api/runs",
                                timeout=TIMEOUT_S) as res:
        return {(r["agent"], r["started"]) for r in json.load(res)
                if r["source"] == "real"}


def _load_seen(path):
    # A corrupt file raises on purpose: starting over would duplicate rows.
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return list(json.load(f))


def _save_seen(path, seen):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(seen, f)
    os.replace(tmp, path)


def sync(gateway, repo, app_url, token, state_path):
    """One pass. Returns counts plus an alert line per newly failed run."""
    seen = _load_seen(state_path)
    known = set(seen)
    result = {"fetched": 0, "posted": 0, "malformed": 0, "alerts": []}
    runs = fetch_runs(gateway, repo)
    result["fetched"] = len(runs)
    new = []
    for run in runs:
        try:
            mapped = to_row(run)
        except (KeyError, TypeError, ValueError, AttributeError):
            result["malformed"] += 1
            continue
        if mapped and mapped[0] not in known:
            new.append(mapped)
    # A row stored by the app but not yet recorded here (lost reply, crash)
    # must not be posted twice.
    stored = real_rows(app_url) if new else set()
    # oldest first: the app puts the latest insert on top
    for key, row in sorted(new, key=lambda item: item[1]["started"]):
        if (row["agent"], row["started"]) not in stored:
            post_row(app_url, token, row)
            result["posted"] += 1
        seen.append(key)
        _save_seen(state_path, seen)
        if row["status"] == "failed":
            # printed at once, so a later error cannot swallow it
            line = f"ALERT {row['agent']}: {row['error']}"
            print(line, flush=True)
            result["alerts"].append(line)
    return result


def auto_sync(app_url, min_interval=60):
    """Callable for app.py: one sync per wake-up request, throttled.

    Returns None when the connector environment is not set.
    """
    env = os.environ
    gateway = env.get("AGENTOPS_GATEWAY_URL")
    repo = env.get("AGENTOPS_GITHUB_REPO")
    token = env.get("AGENTOPS_INGEST_TOKEN")
    if not (gateway and repo and token):
        return None
    state = env.get("AGENTOPS_AGENT_STATE_FILE", "agentops-agent-state.json")
    lock = threading.Lock()
    last = [0.0]

    def run():
        if time.time() - last[0] < min_interval or not lock.acquire(False):
            return
        try:
            last[0] = time.time()
            sync(gateway, repo, app_url, token, state)
        except (OSError, ValueError, AttributeError) as e:
            print(f"sync failed: {type(e).__name__}: {e}", file=sys.stderr,
                  flush=True)
        finally:
            lock.release()

    return run


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--every", type=int, default=0, metavar="SECONDS",
                    help="repeat; default is one pass and exit. A loop may "
                         "keep a Sprite awake and billing.")
    args = ap.parse_args(argv)
    env = os.environ
    missing = [k for k in ("AGENTOPS_GATEWAY_URL", "AGENTOPS_GITHUB_REPO",
                           "AGENTOPS_INGEST_TOKEN") if not env.get(k)]
    if missing:
        print(f"missing environment: {', '.join(missing)}", file=sys.stderr)
        return 2
    while True:
        code = 0
        try:
            r = sync(env["AGENTOPS_GATEWAY_URL"], env["AGENTOPS_GITHUB_REPO"],
                     env.get("AGENTOPS_APP_URL", "http://127.0.0.1:8080"),
                     env["AGENTOPS_INGEST_TOKEN"],
                     env.get("AGENTOPS_AGENT_STATE_FILE",
                             "agentops-agent-state.json"))
            print(f"synced: fetched={r['fetched']} posted={r['posted']} "
                  f"malformed={r['malformed']} new_failures={len(r['alerts'])}",
                  flush=True)
        except (OSError, ValueError, AttributeError) as e:
            print(f"sync failed: {type(e).__name__}: {e}", file=sys.stderr)
            code = 1
        if args.every <= 0:
            return code
        time.sleep(args.every)


if __name__ == "__main__":
    sys.exit(main())
