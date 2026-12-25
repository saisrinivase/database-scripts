"""Local upload UI: drop Aurora PostgreSQL log files in a browser (or curl -F) and get the report.

Binds to 127.0.0.1 by default. Uploaded bytes stay in memory for the request;
nothing is written to disk.
"""

from __future__ import annotations

import json
import socket
import threading
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .analyzer import analyze
from .correlation import correlate
from .parser import sources_from_bytes
from .report import render_html, render_json, render_text

FORM = """<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'><title>Aurora PostgreSQL OOM finder</title>
<style>*{box-sizing:border-box}body{font-family:Segoe UI,Helvetica,Arial,sans-serif;background:#f5f6f8;margin:0;color:#1f2933}
header{background:#232f3e;color:#fff;padding:18px 28px}h1{margin:0;font-size:20px}main{padding:24px 28px;max-width:100%;width:100%;margin:auto}
.card{background:#fff;border:1px solid #e0e4ea;border-radius:8px;padding:20px}label{display:block;margin:12px 0 4px;font-weight:600}
input[type=text],input[type=number]{padding:6px 8px;width:100%;max-width:360px}input[type=file]{padding:6px 0;max-width:100%}
button{background:#ff9900;border:0;padding:10px 18px;border-radius:6px;font-weight:700;cursor:pointer;margin-top:16px}
.muted{color:#5b6770;font-size:13px}code{background:#eef1f5;padding:1px 4px;border-radius:3px}@media(max-width:700px){main{padding:12px}header{padding:16px}.card{padding:14px}code{overflow-wrap:anywhere}}</style></head><body>
<header><h1>Aurora PostgreSQL OOM log forensics</h1></header><main><div class='card'>
<form method='post' action='/analyze' enctype='multipart/form-data'>
<label>Log files</label><input type='file' name='logs' multiple required>
<p class='muted'>postgresql.log text (RDS prefix), csvlog, CloudWatch JSON/CSV exports, .gz and .zip bundles. Several files are analysed as one timeline in the order given.</p>
<label>Instance / cluster label (optional)</label><input type='text' name='instance' placeholder='affected-reader'>
<label>Lookback minutes before each incident</label><input type='number' name='lookback' value='10' min='1' max='240'>
<label>AWS Support window (optional, UTC or explicit offset)</label>
<input type='text' name='support_start' placeholder='2026-01-01T10:00:00Z'>
<input type='text' name='support_end' placeholder='2026-01-01T10:30:00Z'>
<label>Exact PostgreSQL CloudWatch log stream (optional)</label><input type='text' name='log_stream'>
<label>Reader immutable resource ID (required for Enhanced Monitoring)</label><input type='text' name='resource_id'>
<label>Enhanced Monitoring JSON export (optional)</label><input type='file' name='em' accept='.json'>
<label>Pre-incident pgHealth native peak snapshot JSON (optional)</label><input type='file' name='peaks' accept='.json'>
<p class='muted'>Only use logs and optional evidence from the same reader. Missing data is not a healthy result. Reports may contain sensitive SQL; keep them local.</p>
<label>Output</label>
<select name='format'><option value='html'>HTML report</option><option value='text'>Plain text</option><option value='json'>JSON</option></select>
<br><button type='submit'>Analyse</button></form>
<p class='muted'>CLI equivalent: <code>curl -F logs=@postgresql.log.2024-03-12-09 -F format=json http://localhost:8080/analyze</code></p>
</div></main></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "aurora-oom-finder/0.1"
    max_upload_bytes = 512 * 1024 * 1024

    def log_message(self, fmt, *args):  # keep the console quiet except for errors
        if args and str(args[1]).startswith(("4", "5")):
            super().log_message(fmt, *args)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":
            return self._send(200, "application/json", b'{"status":"ok"}')
        if path in ("/", "/index.html"):
            return self._send(200, "text/html; charset=utf-8", FORM.encode("utf-8"))
        self._send(404, "text/plain", b"not found")

    def do_POST(self):
        if urlparse(self.path).path != "/analyze":
            return self._send(404, "text/plain", b"not found")
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > self.max_upload_bytes:
            return self._send(413, "text/plain", f"upload must be between 1 byte and {self.max_upload_bytes} bytes".encode())
        content_type = self.headers.get("Content-Type", "")
        body = self.rfile.read(length)
        try:
            files, fields = parse_multipart(content_type, body)
        except ValueError as error:
            return self._send(400, "text/plain", str(error).encode())
        sources = []
        for name, data in files:
            sources.extend(sources_from_bytes(name, data))
        if not sources:
            return self._send(400, "text/plain", b"no readable log content in the upload")
        try:
            lookback = max(1, min(240, int(fields.get("lookback", "10"))))
        except ValueError:
            lookback = 10
        result = analyze(sources, lookback_minutes=lookback, instance=fields.get("instance", "").strip())
        try:
            result = correlate(result, reader=fields.get("instance","").strip(), log_stream=fields.get("log_stream","").strip(),
                resource_id=fields.get("resource_id","").strip(), support_start=fields.get("support_start","").strip(),
                support_end=fields.get("support_end","").strip(), em=json.loads(fields["em"]) if fields.get("em") else None,
                peaks=json.loads(fields["peaks"]) if fields.get("peaks") else None)
        except (ValueError, TypeError):
            return self._send(400, "text/plain", b"Evidence input rejected. Check timestamps, reader identity and JSON format.")
        fmt = fields.get("format", "").lower() or ("json" if "application/json" in self.headers.get("Accept", "") else "html")
        if fmt == "json":
            self._send(200, "application/json", render_json(result).encode("utf-8"))
        elif fmt == "text":
            self._send(200, "text/plain; charset=utf-8", render_text(result).encode("utf-8"))
        else:
            self._send(200, "text/html; charset=utf-8", render_html(result).encode("utf-8"))

    def _send(self, status: int, content_type: str, payload: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)


def parse_multipart(content_type: str, body: bytes) -> tuple[list[tuple[str, bytes]], dict[str, str]]:
    if not content_type.lower().startswith("multipart/form-data"):
        raise ValueError("expected multipart/form-data")
    message = BytesParser(policy=policy.HTTP).parsebytes(b"Content-Type: " + content_type.encode("latin-1") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body)
    if not message.is_multipart():
        raise ValueError("malformed multipart body")
    files: list[tuple[str, bytes]] = []
    fields: dict[str, str] = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename and name in ("em","peaks"):
            fields[name] = payload.decode("utf-8", "replace")
        elif filename:
            files.append((filename.replace("\\", "/").rsplit("/", 1)[-1] or "upload.log", payload))
        elif name:
            fields[name] = payload.decode("utf-8", "replace")
    return files, fields


class _IPv6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def serve(host: str = "127.0.0.1", port: int = 8080, max_upload_mb: int = 512) -> None:
    Handler.max_upload_bytes = max_upload_mb * 1024 * 1024
    servers: list[ThreadingHTTPServer] = []
    if host in ("127.0.0.1", "localhost"):
        # Browsers resolve "localhost" to ::1 or 127.0.0.1 depending on the OS, and corporate
        # proxies often bypass only one of the two spellings, so listen on both loopbacks.
        servers.append(ThreadingHTTPServer(("127.0.0.1", port), Handler))
        try:
            servers.append(_IPv6Server(("::1", servers[0].server_address[1]), Handler))
        except OSError:
            pass
    else:
        servers.append(ThreadingHTTPServer((host, port), Handler))
    bound_port = servers[0].server_address[1]
    shown_host = "localhost" if host in ("127.0.0.1", "localhost") else host
    print(f"aurora-oom-finder listening on http://{shown_host}:{bound_port}/  (Ctrl+C to stop)")
    threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in servers[1:]]
    for thread in threads:
        thread.start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for server in servers:
            server.shutdown() if server is not servers[0] else None
            server.server_close()
