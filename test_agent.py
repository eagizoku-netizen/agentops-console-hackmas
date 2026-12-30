import contextlib, json, os, tempfile, threading, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import agent, app, snapshot
from test_app import DUMMY_TOKEN, _ingest_server


def _run(i, conclusion, start="2026-12-27T00:00:00Z", **extra):
    return dict({"id": i, "name": "ci", "run_number": i, "run_attempt": 1,
                 "conclusion": conclusion, "run_started_at": start,
                 "updated_at": "2026-12-27T00:01:00Z"}, **extra)


@contextlib.contextmanager
def _gateway(runs, status=200):
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            data = json.dumps({"workflow_runs": runs}).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/gw", seen
    finally:
        srv.shutdown()
        srv.server_close()


def test_agent_mapping():
    key, row = agent.to_row(_run(7, "timed_out"))
    assert key == "7:1" and row["status"] == "failed"
    assert row["duration_s"] == 60 and row["tokens"] == 0
    assert app.validate_ingest(row)["cost_usd"] == 0
    for conclusion in (None, "cancelled", "skipped", "neutral"):
        assert agent.to_row(_run(1, conclusion)) is None


def test_agent_sync_posts_once_and_alerts():
    runs = [_run(2, "failure", "2026-12-27T00:00:30Z"), _run(1, "success"),
            _run(3, None), {"conclusion": "success"}]
    with _ingest_server() as (port, path), _gateway(runs) as (gw, seen):
        state = os.path.join(os.path.dirname(path), "seen.json")
        url = f"http://127.0.0.1:{port}"
        first = agent.sync(gw, "o/r", url, DUMMY_TOKEN, state)
        assert first["posted"] == 2 and first["malformed"] == 1
        assert first["alerts"] == ["ALERT ci: failure: run #2"]
        assert seen[0] == ("/gw/repos/o/r/actions/runs?per_page=30", None)
        assert app.STORE.runs[0].status == "failed"  # newest on top
        second = agent.sync(gw, "o/r", url, DUMMY_TOKEN, state)
        assert second["posted"] == 0 and second["alerts"] == []
        assert app.STORE.summary()["data_sources"]["real"] == 2


def test_agent_errors_change_nothing():
    with _ingest_server() as (port, path), tempfile.TemporaryDirectory() as d:
        env = {"AGENTOPS_GITHUB_REPO": "o/r", "AGENTOPS_INGEST_TOKEN": DUMMY_TOKEN,
               "AGENTOPS_APP_URL": f"http://127.0.0.1:{port}/nope",
               "AGENTOPS_AGENT_STATE_FILE": os.path.join(d, "seen.json")}
        old = dict(os.environ)
        try:
            for status in (403, 200):  # gateway refuses, then app refuses
                with _gateway([_run(1, "success")], status) as (gw, _):
                    os.environ.update(env, AGENTOPS_GATEWAY_URL=gw)
                    assert agent.main([]) == 1
            os.environ.pop("AGENTOPS_GATEWAY_URL")
            assert agent.main([]) == 2
        finally:
            os.environ.clear()
            os.environ.update(old)
        assert not os.path.exists(env["AGENTOPS_AGENT_STATE_FILE"])
        assert app.STORE.summary()["data_sources"]["real"] == 0


def test_agent_does_not_repost_stored_rows():
    with _ingest_server() as (port, path), _gateway([_run(1, "failure")]) as (gw, _):
        url = f"http://127.0.0.1:{port}"
        d = os.path.dirname(path)
        agent.sync(gw, "o/r", url, DUMMY_TOKEN, os.path.join(d, "a.json"))
        # same as a lost reply: stored by the app, unknown to the agent
        again = agent.sync(gw, "o/r", url, DUMMY_TOKEN, os.path.join(d, "b.json"))
        assert again["posted"] == 0 and len(again["alerts"]) == 1
        assert app.STORE.summary()["data_sources"]["real"] == 1


def test_wake_request_syncs_without_a_human_step():
    old = dict(os.environ)
    with _ingest_server() as (port, path), _gateway([_run(1, "success")]) as (gw, seen):
        try:
            assert agent.auto_sync("unused") is None
            os.environ.update(
                AGENTOPS_GATEWAY_URL=gw, AGENTOPS_GITHUB_REPO="o/r",
                AGENTOPS_AGENT_STATE_FILE=os.path.join(os.path.dirname(path), "s.json"))
            app.AUTO_SYNC = agent.auto_sync(f"http://127.0.0.1:{port}")
            for _ in range(2):
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/summary", timeout=10) as res:
                    s = json.load(res)
                assert s["data_sources"]["real"] == 1
            assert len(seen) == 1  # throttled
        finally:
            app.AUTO_SYNC = None
            os.environ.clear()
            os.environ.update(old)


def test_snapshot_is_static_and_escaped():
    store = app.Store()
    store.ingest_real({"agent": "<script>x</script>", "status": "failed",
                       "duration_s": 1, "tokens": 0, "error": "a & b"})
    from dataclasses import asdict
    page = snapshot.render(store.summary(),
                           [asdict(r) for r in store.runs], "now")
    assert "<script" not in page and "&lt;script&gt;" in page
    assert "a &amp; b" in page and ">REAL<" in page
    assert "1 real / 24 simulated" in page and "not provider billing" in page
