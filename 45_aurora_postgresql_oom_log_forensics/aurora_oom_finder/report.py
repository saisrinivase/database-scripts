"""Render an analysis result as text, JSON or a self-contained HTML page."""

from __future__ import annotations

import html
import json
import re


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
    for marker in result.get("unassociated_recovery_markers",[]):
        out.append(f"Unassociated recovery marker: {marker['kind']} {marker['at']} {marker['where']} — cause unknown")
    for failure in result.get("bind_failures", []):
        out.append(f"Bind failure · PID {failure['pid']} · {failure['where']}: {failure['message']}")
        out.append(f"Next step: {failure['next_action']}")
        out.append(failure["statement"] or "SQL not captured")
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
            out.append(f"      {victim['statement']}")
        if not victim.get("statement"):
            out.append("    SQL query: not captured in supplied logs.")
        out.append(f"    SQL evidence: {victim.get('statement_status', 'unknown')} — {victim.get('statement_note', '')}")
        if victim.get("request_size_bytes"):
            out.append(f"    Failed allocation: {_human(victim['request_size_bytes'])} in {victim.get('allocation_context') or 'unknown context'}")
        memory = incident.get("memory")
        if memory:
            out.append(f"  Memory dump ({memory['context_lines']} contexts, grand total {_human(memory['grand_total_bytes'])}) - dominant: {memory['dominant_category']}")
            out.append(f"    {memory['dominant_meaning']}")
            out.append(f"    Dump attribution: {memory['attribution']}; PID {memory.get('dump_pid')} (not query causality)")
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
        corr = incident.get("correlation")
        if corr:
            out.append("  Reader incident correlation — root cause not established")
            out.append(f"    Instance scope: {corr['scope']}; AWS Support window match={corr['support_window_match']}")
            out.append(f"    Pre-incident OS samples: {corr['preincident_samples']}, last sample {corr['nearest_sample_seconds']}s before first marker")
            for candidate in corr["resident_memory_candidates"]:
                out.append(f"    PID {candidate['pid']} RSS {_human(candidate['rss_kib']*1024)} at {candidate['at']}; PID overlap={candidate['log_pid_overlap']} (not session proof)")
            out.append("    Native peaks: " + corr["native_note"])
            for candidate in corr["native_peak_candidates"]:
                out.append(f"    Query {candidate['query_id']} / plan {candidate['plan_id']} historical peak {_human(candidate['max_exec_peak_bytes'])} at snapshot {candidate['snapshot_time']}; query ID overlap={candidate['query_id_overlap']}")
            for gap in corr["evidence_gaps"]:
                out.append("    Evidence gap: " + gap)
        attribution = incident.get("query_attribution", {})
        out.append("  Query attribution")
        out.append("    " + attribution.get("summary", ""))
        for query in attribution.get("queries", []):
            out.append(f"    PID {query['pid']} [{query['association']}] session={query['session_id'] or 'not captured'}")
            for observation in query["observations"]:
                out.append(f"      {observation['at']} {observation['where']}: {observation['detail']}")
            out.append(query["statement"])
        out.append("  Evidence and hypotheses (not proven root causes)")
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
*{box-sizing:border-box}html{width:100%}body{font-family:Segoe UI,Helvetica,Arial,sans-serif;margin:0;background:#f5f6f8;color:#1f2933}
header{background:#232f3e;color:#fff;padding:18px 28px}header h1{margin:0;font-size:20px}header p{margin:4px 0 0;color:#cfd8e3;font-size:13px}
main{padding:20px 28px;width:100%;margin:0 auto;min-width:0}header,.card{overflow-wrap:anywhere}.card>*{min-width:0;max-width:100%}
.card{background:#fff;border:1px solid #e0e4ea;border-radius:8px;padding:16px 20px;margin-bottom:18px;box-shadow:0 1px 2px rgba(0,0,0,.04)}
.badge{display:inline-block;padding:2px 9px;border-radius:12px;font-size:12px;font-weight:600;margin-right:6px;color:#fff}
.critical{background:#b42318}.high{background:#d9480f}.medium{background:#b7791f}.low{background:#2f6f4e}.none{background:#5b6770}
.kv{display:grid;grid-template-columns:190px minmax(0,1fr);gap:4px 12px;font-size:14px}.kv dt{color:#5b6770}.kv dd{margin:0;min-width:0;overflow-wrap:anywhere}
table{border-collapse:collapse;width:100%;table-layout:fixed;font-size:13px;margin-top:8px}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid #eef1f5;vertical-align:top}th{background:#f0f3f7}
pre{background:#0f172a;color:#e2e8f0;padding:10px 12px;border-radius:6px;overflow:auto;font-size:12px;white-space:pre-wrap;overflow-wrap:anywhere;word-break:normal;max-height:32rem;line-height:1.6}.sql-status{padding:8px 0}.table-wrap{max-width:100%;overflow-x:auto;margin:8px 0}.table-wrap:focus-visible{outline:2px solid #0b7285;outline-offset:2px}details summary{cursor:pointer;font-weight:600;padding:8px 0}
h2{font-size:17px;margin:0 0 10px}h3{font-size:14px;margin:16px 0 6px;color:#374151;text-transform:uppercase;letter-spacing:.04em}
.cause{border-left:4px solid #232f3e;padding:6px 12px;margin:6px 0;background:#f8fafc}.rec{border-left:4px solid #0b7285;padding:6px 12px;margin:6px 0;background:#f3fbfc}
.p1{border-left-color:#b42318}.p2{border-left-color:#d9480f}.p3{border-left-color:#5b6770}
.muted{color:#5b6770;font-size:13px}.phase{font-weight:600}
td{overflow-wrap:anywhere}.query-evidence th:nth-child(1){width:12%}.query-evidence th:nth-child(2){width:16%}.query-evidence th:nth-child(3){width:32%}.query-evidence th:nth-child(4){width:40%}
@media (max-width:700px){.kv{grid-template-columns:1fr}.kv dt{margin-top:6px;font-size:12px;text-transform:uppercase}main{padding:12px}header{padding:16px}.card{padding:14px}.table-wrap table{min-width:640px}}
@media print{pre{max-height:none;overflow:visible}.table-wrap{overflow:visible}main{padding:0}.card{box-shadow:none}}
"""


def _e(value) -> str:
    return html.escape("" if value is None else str(value))


def render_html(result: dict) -> str:
    inp, summary = result["input"], result["summary"]
    parts = [f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'><title>Aurora PostgreSQL OOM forensics</title><style>{_CSS}</style></head><body>"]
    parts.append(f"<header><h1>Aurora PostgreSQL OOM log forensics</h1><p>{_e(inp.get('instance') or 'instance not named in logs')} &middot; "
                 f"{len(inp['sources'])} source(s) &middot; {inp['records']} records &middot; {_e(inp.get('first_timestamp'))} &rarr; {_e(inp.get('last_timestamp'))}</p></header><main>")
    parts.append(f"<div class='card'><h2><span class='badge {summary['worst_severity']}'>{_e(summary['worst_severity'])}</span>{_e(summary['headline'])}</h2>")
    if inp.get("postgres_versions"):
        parts.append(f"<p class='muted'>Engine versions seen: {_e(', '.join(inp['postgres_versions']))}</p>")
    parts.append("<table><tr><th>Source</th><th>Format</th></tr>" + "".join(f"<tr><td>{_e(s['name'])}</td><td>{_e(s['kind'])}</td></tr>" for s in inp["sources"]) + "</table></details></div>")

    if result.get("correlation"):
        c=result["correlation"]
        parts.append(f"<div class='card'><h2>Evidence coverage</h2><p>AWS Support window: {_e(c['support_window'] or 'Not supplied')}</p><p>Enhanced Monitoring samples accepted: {c['em_samples_accepted']}; rejected: {c['em_samples_rejected']}. Native snapshot supplied: {_e(c['native_snapshot_supplied'])}.</p><ul>"+"".join(f"<li>{_e(note)}</li>" for note in c["notes"])+"</ul></div>")
    if result.get("unassociated_recovery_markers"):
        parts.append("<div class='card'><h2>Unassociated recovery markers</h2><p>Startup or recovery was observed outside recognized memory incidents; OOM cause not established.</p><table><tr><th>Time</th><th>Marker</th><th>Source</th></tr>"+"".join(f"<tr><td>{_e(m['at'])}</td><td>{_e(m['kind'])}</td><td>{_e(m['where'])}</td></tr>" for m in result["unassociated_recovery_markers"])+"</table></div>")
    if result.get("bind_failures"):
        parts.append("<div class='card'><h2>Explicit Bind failures</h2>")
        for failure in result["bind_failures"]:
            parts.append(f"<h3>PID {_e(failure['pid'])} · {_e(failure['at'])}</h3><p><b>{_e(failure['message'])}</b><br>{_e(failure['where'])}</p><p>{_e(failure['conclusion'])}</p><p><b>Next step:</b> {_e(failure['next_action'])}</p>")
            if failure["statement"]:
                parts.append(f"<details><summary>SQL · {_e(failure['statement_association'])}</summary><pre>{_e(failure['statement'])}</pre><p>{_e(failure['statement_source'])}</p></details>")
            else:
                parts.append("<p class='muted'>SQL not captured. Supply an error STATEMENT field or the matching named Parse record with a session ID.</p>")
        parts.append("</div>")

    for incident in result["incidents"]:
        victim, phase = incident["victim"], (incident["victim"].get("phase_at_death") or {})
        parts.append(f"<div class='card'><h2><span class='badge {incident['severity']}'>{_e(incident['severity'])}</span>Incident #{incident['id']} &mdash; {_e(incident['kind_label'])} "
                     f"<span class='muted'>(confidence {_e(incident['confidence'])})</span></h2><p>{_e(incident['headline'])}</p>")
        if incident.get("stream"):
            parts.append(f"<p class='muted'>Log stream: {_e(incident['stream'])}</p>")
        conclusion = incident.get("conclusion", {})
        parts.append(f"<h3>Conclusion</h3><p><b>{_e(conclusion.get('finding', ''))}</b><br>{_e(conclusion.get('evidence', ''))}</p><p><b>Next step:</b> {_e(conclusion.get('next_action', ''))}</p>")
        corr = incident.get("correlation")
        if corr:
            parts.append("<h3>Reader incident evidence</h3><p><b>Root cause not established.</b> Separate log evidence, PID observations and historical native peaks.</p>")
            parts.append(f"<dl><dt>Reader scope</dt><dd>{_e(corr['scope'])}</dd><dt>AWS Support window match</dt><dd>{_e(corr['support_window_match'])}</dd><dt>Pre-incident OS samples</dt><dd>{corr['preincident_samples']}</dd><dt>Nearest sample before marker</dt><dd>{_e(_seconds(corr['nearest_sample_seconds']))}</dd><dt>Minimum OS free memory</dt><dd>{_e(_human(corr['os_free_min_kib']*1024) if corr['os_free_min_kib'] is not None else 'Unavailable')}</dd></dl>")
            if corr["resident_memory_candidates"]:
                parts.append("<h4>Observed process RSS (not query memory)</h4><table><tr><th>PID</th><th>Peak sampled RSS</th><th>Time</th><th>Log PID overlap</th></tr>"+"".join(
                    f"<tr><td>{p['pid']}</td><td>{_e(_human(p['rss_kib']*1024))}</td><td>{_e(p['at'])}</td><td>{_e(p['log_pid_overlap'])}</td></tr>" for p in corr["resident_memory_candidates"])+"</table>")
            parts.append(f"<h4>Native historical query/plan peaks</h4><p>{_e(corr['native_note'])}</p>")
            if corr["native_peak_candidates"]:
                parts.append("<table><tr><th>Query ID</th><th>Plan ID</th><th>Max execution memory</th><th>Max planning memory</th><th>Snapshot time</th><th>Log query ID overlap</th></tr>"+"".join(
                    f"<tr><td>{_e(p['query_id'])}</td><td>{_e(p['plan_id'])}</td><td>{_e(_human(p['max_exec_peak_bytes']))}</td><td>{_e(_human(p['max_plan_peak_bytes']))}</td><td>{_e(p['snapshot_time'])}</td><td>{_e(p['query_id_overlap'])}</td></tr>" for p in corr["native_peak_candidates"])+"</table>")
            parts.append("<p class='muted'>RSS includes shared pages. PID and query-ID matches are candidates, not proof of the same execution.</p><ul>"+"".join(f"<li>{_e(gap)}</li>" for gap in corr["evidence_gaps"])+"</ul>")
        attribution = incident.get("query_attribution", {})
        parts.append(f"<h3>Query attribution</h3><p>{_e(attribution.get('summary', ''))}</p>")
        parts.append("<details><summary>Query evidence and investigation details</summary>")
        if attribution.get("queries"):
            parts.append("<table class='query-evidence'><thead><tr><th>Process / session</th><th>Association</th><th>Observed evidence</th><th>Full SQL</th></tr></thead><tbody>")
            for query in attribution["queries"]:
                observations = "<br>".join(f"{_e(o['at'])} · {_e(o['where'])}<br>{_e(o['detail'])}" for o in query["observations"])
                parts.append(f"<tr><td>PID {_e(query['pid'])}<br>{_e(query['session_id'] or 'Session ID not captured')}</td><td>{_e(query['association'].replace('_', ' '))}<br><span class='muted'>Restart causality not proven</span></td><td>{observations}</td><td><details><summary>SQL ({len(query['statement']):,} characters)</summary><pre>{_e(query['statement'])}</pre></details></td></tr>")
            parts.append("</tbody></table>")
        if attribution.get("historical_queries_omitted"):
            parts.append(f"<p class='muted'>{attribution['historical_queries_omitted']} earlier queries omitted; all directly linked failure SQL is retained.</p>")
        parts.append("<details><summary>Evidence needed to establish a culprit</summary><ul>" + "".join(f"<li>{_e(item)}</li>" for item in attribution.get("missing_evidence", [])) + "</ul></details>")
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
        parts.append(f"<h3>SQL query text</h3><p class='sql-status'><b>{_e(victim.get('statement_status', 'unknown').replace('_', ' ').title())}</b> &middot; {_e(victim.get('statement_note', ''))}</p>")
        if victim.get("statement_truncated"):
            parts.append(f"<p class='muted'>SQL truncated explicitly: showing 1,000,000 of {victim['statement_original_characters']:,} characters. The input log is unchanged.</p>")
        if victim.get("statement"):
            parts.append(f"<p class='muted'>Source: {_e(victim['statement_source'])}. {len(victim['statement']):,} characters preserved from the supplied log.</p><details open><summary>Full captured SQL</summary><pre class='sql-query'>{_e(victim['statement'])}</pre></details>")
        else:
            parts.append("<p class='muted'>No query text was available for this process. Upload the original error and adjacent STATEMENT / DETAIL records. A background process may have no SQL statement.</p>")

        memory = incident.get("memory")
        if memory:
            parts.append(f"<h3>Memory dump &mdash; dominant: {_e(memory['dominant_category'])}</h3><p class='muted'>{_e(memory['dominant_meaning'])} Grand total {_e(_human(memory['grand_total_bytes']))} across {memory['context_lines']} contexts. Attribution: {_e(memory['attribution'])}; dump PID {_e(memory.get('dump_pid'))}.</p>")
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

        parts.append("<h3>Evidence and hypotheses — root cause not proven</h3>" + "".join(f"<div class='cause'><b>{c['rank']}. {_e(c['label'])}</b> <span class='muted'>[{_e(c['confidence'])}]</span><br>{_e(c['evidence'])}</div>" for c in incident["causes"]))
        parts.append("<h3>Recommendations</h3>" + "".join(f"<div class='rec {r['priority'].lower()}'><b>{_e(r['priority'])} {_e(r['title'])}</b><br>{_e(r['detail'])}</div>" for r in incident["recommendations"]))
        parts.append("<h3>Evidence lines</h3><table><tr><th>At</th><th>Where</th><th>Level</th><th>Message</th></tr>" + "".join(
            f"<tr><td>{_e(p['at'])}</td><td>{_e(p['where'])}</td><td>{_e(p['level'])}</td><td>{_e(p['message'])}" + (f"<br><span class='muted'>DETAIL: {_e(p['detail'])}</span>" if p.get("detail") else "") + "</td></tr>"
            for p in incident["primaries"][:12]) + "</table></details></div>")

    if result.get("notes"):
        parts.append("<div class='card'><h2>Notes</h2><ul>" + "".join(f"<li>{_e(note)}</li>" for note in result["notes"]) + "</ul></div>")
    parts.append("</main></body></html>")
    return re.sub(r"<table(?: [^>]*)?>", lambda m: "<div class='table-wrap' tabindex='0' role='region' aria-label='Scrollable evidence table'>" + m.group(), "".join(parts)).replace("</table>", "</table></div>")
