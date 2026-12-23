#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Host-Independent Localhost Interactive Plan Review UI

Stdlib-only HTTP server bound strictly to 127.0.0.1, providing an interactive
browser interface for `ai/work/<branch-slug>/plan.md` and `plan_review.md`.
Comments and `READY_FOR_APPROVAL` never sign or authorize `.approval_manifest.json`.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import signal
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse
import webbrowser

REPO_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_PKG_ROOT))

from scripts.review_plan import (
    PLAN_FILENAME,
    REVIEWS_DIRNAME,
    _list_snapshots,
    _safe_read_utf8,
    _target_exists_in_plan,
    diff_plan_snapshot,
    update_review_decision,
    upsert_comment,
    validate_plan_review,
)

MAX_REQUEST_BYTES = 65536  # 64 KiB


_INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Interactive Plan Review</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; background: #0f172a; color: #e2e8f0; }
  header { background: #1e293b; padding: 12px 20px; border-bottom: 1px solid #334155; display: flex; justify-content: space-between; align-items: center; }
  .banner { background: #1e3a8a; color: #dbeafe; padding: 8px 20px; font-size: 13px; border-bottom: 1px solid #3b82f6; }
  .stale-banner { background: #7f1d1d; color: #fecaca; padding: 8px 20px; font-size: 13px; display: none; }
  .layout { display: grid; grid-template-columns: 1.3fr 1fr; height: calc(100vh - 95px); }
  .pane { overflow-y: auto; padding: 16px; border-right: 1px solid #334155; }
  .line { display: flex; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; line-height: 1.5; cursor: pointer; padding: 1px 6px; border-radius: 3px; }
  .line:hover { background: #1e293b; }
  .line.selected { background: #1d4ed8; color: #fff; }
  .lno { width: 42px; color: #64748b; user-select: none; flex-shrink: 0; }
  .card { background: #1e293b; border: 1px solid #334155; border-radius: 6px; padding: 12px; margin-bottom: 12px; }
  .badge { display: inline-block; padding: 2px 6px; border-radius: 4px; font-size: 11px; font-weight: 600; margin-right: 4px; }
  .badge-open { background: #991b1b; color: #fecaca; }
  .badge-addressed { background: #92400e; color: #fde68a; }
  .badge-closed { background: #065f46; color: #a7f3d0; }
  .badge-stale { background: #7c2d12; color: #fed7aa; }
  input, select, textarea, button { background: #0f172a; color: #e2e8f0; border: 1px solid #475569; border-radius: 4px; padding: 6px 8px; font-size: 13px; }
  button { background: #2563eb; border-color: #2563eb; cursor: pointer; font-weight: 600; }
  button.secondary { background: #334155; border-color: #475569; }
  button.danger { background: #dc2626; border-color: #dc2626; }
  pre { background: #020617; padding: 10px; border-radius: 4px; overflow-x: auto; font-size: 12px; }
</style>
</head>
<body>
<header>
  <div><strong>Interactive Plan Review</strong> <span id="rev-info"></span></div>
  <div>
    <select id="decision-select">
      <option value="PENDING">PENDING</option>
      <option value="CHANGES_REQUESTED">CHANGES_REQUESTED</option>
      <option value="READY_FOR_APPROVAL">READY_FOR_APPROVAL</option>
    </select>
    <button onclick="saveDecision()">Update Decision</button>
    <button class="secondary" onclick="loadDiff()">Diff</button>
    <button class="danger" onclick="shutdownServer()">Shutdown</button>
  </div>
</header>
<div class="banner">
  Review readiness (<code>READY_FOR_APPROVAL</code>) never authorizes execution. Final approval requires <code>scripts/approve_plan.py</code> or Model B <code>--ide-approval-mode</code>.
</div>
<div id="stale-banner" class="stale-banner">
  ERR_PLAN_REVIEW_STALE: Target Plan or IAD SHA-256 does not match current plan.md. Re-bind review before READY_FOR_APPROVAL.
</div>
<div class="layout">
  <div class="pane" id="plan-pane">Loading plan...</div>
  <div class="pane">
    <div class="card">
      <h4 style="margin-top:0">New Comment</h4>
      <div style="display:flex;gap:6px;margin-bottom:6px">
        <input id="c-target" placeholder="Target (e.g. L12 or ## Goal)" style="flex:1">
        <select id="c-type"><option>CHANGE_REQUEST</option><option>QUESTION</option><option>RISK</option><option>NOTE</option></select>
        <select id="c-sev"><option>BLOCKING</option><option>ADVISORY</option></select>
      </div>
      <textarea id="c-text" rows="3" style="width:100%;box-sizing:border-box;margin-bottom:6px" placeholder="Comment..."></textarea>
      <button onclick="addComment()">Add Comment</button>
    </div>
    <div id="diff-box" class="card" style="display:none"><h4>Plan Diff</h4><pre id="diff-pre"></pre></div>
    <div id="comments-pane"></div>
  </div>
</div>
<script>
let TOKEN = sessionStorage.getItem("review_token") || "";
let STATE = null;
let selStart = null;

function getToken() {
  if (!TOKEN) {
    TOKEN = prompt("Enter X-Review-Token from terminal:") || "";
    if (TOKEN) sessionStorage.setItem("review_token", TOKEN);
  }
  return TOKEN;
}

async function api(path, method="GET", body=null) {
  const headers = { "X-Review-Token": getToken() };
  if (body !== null) {
    headers["Content-Type"] = "application/json";
    if (STATE && STATE.review_sha256) headers["If-Match"] = STATE.review_sha256;
  }
  const res = await fetch(path, { method, headers, body: body !== null ? JSON.stringify(body) : null });
  const data = await res.json();
  if (!res.ok) {
    if (res.status === 401) { sessionStorage.removeItem("review_token"); TOKEN = ""; }
    alert("Error " + res.status + ": " + (data.error || JSON.stringify(data)));
    throw new Error(data.error || "API error");
  }
  return data;
}

async function loadState() {
  STATE = await api("/api/state");
  document.getElementById("rev-info").textContent = "Rev " + (STATE.plan_revision || 1) + " | " + (STATE.decision || "PENDING");
  document.getElementById("decision-select").value = STATE.decision || "PENDING";
  const isStale = (STATE.errors || []).some(e => e.includes("ERR_PLAN_REVIEW_STALE"));
  document.getElementById("stale-banner").style.display = isStale ? "block" : "none";
  renderPlan(STATE.plan_lines || []);
  renderComments(STATE.comments || []);
}

function renderPlan(lines) {
  const pane = document.getElementById("plan-pane");
  pane.innerHTML = "";
  lines.forEach((txt, idx) => {
    const lno = idx + 1;
    const div = document.createElement("div");
    div.className = "line";
    div.innerHTML = `<span class="lno">${lno}</span><span></span>`;
    div.children[1].textContent = txt;
    div.onclick = (e) => {
      if (e.shiftKey && selStart !== null) {
        const a = Math.min(selStart, lno), b = Math.max(selStart, lno);
        document.getElementById("c-target").value = a === b ? `L${a}` : `L${a}-L${b}`;
      } else {
        selStart = lno;
        const m = txt.match(/^#{1,6}\\s+(.+)$/);
        document.getElementById("c-target").value = m ? txt.trim() : `L${lno}`;
      }
    };
    pane.appendChild(div);
  });
}

function renderComments(comments) {
  const pane = document.getElementById("comments-pane");
  pane.innerHTML = "";
  comments.forEach(c => {
    const card = document.createElement("div");
    card.className = "card";
    const cls = c.status === "OPEN" ? "badge-open" : (c.status === "ADDRESSED" ? "badge-addressed" : "badge-closed");
    card.innerHTML = `<div><strong>${c.id}</strong> <span class="badge ${cls}">${c.status}</span> <span class="badge">${c.severity}</span> <span class="badge">${c.type}</span> ${c.stale_anchor ? '<span class="badge badge-stale">STALE ANCHOR</span>' : ''}</div>
      <div style="font-size:12px;color:#94a3b8;margin:4px 0">Target: <code></code></div>
      <div style="margin:6px 0"></div>
      <div class="resp" style="font-size:12px;color:#cbd5e1"></div>
      <div style="margin-top:8px;display:flex;gap:6px">
        <input placeholder="Resolution note..." style="flex:1" id="res-${c.id}">
        <button onclick="setStatus('${c.id}','RESOLVED')">Resolve</button>
        <button class="secondary" onclick="setStatus('${c.id}','WONTFIX')">Wontfix</button>
        <button class="secondary" onclick="setStatus('${c.id}','DEFERRED')">Defer</button>
      </div>`;
    card.querySelector("code").textContent = c.target;
    card.children[2].textContent = c.comment;
    if (c.agent_response) card.querySelector(".resp").textContent = "Agent Response: " + c.agent_response;
    pane.appendChild(card);
  });
}

async function addComment() {
  await api("/api/comment", "POST", {
    target: document.getElementById("c-target").value,
    type: document.getElementById("c-type").value,
    severity: document.getElementById("c-sev").value,
    comment: document.getElementById("c-text").value,
  });
  document.getElementById("c-text").value = "";
  await loadState();
}

async function setStatus(id, status) {
  const resolution = document.getElementById("res-" + id).value;
  await api("/api/comment/status", "POST", { id, status, resolution });
  await loadState();
}

async function saveDecision() {
  await api("/api/decision", "POST", { decision: document.getElementById("decision-select").value });
  await loadState();
}

async function loadDiff() {
  const data = await api("/api/diff");
  document.getElementById("diff-box").style.display = "block";
  document.getElementById("diff-pre").textContent = data.diff || "(No differences)";
}

async function shutdownServer() {
  await api("/api/shutdown", "POST", {});
  document.body.innerHTML = "<h3 style='padding:20px'>Review server shut down cleanly.</h3>";
}

loadState();
</script>
</body>
</html>
"""


class ReviewServer(ThreadingHTTPServer):
    """Localhost-only HTTP server with token auth, TTL expiry, and concurrency lock."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        work_dir: Path,
        repo_root: Path,
        *,
        token: Optional[str] = None,
        ttl_seconds: int = 3600,
    ) -> None:
        self.work_dir = Path(work_dir)
        self.repo_root = Path(repo_root)
        self.token = token or secrets.token_urlsafe(32)
        self.ttl_seconds = max(1, int(ttl_seconds))
        self.created_at = time.monotonic()
        self.lock = threading.Lock()
        super().__init__(server_address, ReviewRequestHandler)

    def is_expired(self) -> bool:
        return (time.monotonic() - self.created_at) >= self.ttl_seconds


class ReviewRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler enforcing Host, Origin, token, size, and schema checks."""

    server: ReviewServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return  # Keep terminal clean

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _validate_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        port = self.server.server_port
        return host in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _validate_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        port = self.server.server_port
        return origin.strip().lower() in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

    def _check_auth(self) -> bool:
        if self.server.is_expired():
            self._send_json(401, {"error": "ERR_SESSION_EXPIRED: Review session expired."})
            return False
        provided = self.headers.get("X-Review-Token") or ""
        if not secrets.compare_digest(provided, self.server.token):
            self._send_json(401, {"error": "ERR_UNAUTHORIZED: Invalid or missing X-Review-Token."})
            return False
        return True

    def _read_json_body(self) -> Optional[Dict[str, Any]]:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._send_json(415, {"error": "ERR_UNSUPPORTED_MEDIA_TYPE: Expected application/json."})
            return None
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"error": "ERR_INVALID_CONTENT_LENGTH"})
            return None
        if length <= 0 or length > MAX_REQUEST_BYTES:
            self._send_json(413, {"error": f"ERR_PAYLOAD_TOO_LARGE: Max {MAX_REQUEST_BYTES} bytes."})
            return None
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": f"ERR_INVALID_JSON: {exc}"})
            return None
        if not isinstance(data, dict):
            self._send_json(400, {"error": "ERR_INVALID_SCHEMA: JSON object required."})
            return None
        return data

    def do_GET(self) -> None:  # noqa: N802
        if not self._validate_host():
            self._send_json(403, {"error": "ERR_FORBIDDEN_HOST"})
            return
        parsed_url = urlparse(self.path)
        if parsed_url.path == "/":
            self._send_html(200, _INDEX_HTML)
            return
        if not parsed_url.path.startswith("/api/"):
            self._send_json(404, {"error": "ERR_NOT_FOUND"})
            return
        if not self._check_auth():
            return

        if parsed_url.path == "/api/state":
            with self.server.lock:
                res = validate_plan_review(self.server.work_dir, self.server.repo_root, require_ready=False)
                plan_text, _ = _safe_read_utf8(self.server.work_dir / PLAN_FILENAME, PLAN_FILENAME)
                comments_out: List[Dict[str, Any]] = []
                if res.get("parsed"):
                    for c in res["parsed"].get("comments", []):
                        item = dict(c)
                        item["stale_anchor"] = bool(plan_text and not _target_exists_in_plan(c["target"], plan_text))
                        comments_out.append(item)
                snapshots = [rev for rev, _ in _list_snapshots(self.server.work_dir / REVIEWS_DIRNAME)]
                self._send_json(
                    200,
                    {
                        "ok": res["ok"],
                        "errors": res["errors"],
                        "warnings": res["warnings"],
                        "decision": res["decision"],
                        "plan_revision": res["plan_revision"],
                        "review_sha256": res["review_sha256"],
                        "current_plan_sha256": res["current_plan_sha256"],
                        "current_iad_sha256": res["current_iad_sha256"],
                        "plan_lines": (plan_text or "").splitlines(),
                        "comments": comments_out,
                        "snapshots": snapshots,
                    },
                )
            return

        if parsed_url.path == "/api/diff":
            qs = parse_qs(parsed_url.query)
            rev_arg: Optional[int] = None
            if "rev" in qs and qs["rev"]:
                try:
                    rev_arg = int(qs["rev"][0])
                except ValueError:
                    self._send_json(400, {"error": "ERR_INVALID_REVISION"})
                    return
            diff_text, err = diff_plan_snapshot(self.server.work_dir, self.server.repo_root, revision=rev_arg)
            if err:
                self._send_json(404, {"error": err})
                return
            self._send_json(200, {"diff": diff_text or ""})
            return

        self._send_json(404, {"error": "ERR_NOT_FOUND"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._validate_host() or not self._validate_origin():
            self._send_json(403, {"error": "ERR_FORBIDDEN_ORIGIN_OR_HOST"})
            return
        if not self.path.startswith("/api/"):
            self._send_json(404, {"error": "ERR_NOT_FOUND"})
            return
        if not self._check_auth():
            return
        body = self._read_json_body()
        if body is None:
            return
        expected_sha = self.headers.get("If-Match") or body.get("expected_review_sha256")

        if self.path == "/api/shutdown":
            self._send_json(200, {"ok": True, "message": "Shutting down."})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        if self.path == "/api/comment":
            with self.server.lock:
                res, err = upsert_comment(
                    self.server.work_dir,
                    self.server.repo_root,
                    target=body.get("target"),
                    comment_type=body.get("type"),
                    severity=body.get("severity"),
                    author=body.get("author", "human"),
                    comment_text=body.get("comment"),
                    quote=body.get("quote", ""),
                    expected_review_sha256=expected_sha,
                )
            if err:
                code = 409 if err.startswith("ERR_CONFLICT") else 400
                self._send_json(code, {"error": err})
                return
            self._send_json(200, res or {})
            return

        if self.path == "/api/comment/status":
            with self.server.lock:
                res, err = upsert_comment(
                    self.server.work_dir,
                    self.server.repo_root,
                    comment_id=body.get("id"),
                    status=body.get("status"),
                    resolution=body.get("resolution"),
                    expected_review_sha256=expected_sha,
                )
            if err:
                code = 409 if err.startswith("ERR_CONFLICT") else 400
                self._send_json(code, {"error": err})
                return
            self._send_json(200, res or {})
            return

        if self.path == "/api/decision":
            with self.server.lock:
                new_sha, err = update_review_decision(
                    self.server.work_dir,
                    self.server.repo_root,
                    decision=str(body.get("decision") or ""),
                    reviewer=body.get("reviewer"),
                    summary=body.get("summary"),
                    expected_review_sha256=expected_sha,
                )
            if err:
                code = 409 if err.startswith("ERR_CONFLICT") else 400
                self._send_json(code, {"error": err})
                return
            self._send_json(200, {"ok": True, "review_sha256": new_sha})
            return

        self._send_json(404, {"error": "ERR_NOT_FOUND"})

    def do_PUT(self) -> None:  # noqa: N802
        self._send_json(405, {"error": "ERR_METHOD_NOT_ALLOWED"})

    def do_DELETE(self) -> None:  # noqa: N802
        self._send_json(405, {"error": "ERR_METHOD_NOT_ALLOWED"})

    def do_PATCH(self) -> None:  # noqa: N802
        self._send_json(405, {"error": "ERR_METHOD_NOT_ALLOWED"})


def start_review_server(
    work_dir: Path,
    repo_root: Path,
    *,
    port: int = 0,
    open_browser: bool = True,
    ttl_seconds: int = 3600,
) -> int:
    """Starts the localhost-only interactive plan review server."""
    server = ReviewServer(("127.0.0.1", port), work_dir, repo_root, ttl_seconds=ttl_seconds)
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Plan Review UI listening on {url}")
    print(f"X-Review-Token: {server.token}")
    print("Note: READY_FOR_APPROVAL never authorizes execution; use scripts/approve_plan.py.")

    def _handle_sig(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGINT, _handle_sig)
        signal.signal(signal.SIGTERM, _handle_sig)
    except ValueError:
        pass  # Not in main thread

    if open_browser:
        webbrowser.open(url)

    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0
