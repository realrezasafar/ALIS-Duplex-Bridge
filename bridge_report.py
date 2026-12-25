"""Private, read-only HTML snapshots of an ALIS Duplex Bridge queue.

Attribution: ALIS | Reza Safarzadeh Fallahhesar | https://helloalis.com
No scripts, credentials, outbound requests, goals or peer replies are needed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from pathlib import Path
import os
import sqlite3
import time


STATES = ("queued", "running", "retry_wait", "completed", "stopped",
          "cancelled", "failed", "unknown")
ATTEMPT_STATES = ("inflight", "succeeded", "rejected", "failed", "unknown")
PROVIDERS = ("openai", "anthropic")
MODES = ("mock", "api")

STYLE = """
:root{color-scheme:dark;--bg:#08121e;--panel:#111f2e;--border:#34485b;--text:#f4f7fa;--muted:#b9c8d6;--blue:#83c9ff;--green:#a0e8bd;--amber:#ffd594;--red:#ffb2b8}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,Segoe UI,sans-serif;line-height:1.5}
main{max-width:1120px;margin:auto;padding:1.6rem}h1{font-size:clamp(1.7rem,3.5vw,2.8rem);line-height:1.1;margin:.45rem 0}.eyebrow{font-size:.78rem;letter-spacing:.15em;font-weight:800;color:var(--blue);text-transform:uppercase}
p{margin:.6rem 0;color:var(--muted)}h2{font-size:1.22rem;margin:1.35rem 0 .6rem}h3{font-size:1rem;margin:.4rem 0}strong{color:var(--text)}
header{border-bottom:1px solid var(--border);padding-bottom:1.15rem}.stamp{font-size:.86rem}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:.7rem;margin-top:1.1rem}
.card,.panel,.job{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:1rem}.card span{display:block;color:var(--muted);font-size:.82rem}.card b{font-size:1.9rem}
.pill{display:inline-block;padding:.15rem .5rem;margin:.15rem;border:1px solid var(--border);border-radius:99px;font-size:.79rem;font-weight:650;color:var(--blue)}
.good{color:var(--green)}.warn{color:var(--amber)}.risk{color:var(--red)}
.alert{border-left:4px solid var(--amber);background:#23283a;border-radius:4px;padding:.6rem .85rem;margin-top:.9rem}.alert p{color:var(--text)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:.75rem}.state-list{display:grid;grid-template-columns:repeat(auto-fit,minmax(115px,1fr));gap:.4rem}.state-list span{font-size:.86rem}
.job{margin:.65rem 0;padding:1rem;overflow:hidden}.job-header{display:flex;align-items:baseline;justify-content:space-between;gap:.5rem;flex-wrap:wrap}.job-header code{overflow-wrap:anywhere;color:var(--muted);font-size:.8rem}.meta{font-size:.84rem}
.table-wrap{overflow:auto;border:1px solid var(--border);border-radius:8px;margin-top:.75rem}table{width:100%;border-collapse:collapse;text-align:left;font-size:.84rem}th,td{padding:.45rem .63rem;border-bottom:1px solid var(--border);white-space:nowrap}th{color:var(--muted);background:#18283a}tbody tr:last-child td{border:0}caption{text-align:left;padding:.7rem;font-weight:650}.empty{color:var(--muted);font-style:italic}
footer{border-top:1px solid var(--border);margin-top:1.7rem;padding-top:.8rem;font-size:.8rem;color:var(--muted)}
@media(max-width:600px){main{padding:1rem}.card,.panel,.job{padding:.8rem}.card b{font-size:1.5rem}}
@media print{:root{color-scheme:light;--bg:white;--panel:white;--border:#bbb;--text:#151515;--muted:#333;--blue:#004c83;--green:#176135;--amber:#734800;--red:#8a2330}.alert{background:white}th{background:#eee}body{background:white}.job{break-inside:avoid}}
"""


def read_snapshot(db_path: str | Path, max_jobs: int = 25, now: float | None = None):
    """Read a transactionally consistent snapshot; never run recovery or change queue state."""
    if type(max_jobs) is not int or not 1 <= max_jobs <= 100:
        raise ValueError("max_jobs must be an integer in [1, 100]")
    db_file = Path(db_path).resolve(strict=True)
    if not db_file.is_file():
        raise ValueError("database must be an existing file")
    now = time.time() if now is None else now
    # Never use Store here: its initializer and recovery mutate queue state.
    db = sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True, timeout=5,
                         isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        counts = {row["state"]: row["n"] for row in db.execute(
            "SELECT state, count(*) AS n FROM jobs GROUP BY state")}
        totals = dict(db.execute(
            "SELECT count(*) AS jobs, coalesce(sum(turn),0) AS turns,"
            " coalesce(sum(requests),0) AS attempts FROM jobs").fetchone())
        flagged = db.execute(
            "SELECT count(*) FROM attempts WHERE state='inflight' AND lease_until<=?", (now,)
        ).fetchone()[0]
        grouped = [dict(row) for row in db.execute(
            "SELECT j.mode, a.provider, count(*) AS attempts,"
            " sum(CASE WHEN a.state='succeeded' THEN 1 ELSE 0 END) AS succeeded,"
            " coalesce(sum(CASE WHEN a.state='succeeded' THEN a.input_tokens ELSE 0 END),0) AS input_tokens,"
            " coalesce(sum(CASE WHEN a.state='succeeded' THEN a.output_tokens ELSE 0 END),0) AS output_tokens,"
            " sum(CASE WHEN a.state='unknown' THEN 1 ELSE 0 END) AS unknown"
            " FROM attempts a JOIN jobs j ON a.job_id=j.id GROUP BY j.mode,a.provider"
            " ORDER BY j.mode,a.provider")]
        jobs = [dict(row) for row in db.execute(
            "SELECT id,mode,state,start_provider,turn,requests,proxy_used,"
            "cancel_requested,deadline,created FROM jobs ORDER BY created DESC,id LIMIT ?",
            (max_jobs,))]
        for job in jobs:
            # Explicit allowlist of columns: no text, client key, model IDs, provider response
            # ID, request digest, or error body enter the report.
            job["attempts"] = [dict(a) for a in db.execute(
                "SELECT ordinal,turn,provider,state,created,finished,lease_until,"
                "input_tokens,output_tokens FROM attempts WHERE job_id=? ORDER BY ordinal LIMIT 200",
                (job["id"],))]
        db.execute("COMMIT")
        return {"captured": now, "counts": counts, "totals": totals, "expired": flagged,
                "providers": grouped, "jobs": jobs, "max_jobs": max_jobs}
    finally:
        db.close()


def stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def count(n):
    return f"{n:,}" if type(n) is int else "—"


def label(value, allowed):
    # Values are nominal enums, never free-form source content.
    return escape(value if value in allowed else "unrecognized")


def pill(state, allowed=STATES):
    tone = ("good" if state in ("completed", "succeeded") else
            "risk" if state in ("unknown", "failed") else
            "warn" if state in ("retry_wait", "stopped", "rejected", "cancelled") else "")
    return f'<span class="pill {tone}">{label(state, allowed).replace("_", " ")}</span>'


def render_snapshot(data):
    totals, counts = data["totals"], data["counts"]
    active = sum(counts.get(s, 0) for s in ("queued", "running", "retry_wait"))
    review = counts.get("unknown", 0) + counts.get("failed", 0)
    c = ['<!doctype html><html lang="en"><head><meta charset="utf-8">',
         '<meta name="viewport" content="width=device-width,initial-scale=1">',
         '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'">',
         '<title>ALIS Duplex Bridge · Queue snapshot</title><style>', STYLE,
         '</style></head><body><main><header><div class="eyebrow">ALIS · Offline operations view</div>',
         '<h1>Duplex Bridge / Queue snapshot</h1>',
         '<p>Local, point-in-time metadata. No model calls, credentials, prompts or replies.</p>',
         f'<p class="stamp">Captured <strong>{stamp(data["captured"])}</strong> · '
         'Regenerate to refresh · No live actions or recovery</p></header>',
         '<section aria-label="Summary" class="cards">']
    for value, name in ((totals["jobs"], "All jobs"), (active, "Recorded active"),
                        (totals["turns"], "Committed replies"), (totals["attempts"], "All attempts"),
                        (counts.get("completed", 0), "Completed jobs"), (review, "Failed / unknown")):
        c.append(f'<div class="card"><span>{name}</span><b>{count(value)}</b></div>')
    c.append('</section>')
    if data["expired"] or counts.get("unknown", 0):
        c.append('<aside class="alert" aria-label="Operational warning"><p><strong>Human review needed.</strong> ')
        c.append(f'{count(data["expired"])} expired in-flight attempt(s); '
                 f'{count(counts.get("unknown", 0))} job(s) already unknown. '
                 'A missing receipt is not proof the provider did nothing. '
                 'Inspect before any deliberate replay; this report does not recover the queue.</p></aside>')
    c += ['<h2>Queue health</h2><div class="panel state-list">']
    for state in STATES:
        c.append(f'<span>{pill(state)} <strong>{count(counts.get(state, 0))}</strong></span>')
    other = totals["jobs"] - sum(counts.get(s, 0) for s in STATES)
    if other:
        c.append(f'<span>Unrecognized <strong>{count(other)}</strong></span>')
    c += ['</div><h2>Provider activity</h2><p>Usage from committed, successful attempt records. '
          'Mock values are synthetic; API counts are reported usage, not a bill. Unknown attempts may have charges.</p>',
          '<section class="grid" aria-label="Provider activity">']
    if not data["providers"]:
        c.append('<div class="panel empty">No provider attempts yet.</div>')
    for p in data["providers"]:
        c.append(f'<article class="panel"><div class="eyebrow">{label(p["mode"], MODES)}</div>'
                 f'<h3>{label(p["provider"], PROVIDERS)}</h3>'
                 f'<p><strong>{count(p["succeeded"])}</strong> successful / '
                 f'{count(p["attempts"])} attempts · {count(p["unknown"])} unknown</p>'
                 f'<p>Input tokens: <strong>{count(p["input_tokens"])}</strong><br>'
                 f'Output tokens: <strong>{count(p["output_tokens"])}</strong></p></article>')
    c += ['</section><h2>Recent jobs and handoffs</h2>',
          f'<p>Showing {count(len(data["jobs"]))} newest of {count(totals["jobs"])} jobs. '
          'The queue and provider totals above cover the entire database.</p>']
    for job in data["jobs"]:
        c.append('<article class="job"><div class="job-header">'
                 f'<h3>{pill(job["state"])} {pill(job["mode"], MODES)}</h3>'
                 f'<code>{escape(job["id"])}</code></div>'
                 f'<p class="meta">Started with <strong>{label(job["start_provider"], PROVIDERS)}</strong> · '
                 f'{count(job["turn"])} committed replies · {count(job["requests"])} attempts · '
                 f'{count(job["proxy_used"])} reserved token proxy units (not cost)</p>'
                 f'<p class="meta">Created {stamp(job["created"])} · Deadline {stamp(job["deadline"])}'
                 + (' · Cancellation requested' if job["cancel_requested"] else '') + '</p>')
        if not job["attempts"]:
            c.append('<p class="empty">No attempts recorded.</p>')
        else:
            c.append('<div class="table-wrap"><table><caption>Attempt timeline</caption><thead><tr>'
                     '<th scope="col">Attempt</th><th scope="col">Turn</th><th scope="col">Provider</th>'
                     '<th scope="col">State</th><th scope="col">Elapsed</th><th scope="col">Input</th>'
                     '<th scope="col">Output</th></tr></thead><tbody>')
            for a in job["attempts"]:
                elapsed = ("—" if a["finished"] is None else
                           f'{max(0.0, a["finished"] - a["created"]):.2f} s')
                stale = a["state"] == "inflight" and a["lease_until"] <= data["captured"]
                status = pill(a["state"], ATTEMPT_STATES)
                if stale:
                    status += ' <span class="warn">lease expired</span>'
                c.append(f'<tr><td>{count(a["ordinal"])}</td><td>{count(a["turn"] + 1)}</td>'
                         f'<td>{label(a["provider"], PROVIDERS)}</td><td>{status}</td>'
                         f'<td>{elapsed}</td><td>{count(a["input_tokens"])}</td>'
                         f'<td>{count(a["output_tokens"])}</td></tr>')
            c.append('</tbody></table></div>')
        c.append('</article>')
    if not data["jobs"]:
        c.append('<p class="empty">The queue is empty. Submit a job or try the offline demo.</p>')
    c += ['<footer>ALIS · Reza Safarzadeh Fallahhesar · helloalis.com<br>'
          'Metadata only, but job identifiers, timing and usage may still be sensitive. '
          'Keep this file private. This snapshot is not proof of model quality, exact billing, or continuous uptime.'
          '</footer></main></body></html>']
    return ''.join(c)


def write_report(db_path, output, max_jobs=25):
    """Create a private new report; refuse existing output rather than overwriting it."""
    document = render_snapshot(read_snapshot(db_path, max_jobs))
    path = Path(output)
    # Exclusive creation rejects existing files (including symlinks) and avoids data loss.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(document)
    return path
