"""Render an analysis result as text, JSON or a self-contained HTML page."""

from __future__ import annotations

import html
import json


def render_json(result: dict) -> str:
    return json.dumps(result, indent=2, default=str)


def _human(size) -> str:
    if size is None:
        return "-"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return str(size)


def _seconds(value) -> str:
    return "-" if value is None else f"{value}s"


def render_text(result: dict) -> str:
    out: list[str] = []
    inp, summary = result["input"], result["summary"]
    out.append("Aurora PostgreSQL OOM log forensics")
    out.append("=" * 72)
    out.append(f"Instance/stream : {inp.get('instance') or '(not in logs - pass --instance)'}")
    out.append(f"Sources         : {len(inp['sources'])} file(s), {inp['records']} log records")
    out.append(f"Window          : {inp.get('first_timestamp')} -> {inp.get('last_timestamp')} ({inp.get('span_minutes')} min)")
    if inp.get("postgres_versions"):
        out.append(f"Engine versions : {', '.join(inp['postgres_versions'])}")
    out.append(f"Result          : {summary['headline']}")
    out.append("")
    for incident in result["incidents"]:
        out.append("-" * 72)
        out.append(f"Incident #{incident['id']}  [{incident['severity'].upper()} / confidence {incident['confidence']}]  {incident['kind_label']}")
        out.append(f"  {incident['headline']}")
        victim = incident["victim"]
        out.append("  Victim")
        out.append(f"    PID {victim.get('pid')} {victim.get('process_type') or ''}  user={victim.get('user') or '?'} db={victim.get('database') or '?'} client={victim.get('client') or '?'}"
                   + (f"  leader PID {victim['leader_pid']}" if victim.get("leader_pid") else ""))
        phase = victim.get("phase_at_death") or {}
        out.append(f"    Phase at death : {phase.get('phase')} (confidence {phase.get('confidence')})"
                   + (f", {phase.get('seconds_from_last_activity')}s after last logged activity" if phase.get("seconds_from_last_activity") is not None else ""))
        if phase.get("reasoning"):
            out.append(f"      {phase['reasoning']}")
        for step in phase.get("recent_phases", []):
            out.append(f"      {step['at']}  {step['phase']:<9} {('%.1f ms' % step['ms']) if step.get('ms') is not None else '(start)':>12}  {step['query']}")
        if victim.get("statement"):
            out.append(f"    Statement ({victim['statement_source']}):")
            out.append(f"      {victim['statement'][:1200]}")
        if victim.get("request_size_bytes"):
            out.append(f"    Failed allocation: {_human(victim['request_size_bytes'])} in {victim.get('allocation_context') or 'unknown context'}")
        memory = incident.get("memory")
        if memory:
            out.append(f"  Memory dump ({memory['context_lines']} contexts, grand total {_human(memory['grand_total_bytes'])}) - dominant: {memory['dominant_category']}")
            out.append(f"    {memory['dominant_meaning']}")
            for ctx in memory["top_contexts"]:
                idents = f"  e.g. {ctx['idents'][0]}" if ctx.get("idents") else ""
                out.append(f"    {ctx['share_pct']:>5}%  {_human(ctx['total']):>10}  {ctx['name']} x{ctx['count']} [{ctx['category']}]{idents}")
        blast = incident["blast_radius"]
        out.append("  Blast radius")
        out.append(f"    engine restart={blast['postmaster_reinitialized']}  sessions terminated={blast['collateral_terminations']}  rejected during recovery={blast['connection_attempts_rejected_in_recovery']}"
                   f"  redo={_seconds(blast.get('crash_recovery_seconds'))}  ready after={_seconds(blast.get('seconds_until_ready'))}")
        pressure = incident["pressure"]
        out.append(f"  Pressure in the {pressure['lookback_minutes']} min before")
        out.append(f"    backends={pressure['distinct_backend_pids_before_incident']}  connections authorised={pressure['connections_authorized']}  rejected={pressure['too_many_connections_rejections']}"
                   f"  temp files={pressure['temp_files']} ({_human(pressure['temp_bytes'])})  autovacuum={pressure['autovacuum_runs']}  prior OOM errors={pressure['prior_out_of_memory_errors']}")
        if pressure["slowest_bind_steps"]:
            out.append("    Slowest bind (planning) steps:")
            for step in pressure["slowest_bind_steps"]:
                out.append(f"      {step['ms']:>10.1f} ms  PID {step['pid']}  {step['query']}")
        if pressure["slowest_steps"]:
            out.append("    Slowest steps overall:")
            for step in pressure["slowest_steps"][:5]:
                out.append(f"      {step['ms']:>10.1f} ms  {step['phase']:<9} PID {step['pid']}  {step['query']}")
        if pressure["top_temp_files"]:
            out.append("    Largest temp files:")
            for temp in pressure["top_temp_files"][:3]:
                out.append(f"      {_human(temp['size']):>10}  PID {temp['pid']}  {temp['query']}")
        out.append("  Probable causes (ranked)")
        for cause in incident["causes"]:
            out.append(f"    {cause['rank']}. [{cause['confidence']}] {cause['label']}")
            out.append(f"       {cause['evidence']}")
        out.append("  Recommendations")
        for rec in incident["recommendations"]:
            out.append(f"    {rec['priority']} {rec['title']}")
            out.append(f"       {rec['detail']}")
        out.append("  Evidence lines")
        for primary in incident["primaries"][:8]:
            out.append(f"    {primary['at']}  {primary['where']}  {primary['level']}: {primary['message']}")
            if primary.get("detail"):
                out.append(f"      DETAIL: {primary['detail']}")
        out.append("")
    if result.get("notes"):
        out.append("Notes")
        for note in result["notes"]:
            out.append(f"  - {note}")
    return "\n".join(out) + "\n"


_CSS = """
body{font-family:Segoe UI,Helvetica,Arial,sans-serif;margin:0;background:#f5f6f8;color:#1f2933}
header{background:#232f3e;color:#fff;padding:18px 28px}header h1{margin:0;font-size:20px}header p{margin:4px 0 0;color:#cfd8e3;font-size:13px}
main{padding:20px 28px;max-width:1280px}
.card{background:#fff;border:1px solid #e0e4ea;border-radius:8px;padding:16px 20px;margin-bottom:18px;box-shadow:0 1px 2px rgba(0,0,0,.04)}
.badge{display:inline-block;padding:2px 9px;border-radius:12px;font-size:12px;font-weight:600;margin-right:6px;color:#fff}
.critical{background:#b42318}.high{background:#d9480f}.medium{background:#b7791f}.low{background:#2f6f4e}.none{background:#5b6770}
.kv{display:grid;grid-template-columns:190px 1fr;gap:4px 12px;font-size:14px}.kv dt{color:#5b6770}.kv dd{margin:0}
table{border-collapse:collapse;width:100%;font-size:13px;margin-top:8px}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid #eef1f5;vertical-align:top}th{background:#f0f3f7}
pre{background:#0f172a;color:#e2e8f0;padding:10px 12px;border-radius:6px;overflow:auto;font-size:12px;white-space:pre-wrap}
h2{font-size:17px;margin:0 0 10px}h3{font-size:14px;margin:16px 0 6px;color:#374151;text-transform:uppercase;letter-spacing:.04em}
.cause{border-left:4px solid #232f3e;padding:6px 12px;margin:6px 0;background:#f8fafc}.rec{border-left:4px solid #0b7285;padding:6px 12px;margin:6px 0;background:#f3fbfc}
.p1{border-left-color:#b42318}.p2{border-left-color:#d9480f}.p3{border-left-color:#5b6770}
.muted{color:#5b6770;font-size:13px}.phase{font-weight:600}
td{word-break:break-word}
@media (max-width:700px){.kv{grid-template-columns:1fr}.kv dt{margin-top:6px;font-size:12px;text-transform:uppercase}main{padding:12px}}
"""


def _e(value) -> str:
    return html.escape("" if value is None else str(value))


def render_html(result: dict) -> str:
    inp, summary = result["input"], result["summary"]
    parts = [f"<!doctype html><html><head><meta charset='utf-8'><title>Aurora PostgreSQL OOM forensics</title><style>{_CSS}</style></head><body>"]
    parts.append(f"<header><h1>Aurora PostgreSQL OOM log forensics</h1><p>{_e(inp.get('instance') or 'instance not named in logs')} &middot; "
                 f"{len(inp['sources'])} source(s) &middot; {inp['records']} records &middot; {_e(inp.get('first_timestamp'))} &rarr; {_e(inp.get('last_timestamp'))}</p></header><main>")
    parts.append(f"<div class='card'><h2><span class='badge {summary['worst_severity']}'>{_e(summary['worst_severity'])}</span>{_e(summary['headline'])}</h2>")
    if inp.get("postgres_versions"):
        parts.append(f"<p class='muted'>Engine versions seen: {_e(', '.join(inp['postgres_versions']))}</p>")
    parts.append("<table><tr><th>Source</th><th>Format</th></tr>" + "".join(f"<tr><td>{_e(s['name'])}</td><td>{_e(s['kind'])}</td></tr>" for s in inp["sources"]) + "</table></div>")

    for incident in result["incidents"]:
        victim, phase = incident["victim"], (incident["victim"].get("phase_at_death") or {})
        parts.append(f"<div class='card'><h2><span class='badge {incident['severity']}'>{_e(incident['severity'])}</span>Incident #{incident['id']} &mdash; {_e(incident['kind_label'])} "
                     f"<span class='muted'>(confidence {_e(incident['confidence'])})</span></h2><p>{_e(incident['headline'])}</p>")
        parts.append("<h3>Victim</h3><dl class='kv'>")
        parts.append(f"<dt>Process</dt><dd>PID {_e(victim.get('pid'))} {_e(victim.get('process_type'))}" + (f" (parallel leader PID {_e(victim['leader_pid'])})" if victim.get("leader_pid") else "") + "</dd>")
        parts.append(f"<dt>Session</dt><dd>{_e(victim.get('user') or '?')}@{_e(victim.get('database') or '?')} from {_e(victim.get('client') or '?')}</dd>")
        parts.append(f"<dt>Phase at death</dt><dd><span class='phase'>{_e(phase.get('phase'))}</span> (confidence {_e(phase.get('confidence'))}"
                     + (f", {_e(phase.get('seconds_from_last_activity'))}s after last logged activity" if phase.get("seconds_from_last_activity") is not None else "") + f")<br><span class='muted'>{_e(phase.get('reasoning'))}</span></dd>")
        if victim.get("request_size_bytes"):
            parts.append(f"<dt>Failed allocation</dt><dd>{_e(_human(victim['request_size_bytes']))} in {_e(victim.get('allocation_context') or 'unknown context')}</dd>")
        parts.append("</dl>")
        if phase.get("recent_phases"):
            parts.append("<table><tr><th>At</th><th>Step</th><th>Duration</th><th>Statement</th></tr>" + "".join(
                f"<tr><td>{_e(s['at'])}</td><td>{_e(s['phase'])}</td><td>{('%.1f ms' % s['ms']) if s.get('ms') is not None else '(start)'}</td><td>{_e(s['query'])}</td></tr>" for s in phase["recent_phases"]) + "</table>")
        if victim.get("statement"):
            parts.append(f"<p class='muted'>Statement ({_e(victim['statement_source'])})</p><pre>{_e(victim['statement'][:4000])}</pre>")

        memory = incident.get("memory")
        if memory:
            parts.append(f"<h3>Memory dump &mdash; dominant: {_e(memory['dominant_category'])}</h3><p class='muted'>{_e(memory['dominant_meaning'])} Grand total {_e(_human(memory['grand_total_bytes']))} across {memory['context_lines']} contexts.</p>")
            parts.append("<table><tr><th>Share</th><th>Total</th><th>Context</th><th>Instances</th><th>Category</th><th>Example ident</th></tr>" + "".join(
                f"<tr><td>{c['share_pct']}%</td><td>{_e(_human(c['total']))}</td><td>{_e(c['name'])}</td><td>{c['count']}</td><td>{_e(c['category'])}</td><td>{_e(c['idents'][0] if c.get('idents') else '')}</td></tr>" for c in memory["top_contexts"]) + "</table>")

        blast, pressure = incident["blast_radius"], incident["pressure"]
        parts.append("<h3>Blast radius</h3><dl class='kv'>"
                     f"<dt>Engine restart</dt><dd>{_e(blast['postmaster_reinitialized'])}</dd><dt>Sessions terminated</dt><dd>{blast['collateral_terminations']}</dd>"
                     f"<dt>Rejected during recovery</dt><dd>{blast['connection_attempts_rejected_in_recovery']}</dd><dt>Crash recovery (redo)</dt><dd>{_e(blast.get('crash_recovery_seconds'))} s</dd>"
                     f"<dt>Ready after</dt><dd>{_e(blast.get('seconds_until_ready'))} s ({_e(blast.get('ready_at'))})</dd></dl>")
        parts.append(f"<h3>Pressure in the {pressure['lookback_minutes']} minutes before</h3><dl class='kv'>"
                     f"<dt>Distinct backends</dt><dd>{pressure['distinct_backend_pids_before_incident']}</dd><dt>Connections authorised / rejected</dt><dd>{pressure['connections_authorized']} / {pressure['too_many_connections_rejections']}</dd>"
                     f"<dt>Temp files</dt><dd>{pressure['temp_files']} ({_e(_human(pressure['temp_bytes']))})</dd><dt>Autovacuum runs</dt><dd>{pressure['autovacuum_runs']}</dd>"
                     f"<dt>Earlier OOM errors</dt><dd>{pressure['prior_out_of_memory_errors']}</dd><dt>Phase lines</dt><dd>{_e(pressure['phase_line_counts'])}</dd></dl>")
        if pressure["slowest_bind_steps"]:
            parts.append("<p class='muted'>Slowest bind (planning) steps</p><table><tr><th>ms</th><th>PID</th><th>Statement</th></tr>" + "".join(
                f"<tr><td>{s['ms']}</td><td>{s['pid']}</td><td>{_e(s['query'])}</td></tr>" for s in pressure["slowest_bind_steps"]) + "</table>")
        if pressure["slowest_steps"]:
            parts.append("<p class='muted'>Slowest steps overall</p><table><tr><th>ms</th><th>Step</th><th>PID</th><th>Statement</th></tr>" + "".join(
                f"<tr><td>{s['ms']}</td><td>{_e(s['phase'])}</td><td>{s['pid']}</td><td>{_e(s['query'])}</td></tr>" for s in pressure["slowest_steps"][:5]) + "</table>")
        if pressure["top_temp_files"]:
            parts.append("<p class='muted'>Largest temp files</p><table><tr><th>Size</th><th>PID</th><th>Statement</th></tr>" + "".join(
                f"<tr><td>{_e(_human(t['size']))}</td><td>{t['pid']}</td><td>{_e(t['query'])}</td></tr>" for t in pressure["top_temp_files"][:3]) + "</table>")

        parts.append("<h3>Probable causes</h3>" + "".join(f"<div class='cause'><b>{c['rank']}. {_e(c['label'])}</b> <span class='muted'>[{_e(c['confidence'])}]</span><br>{_e(c['evidence'])}</div>" for c in incident["causes"]))
        parts.append("<h3>Recommendations</h3>" + "".join(f"<div class='rec {r['priority'].lower()}'><b>{_e(r['priority'])} {_e(r['title'])}</b><br>{_e(r['detail'])}</div>" for r in incident["recommendations"]))
        parts.append("<h3>Evidence lines</h3><table><tr><th>At</th><th>Where</th><th>Level</th><th>Message</th></tr>" + "".join(
            f"<tr><td>{_e(p['at'])}</td><td>{_e(p['where'])}</td><td>{_e(p['level'])}</td><td>{_e(p['message'])}" + (f"<br><span class='muted'>DETAIL: {_e(p['detail'])}</span>" if p.get("detail") else "") + "</td></tr>"
            for p in incident["primaries"][:12]) + "</table></div>")

    if result.get("notes"):
        parts.append("<div class='card'><h2>Notes</h2><ul>" + "".join(f"<li>{_e(note)}</li>" for note in result["notes"]) + "</ul></div>")
    parts.append("</main></body></html>")
    return "".join(parts)
