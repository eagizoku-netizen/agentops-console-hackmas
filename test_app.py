import contextlib, http.client, json, os, tempfile, threading
import urllib.error, urllib.request
from http.server import ThreadingHTTPServer
import app

def _server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]

def _post_run(port):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/run?fail=1",
                                 method="POST")
    return urllib.request.urlopen(req)

def test_summary():
    s = app.Store().summary()
    assert s["runs"] == 24
    assert 0 <= s["failure_rate"] <= 1
    assert s["cost_usd"] > 0 and s["tokens"] > 0
    # cost is a disclosed estimate; seed rows are all simulated
    assert "illustrative" in s["cost_basis"]
    assert s["data_sources"] == {"simulated": 24, "real": 0}

def test_add_run():
    st = app.Store()
    r = st.add_run(fail=True)
    assert r.status == "failed" and st.runs[0].id == r.id
    assert r.source == "simulated"

def test_persistence_survives_restart():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "state.json")
        st = app.Store(path)
        added = st.add_run(agent="persist-check", fail=True)
        assert os.path.exists(path)
        st2 = app.Store(path)  # simulated restart: reload from disk
        assert len(st2.runs) == 25
        assert st2.runs[0].id == added.id
        assert st2.runs[0].agent == "persist-check"
        assert st2.summary()["data_sources"]["simulated"] == 25

def test_page_escapes_and_labels():
    page = app.render_page()
    assert "const esc=" in page and "esc(r.agent)" in page
    assert "esc(r.error)" in page and "esc(r.id)" in page
    assert "SIMULATED" in page and "REAL" in page
    assert "not provider billing" in page

def test_http_endpoints():
    srv, port = _server()
    try:
        page = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
        assert "AgentOps Console" in page
        summary = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/summary"))
        assert summary["runs"] >= 24
        health = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz"))
        assert health["ok"] is True
    finally:
        srv.shutdown()

def test_post_run_disabled_by_default():
    os.environ.pop("AGENTOPS_ENABLE_SIMULATE", None)
    srv, port = _server()
    try:
        try:
            _post_run(port)
            raise AssertionError("POST /api/run must be 403 by default")
        except urllib.error.HTTPError as e:
            assert e.code == 403
        page = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
        assert "Simulation endpoint disabled" in page
    finally:
        srv.shutdown()

def test_post_run_enabled_for_local_demo():
    os.environ["AGENTOPS_ENABLE_SIMULATE"] = "1"
    srv, port = _server()
    try:
        run = json.load(_post_run(port))
        assert run["status"] == "failed" and run["source"] == "simulated"
    finally:
        srv.shutdown()
        os.environ.pop("AGENTOPS_ENABLE_SIMULATE", None)

DUMMY_TOKEN = "dummy-test-token"
ROW = {"agent": "test-dummy", "status": "ok", "duration_s": 1.5, "tokens": 1000}

@contextlib.contextmanager
def _ingest_server(token=DUMMY_TOKEN):
    old_store = app.STORE
    old_token = os.environ.pop("AGENTOPS_INGEST_TOKEN", None)
    if token is not None:
        os.environ["AGENTOPS_INGEST_TOKEN"] = token
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "state.json")
        app.STORE = app.Store(path)
        srv, port = _server()
        try:
            yield port, path
        finally:
            srv.shutdown()
            srv.server_close()
            app.STORE = old_store
            os.environ.pop("AGENTOPS_INGEST_TOKEN", None)
            if old_token is not None:
                os.environ["AGENTOPS_INGEST_TOKEN"] = old_token

def _ingest(port, body, token=DUMMY_TOKEN):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    headers = {} if token is None else {"X-AgentOps-Ingest-Token": token}
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/ingest",
                                 data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            return res.status, json.load(res)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)

def _bytes_of(path):
    with open(path, "rb") as f:
        return f.read()

def test_ingest_disabled_by_default():
    for unset in (None, ""):
        with _ingest_server(token=unset) as (port, path):
            before = _bytes_of(path)
            assert _ingest(port, ROW)[0] == 403
            assert _ingest(port, ROW, token="")[0] == 403
            assert _bytes_of(path) == before and len(app.STORE.runs) == 24

def test_ingest_wrong_token():
    with _ingest_server() as (port, path):
        before = _bytes_of(path)
        for bad in (None, "", "wrong", DUMMY_TOKEN + "x", "caf\u00e9"):
            assert _ingest(port, ROW, token=bad)[0] == 401, bad
        assert _bytes_of(path) == before and len(app.STORE.runs) == 24

def test_ingest_real_row_persists():
    with _ingest_server() as (port, path):
        status, run = _ingest(port, ROW)
        assert status == 200 and run["source"] == "real"
        assert run["id"].startswith("run-real-") and run["cost_usd"] == 0.003
        assert run["started"] > 0 and run["error"] == ""
        full = dict(ROW, status="failed", error="boom", cost_usd=0.5,
                    started=1000)
        status, second = _ingest(port, full)
        assert status == 200 and second["id"] != run["id"]
        assert second["cost_usd"] == 0.5 and second["started"] == 1000
        s = json.load(urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/summary"))
        assert s["data_sources"] == {"simulated": 24, "real": 2}
        reloaded = app.Store(path)
        assert [r.id for r in reloaded.runs[:2]] == [second["id"], run["id"]]
        assert reloaded.summary()["data_sources"]["real"] == 2

def test_ingest_invalid_payloads_change_nothing():
    bad = [dict(ROW, source="real"), dict(ROW, id="x"), dict(ROW, extra=1),
           dict(ROW, tokens=True), dict(ROW, tokens=1.0), dict(ROW, tokens=-1),
           dict(ROW, tokens=10_000_001), dict(ROW, status="running"),
           dict(ROW, agent=""), dict(ROW, agent="  "),
           dict(ROW, agent="a" * 65), dict(ROW, agent=1),
           dict(ROW, duration_s=-1), dict(ROW, duration_s=86401),
           dict(ROW, duration_s=float("nan")), dict(ROW, duration_s=True),
           dict(ROW, error="e" * 501), dict(ROW, error=None),
           dict(ROW, cost_usd=-0.1), dict(ROW, cost_usd=float("inf")),
           dict(ROW, cost_usd=10 ** 400), dict(ROW, started=0),
           dict(ROW, started="now"),
           {k: v for k, v in ROW.items() if k != "tokens"},
           [ROW], "text", b"null", b"", b"{not json", b"\xff\xfe",
           b"[" * 10000]
    with _ingest_server() as (port, path):
        before = _bytes_of(path)
        for body in bad:
            status, _ = _ingest(port, body)
            assert status == 400, (status, str(body)[:80])
        assert _ingest(port, b" " * (app.INGEST_MAX_BODY + 1))[0] == 413
        assert _bytes_of(path) == before and len(app.STORE.runs) == 24

def test_ingest_size_limit_and_length_header():
    with _ingest_server() as (port, path):
        for length, want in ((str(10 ** 9), 413), ("-1", 400), ("abc", 400),
                             (None, 400)):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.putrequest("POST", "/api/ingest")
            conn.putheader("X-AgentOps-Ingest-Token", DUMMY_TOKEN)
            if length is not None:
                conn.putheader("Content-Length", length)
            conn.endheaders()
            assert conn.getresponse().status == want, length
            conn.close()
        assert len(app.STORE.runs) == 24
        exact = json.dumps(ROW).encode().ljust(app.INGEST_MAX_BODY)
        assert _ingest(port, exact)[0] == 200

def test_ingest_cost_total_overflow_rejected():
    st = app.Store()
    st.ingest_real(dict(ROW, cost_usd=1e308))
    try:
        st.ingest_real(dict(ROW, cost_usd=1e308))
        raise AssertionError("overflowing total must be rejected")
    except ValueError:
        pass
    assert len(st.runs) == 25

def test_ingest_concurrent_and_save_failure():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "state.json")
        st = app.Store(path)
        threads = [threading.Thread(target=st.ingest_real, args=(ROW,))
                   for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len({r.id for r in st.runs}) == 44
        assert app.Store(path).summary()["data_sources"]["real"] == 20
        st.state_path = os.path.join(d, "missing-dir", "state.json")
        try:
            st.ingest_real(ROW)
            raise AssertionError("save failure must raise")
        except OSError:
            pass
        assert len(st.runs) == 44
