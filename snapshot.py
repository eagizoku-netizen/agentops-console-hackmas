#!/usr/bin/env python3
"""Save the dashboard as one self-contained HTML file (no script, no server).

usage: python3 snapshot.py [--url http://127.0.0.1:8080] [--out snapshot.html]
"""
import argparse, html, json, sys, time, urllib.request
import app


def render(summary, runs, taken):
    def esc(v):
        return html.escape(str(v))

    def badge(source):
        cls, label = (("real", "REAL") if source == "real"
                      else ("sim", "SIMULATED"))
        return f'<span class="badge {cls}">{label}</span>'

    head = app.PAGE.split("<div id=alerts>")[0]
    src = summary["data_sources"]
    cards = [("Runs", summary["runs"]),
             ("Failure rate", f"{summary['failure_rate'] * 100:.1f}%"),
             ("Est. cost*", f"${summary['cost_usd']}"),
             ("Tokens", f"{summary['tokens']:,}"),
             ("Data", f"{src['real']} real / {src['simulated']} simulated")]
    out = [head, f"<p class=note>Static snapshot taken {esc(taken)}. "
           "It does not update.</p>\n"]
    out += [f"<div class=card><div>{esc(k)}</div><div class=big>{esc(v)}"
            "</div></div>" for k, v in cards]
    if summary["alerts"]:
        out.append("<h2>Failure alerts (latest 5)</h2><ul>")
        out += [f"<li class=fail>{badge(a['source'])} {esc(a['id'])} "
                f"{esc(a['agent'])}: {esc(a['error'])}</li>"
                for a in summary["alerts"]]
        out.append("</ul>")
    out.append("<table><tr><th>Run</th><th>Source</th><th>Agent</th>"
               "<th>Status</th><th>Duration</th><th>Tokens</th>"
               "<th>Est. cost*</th><th>Error</th></tr>")
    for r in runs:
        cls = "fail" if r["status"] == "failed" else "ok"
        out.append(
            f"<tr><td>{esc(r['id'])}</td><td>{badge(r['source'])}</td>"
            f"<td>{esc(r['agent'])}</td><td class={cls}>{esc(r['status'])}</td>"
            f"<td>{esc(r['duration_s'])}s</td><td>{esc(r['tokens'])}</td>"
            f"<td>${esc(r['cost_usd'])}</td><td>{esc(r['error'])}</td></tr>")
    out.append("</table></body></html>\n")
    return "".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8080")
    ap.add_argument("--out", default="snapshot.html")
    args = ap.parse_args(argv)

    def get(path):
        with urllib.request.urlopen(args.url.rstrip("/") + path,
                                    timeout=15) as res:
            return json.load(res)

    summary, runs = get("/api/summary"), get("/api/runs")
    taken = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(render(summary, runs, taken))
    print(f"wrote {args.out}: {len(runs)} rows, "
          f"{summary['data_sources']['real']} real")
    return 0


if __name__ == "__main__":
    sys.exit(main())
