#!/usr/bin/env python3
# Copyright 2026 Pawan Kumar Rajotiya
# SPDX-License-Identifier: Apache-2.0
"""
Host-Independent Localhost Interactive Plan Review UI

Stdlib-only HTTP server bound strictly to 127.0.0.1, providing an interactive
browser interface for `ai/work/<branch-slug>/plan.md` and `plan_review.md`.
Uses single-use, short-lived URL-fragment bootstrap credentials exchanged over
POST for an HttpOnly SameSite=Strict session cookie plus an in-memory CSRF token,
while preserving backward-compatible `X-Review-Token` header authentication for
headless/scripted clients. Comments and `READY_FOR_APPROVAL` never sign or
authorize `.approval_manifest.json`.
"""

from http.cookies import SimpleCookie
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
    parse_plan_review,
    update_review_decision,
    upsert_comment,
    validate_plan_review,
)

MAX_REQUEST_BYTES = 65536  # 64 KiB
SESSION_COOKIE_NAME = "mb_review_session"
DEFAULT_BOOTSTRAP_TTL_SECONDS = 60
MIN_BOOTSTRAP_TTL_SECONDS = 5
MAX_BOOTSTRAP_TTL_SECONDS = 300
MAX_BOOTSTRAP_FAILED_ATTEMPTS = 5


_INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Interactive Plan Review</title>
<style>
  :root {
    --bg-page: #0f172a;
    --bg-surface: #1e293b;
    --bg-code: #020617;
    --text-main: #f8fafc;
    --text-muted: #cbd5e1;
    --border: #334155;
    --primary: #2563eb;
    --on-primary: #ffffff;
    --primary-hover: #1d4ed8;
    --secondary: #334155;
    --on-secondary: #f8fafc;
    --secondary-hover: #475569;
    --info-bg: #1e3a8a;
    --info-fg: #dbeafe;
    --warning-bg: #78350f;
    --warning-fg: #fef3c7;
    --error-bg: #7f1d1d;
    --error-fg: #fecaca;
    --success-bg: #064e3b;
    --success-fg: #d1fae5;
    --focus-ring: #93c5fd;
  }
  @media (prefers-color-scheme: light) {
    :root {
      --bg-page: #f8fafc;
      --bg-surface: #ffffff;
      --bg-code: #f1f5f9;
      --text-main: #0f172a;
      --text-muted: #334155;
      --border: #cbd5e1;
      --primary: #1d4ed8;
      --on-primary: #ffffff;
      --primary-hover: #1e40af;
      --secondary: #e2e8f0;
      --on-secondary: #0f172a;
      --secondary-hover: #cbd5e1;
      --info-bg: #eff6ff;
      --info-fg: #1e3a8a;
      --warning-bg: #fef3c7;
      --warning-fg: #78350f;
      --error-bg: #fee2e2;
      --error-fg: #7f1d1d;
      --success-bg: #d1fae5;
      --success-fg: #064e3b;
      --focus-ring: #1d4ed8;
    }
  }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; background: var(--bg-page); color: var(--text-main); }
  header { background: var(--bg-surface); padding: 12px 20px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
  .banner { background: var(--info-bg); color: var(--info-fg); padding: 8px 20px; font-size: 13px; border-bottom: 1px solid var(--border); }
  .stale-banner { background: var(--error-bg); color: var(--error-fg); padding: 8px 20px; font-size: 13px; display: none; }
  .auth-panel { max-width: 460px; margin: 48px auto; background: var(--bg-surface); border: 1px solid var(--border); border-radius: 8px; padding: 20px; display: none; }
  .auth-error { color: var(--error-fg); font-size: 13px; margin-bottom: 10px; }
  .layout { display: grid; grid-template-columns: 1.3fr 1fr; height: calc(100vh - 95px); }
  @media (max-width: 900px) { .layout { grid-template-columns: 1fr; height: auto; } .pane { border-right: none; border-bottom: 1px solid var(--border); } }
  .pane { overflow-y: auto; padding: 16px 20px; border-right: 1px solid var(--border); min-width: 0; }
  .md-doc { font-size: 14px; line-height: 1.65; color: var(--text-main); }
  .md-block { position: relative; border-radius: 4px; padding: 2px 6px; margin-bottom: 4px; cursor: pointer; }
  .md-block:hover { background: rgba(148, 163, 184, 0.15); }
  .md-doc h1, .md-doc h2, .md-doc h3, .md-doc h4, .md-doc h5, .md-doc h6 { margin: 16px 0 8px; font-weight: 600; line-height: 1.3; color: var(--text-main); }
  .md-doc h1 { font-size: 1.5em; border-bottom: 1px solid var(--border); padding-bottom: 6px; }
  .md-doc h2 { font-size: 1.25em; border-bottom: 1px solid var(--border); padding-bottom: 4px; }
  .md-doc h3 { font-size: 1.1em; }
  .md-doc p { margin: 6px 0; }
  .md-doc ul, .md-doc ol { margin: 6px 0; padding-left: 22px; }
  .md-doc li { margin: 3px 0; }
  .md-doc blockquote { margin: 8px 0; padding: 6px 12px; border-left: 4px solid var(--primary); background: var(--info-bg); color: var(--info-fg); border-radius: 0 4px 4px 0; }
  .md-doc hr.md-hr { border: none; border-top: 1px solid var(--border); margin: 14px 0; }
  .md-doc code.md-inline-code { background: var(--bg-code); color: var(--text-main); padding: 2px 5px; border-radius: 4px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.9em; border: 1px solid var(--border); }
  .md-doc pre.md-code-block { background: var(--bg-code); color: var(--text-main); padding: 12px; border-radius: 6px; overflow-x: auto; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; line-height: 1.5; border: 1px solid var(--border); margin: 8px 0; }
  .md-table-wrap { overflow-x: auto; margin: 10px 0; border: 1px solid var(--border); border-radius: 6px; }
  table.md-table { width: 100%; border-collapse: collapse; font-size: 13px; }
  table.md-table th, table.md-table td { padding: 8px 12px; border-bottom: 1px solid var(--border); border-right: 1px solid var(--border); }
  table.md-table th:last-child, table.md-table td:last-child { border-right: none; }
  table.md-table thead th { background: var(--bg-code); color: var(--text-main); font-weight: 600; text-align: left; }
  table.md-table tbody tr:nth-child(even) { background: rgba(148, 163, 184, 0.08); }
  table.md-table a, .md-doc a { color: var(--primary); text-decoration: underline; }
  .card { background: var(--bg-surface); border: 1px solid var(--border); border-radius: 6px; padding: 12px; margin-bottom: 12px; }
  .badge { display: inline-block; padding: 2px 6px; border-radius: 4px; font-size: 11px; font-weight: 600; margin-right: 4px; }
  .badge-open { background: var(--error-bg); color: var(--error-fg); }
  .badge-addressed { background: var(--warning-bg); color: var(--warning-fg); }
  .badge-closed { background: var(--success-bg); color: var(--success-fg); }
  .badge-stale { background: var(--warning-bg); color: var(--warning-fg); }
  input, select, textarea, button { background: var(--bg-page); color: var(--text-main); border: 1px solid var(--border); border-radius: 4px; padding: 6px 10px; font-size: 13px; }
  button { background: var(--primary); color: var(--on-primary); border-color: var(--primary); cursor: pointer; font-weight: 600; }
  button:hover { background: var(--primary-hover); }
  button:disabled { opacity: 0.55; cursor: not-allowed; }
  button:focus-visible, select:focus-visible, input:focus-visible, textarea:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  button.secondary { background: var(--secondary); color: var(--on-secondary); border-color: var(--border); }
  button.secondary:hover { background: var(--secondary-hover); }
  .cta-help { font-size: 12px; color: var(--text-muted); margin: 4px 0 0; line-height: 1.4; }
  pre { background: var(--bg-code); color: var(--text-main); padding: 10px; border-radius: 4px; overflow-x: auto; font-size: 12px; border: 1px solid var(--border); }
</style>
</head>
<body>
<header>
  <div><strong>Interactive Plan Review</strong> <span id="rev-info"></span></div>
  <div>
    <label for="decision-select" style="font-size:12px;opacity:0.85;margin-right:4px">Decision:</label>
    <select id="decision-select" onchange="updateSubmitReadiness()" title="Overall review readiness (never authorizes execution)">
      <option value="PENDING">PENDING</option>
      <option value="CHANGES_REQUESTED">CHANGES_REQUESTED</option>
      <option value="READY_FOR_APPROVAL">READY_FOR_APPROVAL</option>
    </select>
    <button onclick="saveDecision()" title="Saves the selected Review Decision to plan_review.md (never authorizes execution)">Save Review Decision</button>
    <button id="btn-submit" onclick="submitFeedback()" title="Packages comments into a prompt, copies to clipboard, and invalidates this session">Submit Feedback &amp; Copy to Agent</button>
    <button class="secondary" id="btn-refresh" onclick="refreshReview()" title="Fetches the latest comments, statuses, and decision from disk">Refresh</button>
    <button class="secondary" onclick="loadDiff()" title="Shows unified diff between the archived snapshot and current plan.md">View Plan Diff</button>
    <button class="secondary" onclick="shutdownServer()" title="Invalidates this review session and stops the local server">Close Review Session</button>
  </div>
</header>
<div class="banner">
  Review readiness (<code>READY_FOR_APPROVAL</code>) never authorizes execution. Final approval requires <code>scripts/approve_plan.py</code> or Model B <code>--ide-approval-mode</code>.
</div>
<div id="stale-banner" class="stale-banner">
  ERR_PLAN_REVIEW_STALE: Target Plan or IAD SHA-256 does not match current plan.md. Re-bind review before READY_FOR_APPROVAL.
</div>
<div id="auth-panel" class="auth-panel">
  <h3 style="margin-top:0">Manual Session Authentication</h3>
  <p style="font-size:13px;color:#94a3b8">Enter the terminal fallback <code>X-Review-Token</code> to establish an authenticated browser session.</p>
  <div id="auth-error" class="auth-error"></div>
  <div style="display:flex;gap:8px">
    <input id="manual-token-input" type="password" placeholder="Paste X-Review-Token..." style="flex:1" autocomplete="off">
    <button onclick="submitManualToken()">Authenticate</button>
  </div>
</div>
<div id="main-layout" class="layout" style="display:none">
  <div class="pane" id="plan-pane">Loading plan...</div>
  <div class="pane">
    <div class="card">
      <h4 style="margin-top:0">New Comment</h4>
      <div style="display:flex;gap:6px;margin-bottom:6px;align-items:center;flex-wrap:wrap">
        <input id="c-target" placeholder="Target (e.g. L12, # Title, or ## Goal)" style="flex:1;min-width:140px">
        <label for="c-type" style="font-size:12px;opacity:0.85">Type:</label>
        <select id="c-type" title="Kind of feedback"><option value="CHANGE_REQUEST">Change Request</option><option value="QUESTION">Question</option><option value="RISK">Concern</option><option value="NOTE">General Comment</option></select>
        <label for="c-sev" style="font-size:12px;opacity:0.85">Severity:</label>
        <select id="c-sev" title="Whether this comment blocks approval"><option>BLOCKING</option><option>ADVISORY</option></select>
      </div>
      <textarea id="c-text" rows="3" style="width:100%;box-sizing:border-box;margin-bottom:6px" placeholder="Comment..."></textarea>
      <button onclick="addComment()" aria-describedby="comment-help" title="Saves your feedback against the selected plan section. Does not modify plan.md.">Save Comment to Review</button>
      <p id="comment-help" class="cta-help">Saves your feedback against the selected plan section or line. It does not modify the implementation plan.</p>
    </div>
    <div class="card">
      <h4 style="margin-top:0;margin-bottom:6px">Review Decision &amp; Agent Handoff</h4>
      <p class="cta-help" style="margin-bottom:8px"><strong>Pending:</strong> Review in progress. <strong>Changes Requested:</strong> Agent must revise. <strong>Ready for Approval:</strong> Review complete; Model B TTY approval is still required (none of these authorizes implementation).</p>
      <button onclick="submitFeedback()" aria-describedby="submit-help" title="Packages comments into a prompt, copies to clipboard, and invalidates this session">Submit Feedback &amp; Copy to Agent</button>
      <p id="submit-help" class="cta-help">Packages your comments into a prompt, copies it to your clipboard for pasting into your coding agent chat, and closes &amp; invalidates this review session.</p>
    </div>
    <div id="handoff-box" class="card" style="display:none;border-color:#3b82f6;background:#0f172a;color:#f8fafc">
      <h4 id="handoff-title" style="margin-top:0;color:#93c5fd">Feedback Submitted</h4>
      <p id="handoff-msg" style="font-size:13px;color:#e2e8f0"></p>
      <textarea id="handoff-prompt" rows="8" readonly style="width:100%;box-sizing:border-box;display:none;background:#020617;color:#f8fafc;border-color:#475569"></textarea>
      <button id="handoff-copy" class="secondary" onclick="copyHandoffPrompt()" style="display:none;margin-top:8px">Copy Message</button>
    </div>
    <div id="diff-box" class="card" style="display:none"><h4>Plan Diff</h4><pre id="diff-pre"></pre></div>
    <div id="comments-pane"></div>
  </div>
</div>
<script>
let CSRF_TOKEN = "";
let STATE = null;
let selStart = null;
const REVIEW_UI_BUILD = "33265-diag-1";
const DIAG_ENABLED = (window.location.search || "").includes("diag=1") || Boolean(window.__REVIEW_DIAG);
function diagLog(event, detail) {
  if (DIAG_ENABLED && typeof console !== "undefined") {
    console.log("[ReviewDiag:" + REVIEW_UI_BUILD + "]", event, detail || {});
  }
}
function diagBox(tag) {
  const box = document.getElementById("handoff-box");
  if (!box || !DIAG_ENABLED) return;
  const rect = box.getBoundingClientRect ? box.getBoundingClientRect() : {};
  diagLog(tag, { display: box.style.display, rect, rev: STATE && STATE.plan_revision });
}

function showAuthPanel(message="") {
  document.getElementById("main-layout").style.display = "none";
  document.getElementById("auth-panel").style.display = "block";
  document.getElementById("auth-error").textContent = message;
}

function showMainLayout() {
  document.getElementById("auth-panel").style.display = "none";
  document.getElementById("auth-error").textContent = "";
  document.getElementById("main-layout").style.display = "grid";
}

async function api(path, method="GET", body=null) {
  const headers = { "X-CSRF-Token": CSRF_TOKEN };
  if (body !== null) {
    headers["Content-Type"] = "application/json";
    if (STATE && STATE.review_sha256) headers["If-Match"] = STATE.review_sha256;
  }
  const res = await fetch(path, {
    method,
    credentials: "same-origin",
    headers,
    body: body !== null ? JSON.stringify(body) : null,
  });
  const data = await res.json();
  if (!res.ok) {
    if (res.status === 401) {
      CSRF_TOKEN = "";
      showAuthPanel(data.error || "Session expired or unauthorized.");
      throw new Error(data.error || "Unauthorized");
    }
    alert("Error " + res.status + ": " + (data.error || JSON.stringify(data)));
    throw new Error(data.error || "API error");
  }
  return data;
}

async function initAuth() {
  let bootstrapCode = "";
  const rawHash = window.location.hash || "";
  if (rawHash.startsWith("#")) {
    const params = new URLSearchParams(rawHash.slice(1));
    bootstrapCode = params.get("bootstrap") || "";
    window.history.replaceState(null, "", window.location.pathname || "/");
  }

  if (bootstrapCode) {
    const res = await fetch("/api/auth/bootstrap", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code: bootstrapCode }),
    });
    const data = await res.json();
    if (res.ok && data.csrf_token) {
      CSRF_TOKEN = data.csrf_token;
      showMainLayout();
      await loadState();
      return;
    }
    showAuthPanel(data.error || "Bootstrap authentication failed.");
    return;
  }

  const sessRes = await fetch("/api/auth/session", {
    method: "GET",
    credentials: "same-origin",
  });
  if (sessRes.ok) {
    const sessData = await sessRes.json();
    if (sessData.csrf_token) {
      CSRF_TOKEN = sessData.csrf_token;
      showMainLayout();
      await loadState();
      return;
    }
  }
  showAuthPanel("");
}

async function submitManualToken() {
  const input = document.getElementById("manual-token-input");
  const token = (input.value || "").trim();
  if (!token) {
    showAuthPanel("Please enter a valid X-Review-Token.");
    return;
  }
  const res = await fetch("/api/auth/token", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token }),
  });
  const data = await res.json();
  if (res.ok && data.csrf_token) {
    input.value = "";
    CSRF_TOKEN = data.csrf_token;
    showMainLayout();
    await loadState();
    return;
  }
  showAuthPanel(data.error || "Authentication failed.");
}

async function loadState() {
  STATE = await api("/api/state");
  document.getElementById("rev-info").textContent = "Rev " + (STATE.plan_revision || 1) + " | " + (STATE.decision || "PENDING");
  document.getElementById("decision-select").value = STATE.decision || "PENDING";
  updateSubmitReadiness();
  const isStale = (STATE.errors || []).some(e => e.includes("ERR_PLAN_REVIEW_STALE"));
  document.getElementById("stale-banner").style.display = isStale ? "block" : "none";
  renderPlan(STATE.plan_lines || []);
  renderComments(STATE.comments || []);
}

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function sanitizeUrl(url) {
  const trimmed = String(url || "").trim();
  if (!trimmed) return "";
  if (trimmed.startsWith("#") || trimmed.startsWith("/") || trimmed.startsWith("./") || trimmed.startsWith("../")) {
    return trimmed;
  }
  const lower = trimmed.toLowerCase();
  if (lower.startsWith("https://") || lower.startsWith("http://") || lower.startsWith("mailto:")) {
    return trimmed;
  }
  return "";
}

function renderInlineMarkdown(text) {
  const codeTokens = [];
  let s = String(text).replace(/`([^`]+)`/g, (_, code) => {
    const idx = codeTokens.length;
    codeTokens.push(`<code class="md-inline-code">${escapeHtml(code)}</code>`);
    return `@@CODE${idx}@@`;
  });
  s = escapeHtml(s);
  s = s.replace(/\[([^\]]+)\]\(([^)]+)\)/g, (_, label, url) => {
    const safe = sanitizeUrl(url);
    if (!safe) return label;
    return `<a href="${escapeHtml(safe)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
  });
  s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/__([^_]+)__/g, "<strong>$1</strong>");
  s = s.replace(/\*([^*]+)\*/g, "<em>$1</em>");
  s = s.replace(/(^|\W)_([^_]+)_(?=\W|$)/g, "$1<em>$2</em>");
  s = s.replace(/@@CODE(\d+)@@/g, (_, idx) => codeTokens[Number(idx)] || "");
  return s;
}

function isTableSeparator(line) {
  const t = line.trim();
  if (!t.includes("-")) return false;
  const cells = t.replace(/^\|/, "").replace(/\|$/, "").split("|");
  return cells.length > 0 && cells.every(c => /^:?-{3,}:?$/.test(c.trim()));
}

function parseTableRow(line) {
  return line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(c => c.trim());
}

function bindBlockClick(el, startLno, endLno, targetText) {
  el.className = "md-block";
  el.onclick = (e) => {
    if (e.target && e.target.tagName === "A") return;
    if (e.shiftKey && selStart !== null) {
      const a = Math.min(selStart, startLno), b = Math.max(selStart, endLno);
      document.getElementById("c-target").value = a === b ? `L${a}` : `L${a}-L${b}`;
    } else {
      selStart = startLno;
      document.getElementById("c-target").value = targetText || (startLno === endLno ? `L${startLno}` : `L${startLno}-L${endLno}`);
    }
  };
}

function renderPlan(lines) {
  const pane = document.getElementById("plan-pane");
  pane.innerHTML = "";
  const doc = document.createElement("div");
  doc.className = "md-doc";
  let currentHeading = "general";
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed) { i++; continue; }

    // Fenced code block
    if (/^```/.test(trimmed)) {
      const start = i + 1;
      i++;
      const codeLines = [];
      while (i < lines.length && !/^```/.test(lines[i].trim())) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      const wrap = document.createElement("div");
      wrap.innerHTML = `<pre class="md-code-block"><code>${escapeHtml(codeLines.join("\\n"))}</code></pre>`;
      bindBlockClick(wrap, start, i, currentHeading);
      doc.appendChild(wrap);
      continue;
    }

    // Horizontal rule (not commentable)
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      const wrap = document.createElement("div");
      wrap.innerHTML = `<hr class="md-hr">`;
      doc.appendChild(wrap);
      i++;
      continue;
    }

    // Heading
    const hm = line.match(/^(#{1,6})\s+(.+)$/);
    if (hm) {
      const level = hm[1].length;
      currentHeading = trimmed;
      const wrap = document.createElement("div");
      wrap.innerHTML = `<h${level}>${renderInlineMarkdown(hm[2])}</h${level}>`;
      bindBlockClick(wrap, i + 1, i + 1, currentHeading);
      doc.appendChild(wrap);
      i++;
      continue;
    }

    // Table
    if (line.includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const start = i + 1;
      const headers = parseTableRow(line);
      const aligns = parseTableRow(lines[i + 1]).map(c => {
        if (c.startsWith(":") && c.endsWith(":")) return "center";
        if (c.endsWith(":")) return "right";
        return "left";
      });
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim() !== "") {
        rows.push(parseTableRow(lines[i]));
        i++;
      }
      const thead = `<thead><tr>${headers.map((h, idx) => `<th style="text-align:${aligns[idx] || "left"}">${renderInlineMarkdown(h)}</th>`).join("")}</tr></thead>`;
      const tbody = `<tbody>${rows.map(r => `<tr>${headers.map((_, idx) => `<td style="text-align:${aligns[idx] || "left"}">${renderInlineMarkdown(r[idx] || "")}</td>`).join("")}</tr>`).join("")}</tbody>`;
      const wrap = document.createElement("div");
      wrap.innerHTML = `<div class="md-table-wrap"><table class="md-table">${thead}${tbody}</table></div>`;
      bindBlockClick(wrap, start, i, null);
      doc.appendChild(wrap);
      continue;
    }

    // Blockquote
    if (/^>\s?/.test(trimmed)) {
      const start = i + 1;
      const qLines = [];
      while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ""));
        i++;
      }
      const wrap = document.createElement("div");
      wrap.innerHTML = `<blockquote>${qLines.map(renderInlineMarkdown).join("<br>")}</blockquote>`;
      bindBlockClick(wrap, start, i, null);
      doc.appendChild(wrap);
      continue;
    }

    // Lists (ordered & unordered, including nested)
    if (/^(\s*)([-*+]|\d+\.)\s+/.test(line)) {
      const start = i + 1;
      const listItems = [];
      while (i < lines.length && /^(\s*)([-*+]|\d+\.)\s+/.test(lines[i])) {
        const m = lines[i].match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
        listItems.push({ indent: m[1].length, ordered: /\d+\./.test(m[2]), text: m[3] });
        i++;
      }
      const tag = listItems[0].ordered ? "ol" : "ul";
      const html = listItems.map(it => `<li style="margin-left:${Math.min(it.indent * 8, 48)}px">${renderInlineMarkdown(it.text)}</li>`).join("");
      const wrap = document.createElement("div");
      wrap.innerHTML = `<${tag}>${html}</${tag}>`;
      bindBlockClick(wrap, start, i, null);
      doc.appendChild(wrap);
      continue;
    }

    // Paragraph
    const start = i + 1;
    const pLines = [];
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !/^```/.test(lines[i].trim()) &&
      !/^(#{1,6})\s+/.test(lines[i]) &&
      !/^>\s?/.test(lines[i].trim()) &&
      !/^(\s*)([-*+]|\d+\.)\s+/.test(lines[i]) &&
      !/^(-{3,}|\*{3,}|_{3,})$/.test(lines[i].trim()) &&
      !(lines[i].includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1]))
    ) {
      pLines.push(lines[i].trim());
      i++;
    }
    const wrap = document.createElement("div");
    wrap.innerHTML = `<p>${pLines.map(renderInlineMarkdown).join(" ")}</p>`;
    bindBlockClick(wrap, start, i, null);
    doc.appendChild(wrap);
  }
  pane.appendChild(doc);
}

function renderComments(comments) {
  const pane = document.getElementById("comments-pane");
  pane.innerHTML = "";
  const sevRank = { BLOCKING: 0, MAJOR: 1, MINOR: 2, NIT: 3 };
  const idNum = id => {
    const m = String(id || "").match(/(\d+)/);
    return m ? parseInt(m[1], 10) : Number.MAX_SAFE_INTEGER;
  };
  const buildCard = c => {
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
    return card;
  };
  const active = comments
    .filter(c => c.status === "OPEN" || c.status === "ADDRESSED")
    .slice()
    .sort((a, b) => {
      const sa = sevRank[a.severity] ?? 99;
      const sb = sevRank[b.severity] ?? 99;
      if (sa !== sb) return sa - sb;
      return idNum(a.id) - idNum(b.id);
    });
  const history = comments.filter(c => c.status !== "OPEN" && c.status !== "ADDRESSED");
  active.forEach(c => pane.appendChild(buildCard(c)));
  if (history.length > 0) {
    const details = document.createElement("details");
    details.id = "resolved-history";
    details.style.marginTop = "12px";
    const summary = document.createElement("summary");
    summary.style.cursor = "pointer";
    summary.style.fontSize = "13px";
    summary.style.fontWeight = "600";
    summary.textContent = `Resolved & Historical Comments (${history.length})`;
    details.appendChild(summary);
    history.forEach(c => details.appendChild(buildCard(c)));
    pane.appendChild(details);
  }
}

async function refreshReview() {
  await loadState();
}

function getUnresolvedComments() {
  const comments = (STATE && Array.isArray(STATE.comments)) ? STATE.comments : [];
  return comments.filter(c => c.status === "OPEN" || c.status === "ADDRESSED");
}

function updateSubmitReadiness() {
  const btn = document.getElementById("btn-submit");
  const sel = document.getElementById("decision-select");
  if (!btn || !sel) return;
  const unresolved = getUnresolvedComments();
  if (sel.value === "READY_FOR_APPROVAL" && unresolved.length > 0) {
    const summary = unresolved.map(c => `${c.id} (${c.status})`).join(", ");
    btn.disabled = true;
    btn.title = `Blocked: resolve unresolved comments first (${summary})`;
  } else {
    btn.disabled = false;
    btn.title = "Packages comments into a prompt, copies to clipboard, and invalidates this session";
  }
}

async function copyHandoffPrompt() {
  const ta = document.getElementById("handoff-prompt");
  const msg = document.getElementById("handoff-msg");
  if (!ta || !ta.value) return;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(ta.value);
      msg.textContent = "Feedback prompt copied to clipboard. Paste it into your coding agent chat. Review session closed and invalidated — you can safely close this browser tab.";
      return;
    }
  } catch (e) {}
  ta.select();
  msg.textContent = "Clipboard copy unavailable. Copy the structured prompt below manually and paste it into your coding agent chat (review session closed — you can safely close this tab after copying):";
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
  diagLog("setStatus:click", { id, status, rev: STATE && STATE.plan_revision });
  const el = document.getElementById("res-" + id);
  const resolution = el ? el.value : "";
  try {
    await api("/api/comment/status", "POST", { id, status, resolution });
    diagLog("setStatus:ok", { id, status });
    await loadState();
  } catch (err) {
    const box = document.getElementById("handoff-box");
    document.getElementById("handoff-title").textContent = "Comment Update Blocked";
    document.getElementById("handoff-msg").textContent = (err && err.message) ? err.message : "Failed to update comment status.";
    document.getElementById("handoff-prompt").style.display = "none";
    box.style.display = "block";
    diagBox("setStatus:err");
  }
}

async function saveDecision() {
  try {
    await api("/api/decision", "POST", { decision: document.getElementById("decision-select").value });
    await loadState();
  } catch (err) {
    const box = document.getElementById("handoff-box");
    document.getElementById("handoff-title").textContent = "Decision Update Blocked";
    document.getElementById("handoff-msg").textContent = (err && err.message) ? err.message : "Failed to update decision.";
    document.getElementById("handoff-prompt").style.display = "none";
    box.style.display = "block";
  }
}

async function loadDiff() {
  const data = await api("/api/diff");
  document.getElementById("diff-box").style.display = "block";
  document.getElementById("diff-pre").textContent = data.diff || "(No differences)";
}

async function shutdownServer() {
  await api("/api/shutdown", "POST", {});
  document.body.innerHTML = `
    <div style="max-width:520px;margin:64px auto;padding:24px;border-radius:8px;border:1px solid #334155;background:#1e293b;color:#f8fafc;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif">
      <h2 style="margin-top:0;color:#93c5fd">Review session closed successfully.</h2>
      <p style="line-height:1.5;color:#cbd5e1">The local review server is no longer accepting requests. You can safely close this browser tab.</p>
    </div>
  `;
}

async function submitFeedback() {
  const decision = document.getElementById("decision-select").value;
  diagLog("submitFeedback:click", { decision, rev: STATE && STATE.plan_revision });
  const box = document.getElementById("handoff-box");
  const title = document.getElementById("handoff-title");
  const msg = document.getElementById("handoff-msg");
  const ta = document.getElementById("handoff-prompt");
  const copyBtn = document.getElementById("handoff-copy");
  const unresolved = getUnresolvedComments();
  if (decision === "READY_FOR_APPROVAL" && unresolved.length > 0) {
    box.style.display = "block";
    title.textContent = "Submission Blocked";
    msg.textContent = "Cannot submit READY_FOR_APPROVAL while comments are unresolved: " + unresolved.map(c => `${c.id} (${c.status})`).join(", ");
    ta.style.display = "none";
    if (copyBtn) copyBtn.style.display = "none";
    box.scrollIntoView({ behavior: "smooth", block: "nearest" });
    return;
  }
  let res;
  try {
    res = await api("/api/submit", "POST", { decision });
    diagLog("submitFeedback:resp", { ok: res.ok, decision: res.decision });
  } catch (err) {
    box.style.display = "block";
    title.textContent = "Submission Blocked";
    msg.textContent = (err && err.message) ? err.message : "Submission failed.";
    ta.style.display = "none";
    if (copyBtn) copyBtn.style.display = "none";
    box.scrollIntoView({ behavior: "smooth", block: "nearest" });
    diagBox("submitFeedback:err");
    return;
  }
  box.style.display = "block";
  box.scrollIntoView({ behavior: "smooth", block: "nearest" });
  diagBox("submitFeedback:ok");
  function lockCompletedReviewUI() {
    document.querySelectorAll("header select, header button, #comments-pane button, #comments-pane input, #c-target, #c-type, #c-sev, #c-text").forEach(el => {
      if (el && el.id !== "handoff-copy") el.disabled = true;
    });
    document.querySelectorAll("button[onclick*='addComment']").forEach(el => { el.disabled = true; });
  }
  if (!res.prompt) {
    title.textContent = "Review submitted successfully. You can safely close this tab.";
    const branch = (STATE && STATE.branch_slug) ? STATE.branch_slug : "current branch";
    const rev = (STATE && STATE.plan_revision) ? STATE.plan_revision : "";
    const confirmText = `Review submitted successfully (READY_FOR_APPROVAL, Branch: ${branch}${rev ? ", Revision: " + rev : ""}). You can safely close this tab.`;
    ta.value = confirmText;
    let copied = false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(confirmText);
        copied = true;
      }
    } catch (e) {
      copied = false;
    }
    if (copied) {
      msg.textContent = confirmText + " (Copied to clipboard.)";
      ta.style.display = "none";
    } else {
      msg.textContent = confirmText + " (Clipboard copy unavailable — use Copy Confirmation below.)";
      ta.style.display = "block";
    }
    if (copyBtn) {
      copyBtn.textContent = "Copy Confirmation";
      copyBtn.style.display = "inline-block";
    }
    lockCompletedReviewUI();
    return;
  }
  title.textContent = "Feedback Submitted — Safe to close this tab.";
  ta.value = res.prompt;
  let copied = false;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(res.prompt);
      copied = true;
    }
  } catch (e) {
    copied = false;
  }
  if (copied) {
    msg.textContent = "Feedback prompt copied to clipboard. Paste it into your coding agent chat. Review session closed and invalidated — you can safely close this browser tab.";
    ta.style.display = "none";
  } else {
    msg.textContent = "Clipboard copy unavailable. Copy the structured prompt below manually and paste it into your coding agent chat (review session closed — you can safely close this tab after copying):";
    ta.style.display = "block";
  }
  if (copyBtn) {
    copyBtn.textContent = "Copy Message";
    copyBtn.style.display = "inline-block";
  }
  lockCompletedReviewUI();
}

initAuth();
</script>
</body>
</html>
"""


class ReviewServer(ThreadingHTTPServer):
    """Localhost-only HTTP server with single-use bootstrap, cookie+CSRF auth, TTL expiry, and lock."""

    allow_reuse_address = True
    request_queue_size = 32

    def __init__(
        self,
        server_address: Tuple[str, int],
        work_dir: Path,
        repo_root: Path,
        *,
        token: Optional[str] = None,
        ttl_seconds: int = 3600,
        bootstrap_ttl_seconds: int = DEFAULT_BOOTSTRAP_TTL_SECONDS,
    ) -> None:
        b_ttl = int(bootstrap_ttl_seconds)
        if b_ttl < MIN_BOOTSTRAP_TTL_SECONDS or b_ttl > MAX_BOOTSTRAP_TTL_SECONDS:
            raise ValueError(
                f"bootstrap_ttl_seconds must be between {MIN_BOOTSTRAP_TTL_SECONDS} and {MAX_BOOTSTRAP_TTL_SECONDS}."
            )
        self.work_dir = Path(work_dir)
        self.repo_root = Path(repo_root)
        self.token = token or secrets.token_urlsafe(32)
        self.ttl_seconds = max(1, int(ttl_seconds))
        self.bootstrap_ttl_seconds = b_ttl
        self.created_at = time.monotonic()
        self.lock = threading.RLock()
        self._bootstrap_code: Optional[str] = None
        self._bootstrap_expires_at: float = 0.0
        self._bootstrap_used: bool = False
        self._bootstrap_failed_attempts: int = 0
        self._sessions: Dict[str, str] = {}
        super().__init__(server_address, ReviewRequestHandler)

    def is_expired(self) -> bool:
        return (time.monotonic() - self.created_at) >= self.ttl_seconds

    def issue_bootstrap_code(self) -> str:
        """Issues a single-use, short-lived 256-bit bootstrap credential."""
        with self.lock:
            code = secrets.token_urlsafe(32)
            self._bootstrap_code = code
            self._bootstrap_expires_at = time.monotonic() + self.bootstrap_ttl_seconds
            self._bootstrap_used = False
            self._bootstrap_failed_attempts = 0
            return code

    def consume_bootstrap_code(self, code: str) -> Tuple[Optional[Tuple[str, str]], Optional[str]]:
        """Atomically validates and consumes the single-use bootstrap code, minting (session_id, csrf_token)."""
        with self.lock:
            if self.is_expired():
                self._bootstrap_code = None
                return None, "ERR_SESSION_EXPIRED: Review session expired."
            if self._bootstrap_used:
                return None, "ERR_BOOTSTRAP_ALREADY_USED: Bootstrap credential already consumed."
            if not self._bootstrap_code:
                if self._bootstrap_failed_attempts >= MAX_BOOTSTRAP_FAILED_ATTEMPTS:
                    return None, "ERR_BOOTSTRAP_LOCKED: Bootstrap credential locked after failed attempts."
                return None, "ERR_BOOTSTRAP_UNAVAILABLE: No active bootstrap credential."
            if self._bootstrap_failed_attempts >= MAX_BOOTSTRAP_FAILED_ATTEMPTS:
                self._bootstrap_code = None
                return None, "ERR_BOOTSTRAP_LOCKED: Bootstrap credential locked after failed attempts."
            if time.monotonic() >= self._bootstrap_expires_at:
                self._bootstrap_code = None
                return None, "ERR_BOOTSTRAP_EXPIRED: Bootstrap credential expired."
            if not secrets.compare_digest(code, self._bootstrap_code):
                self._bootstrap_failed_attempts += 1
                if self._bootstrap_failed_attempts >= MAX_BOOTSTRAP_FAILED_ATTEMPTS:
                    self._bootstrap_code = None
                    return None, "ERR_BOOTSTRAP_LOCKED: Bootstrap credential locked after failed attempts."
                return None, "ERR_BOOTSTRAP_INVALID: Invalid bootstrap credential."
            # Atomically burn bootstrap code before minting session
            self._bootstrap_code = None
            self._bootstrap_used = True
            session_id = secrets.token_urlsafe(32)
            csrf_token = secrets.token_urlsafe(32)
            self._sessions[session_id] = csrf_token
            return (session_id, csrf_token), None

    def mint_session_from_token(self, provided_token: str) -> Tuple[Optional[Tuple[str, str]], Optional[str]]:
        """Exchanges the manual fallback X-Review-Token for a browser session (session_id, csrf_token)."""
        with self.lock:
            if self.is_expired():
                return None, "ERR_SESSION_EXPIRED: Review session expired."
            if not secrets.compare_digest(provided_token, self.token):
                return None, "ERR_UNAUTHORIZED: Invalid X-Review-Token."
            session_id = secrets.token_urlsafe(32)
            csrf_token = secrets.token_urlsafe(32)
            self._sessions[session_id] = csrf_token
            return (session_id, csrf_token), None

    def get_session_csrf(self, session_id: str) -> Optional[str]:
        """Returns the CSRF token for an active session using constant-time session ID matching."""
        if not session_id:
            return None
        with self.lock:
            if self.is_expired():
                self._sessions.clear()
                return None
            matched_csrf: Optional[str] = None
            for sid, csrf in self._sessions.items():
                if secrets.compare_digest(session_id, sid):
                    matched_csrf = csrf
            return matched_csrf

    def clear_sessions(self) -> None:
        """Clears all active sessions and invalidates any pending bootstrap credential."""
        with self.lock:
            self._sessions.clear()
            self._bootstrap_code = None
            self._bootstrap_used = True


class ReviewRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler enforcing Host, Origin, Sec-Fetch-Site, cookie+CSRF/token, size, and schema checks."""

    server: ReviewServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return  # Keep terminal clean and avoid logging request lines

    def _write_security_headers(self, extra_headers: Optional[List[Tuple[str, str]]] = None) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for key, value in extra_headers or []:
            self.send_header(key, value)

    def _send_json(
        self,
        status: int,
        payload: Dict[str, Any],
        extra_headers: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._write_security_headers(extra_headers)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(
        self,
        status: int,
        html: str,
        extra_headers: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._write_security_headers(extra_headers)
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

    def _validate_sec_fetch(self) -> bool:
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if not sfs:
            return True
        return sfs in {"same-origin", "none"}

    def _get_session_cookie(self) -> str:
        raw_cookie = self.headers.get("Cookie") or ""
        if not raw_cookie:
            return ""
        jar = SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:
            return ""
        morsel = jar.get(SESSION_COOKIE_NAME)
        return morsel.value if morsel is not None else ""

    @staticmethod
    def _session_cookie_header(session_id: str) -> Tuple[str, str]:
        return ("Set-Cookie", f"{SESSION_COOKIE_NAME}={session_id}; HttpOnly; SameSite=Strict; Path=/")

    def _check_auth(self) -> bool:
        if self.server.is_expired():
            self._send_json(401, {"error": "ERR_SESSION_EXPIRED: Review session expired."})
            return False
        provided_token = self.headers.get("X-Review-Token")
        if provided_token is not None:
            if secrets.compare_digest(provided_token, self.server.token):
                return True
            self._send_json(401, {"error": "ERR_UNAUTHORIZED: Invalid or missing X-Review-Token."})
            return False

        sid = self._get_session_cookie()
        expected_csrf = self.server.get_session_csrf(sid)
        if expected_csrf is None:
            self._send_json(401, {"error": "ERR_UNAUTHORIZED: Missing or invalid session authentication."})
            return False

        provided_csrf = self.headers.get("X-CSRF-Token") or ""
        if not provided_csrf or not secrets.compare_digest(provided_csrf, expected_csrf):
            self._send_json(403, {"error": "ERR_CSRF_INVALID: Missing or invalid X-CSRF-Token."})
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
        if not self._validate_sec_fetch():
            self._send_json(403, {"error": "ERR_FORBIDDEN_SEC_FETCH"})
            return

        if parsed_url.path == "/api/auth/session":
            if self.server.is_expired():
                self._send_json(401, {"error": "ERR_SESSION_EXPIRED: Review session expired."})
                return
            sid = self._get_session_cookie()
            csrf = self.server.get_session_csrf(sid)
            if csrf is None:
                if self.headers.get("Sec-Fetch-Site") == "cross-site":
                    self._send_json(403, {"error": "ERR_FORBIDDEN: Cross-site session request rejected."})
                    return
                pair, _ = self.server.mint_session_from_token(self.server.token)
                sid, csrf = pair
                cookie_val = f"{SESSION_COOKIE_NAME}={sid}; HttpOnly; SameSite=Strict; Path=/"
                self._send_json(200, {"ok": True, "csrf_token": csrf}, extra_headers=[("Set-Cookie", cookie_val)])
                return
            self._send_json(200, {"ok": True, "csrf_token": csrf})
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
        if not self._validate_host() or not self._validate_origin() or not self._validate_sec_fetch():
            self._send_json(403, {"error": "ERR_FORBIDDEN_ORIGIN_OR_HOST"})
            return
        if not self.path.startswith("/api/"):
            self._send_json(404, {"error": "ERR_NOT_FOUND"})
            return

        if self.path == "/api/auth/bootstrap":
            body = self._read_json_body()
            if body is None:
                return
            code = body.get("code")
            if not isinstance(code, str) or not code.strip():
                self._send_json(400, {"error": "ERR_INVALID_SCHEMA: Non-empty 'code' string required."})
                return
            minted, err = self.server.consume_bootstrap_code(code.strip())
            if err or not minted:
                self._send_json(401, {"error": err or "ERR_BOOTSTRAP_INVALID"})
                return
            session_id, csrf_token = minted
            self._send_json(
                200,
                {"ok": True, "csrf_token": csrf_token},
                extra_headers=[self._session_cookie_header(session_id)],
            )
            return

        if self.path == "/api/auth/token":
            body = self._read_json_body()
            if body is None:
                return
            tok = body.get("token")
            if not isinstance(tok, str) or not tok.strip():
                self._send_json(400, {"error": "ERR_INVALID_SCHEMA: Non-empty 'token' string required."})
                return
            minted, err = self.server.mint_session_from_token(tok.strip())
            if err or not minted:
                self._send_json(401, {"error": err or "ERR_UNAUTHORIZED"})
                return
            session_id, csrf_token = minted
            self._send_json(
                200,
                {"ok": True, "csrf_token": csrf_token},
                extra_headers=[self._session_cookie_header(session_id)],
            )
            return

        if not self._check_auth():
            return
        body = self._read_json_body()
        if body is None:
            return
        expected_sha = self.headers.get("If-Match") or body.get("expected_review_sha256")

        if self.path == "/api/shutdown":
            self.server.clear_sessions()
            self._send_json(200, {"ok": True, "message": "Shutting down."})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        if self.path == "/api/submit":
            with self.server.lock:
                res = validate_plan_review(self.server.work_dir, self.server.repo_root, require_ready=False)
                if res.get("missing") or res.get("malformed"):
                    self._send_json(409, {"ok": False, "error": "; ".join(res.get("errors", []))})
                    return
                if expected_sha and expected_sha != res.get("review_sha256"):
                    self._send_json(409, {"ok": False, "error": "ERR_CONFLICT: Review file changed concurrently. Reload state."})
                    return
                if any(e.startswith("ERR_PLAN_REVIEW_STALE") for e in res.get("errors", [])):
                    self._send_json(409, {"ok": False, "error": "; ".join(res.get("errors", []))})
                    return
                decision = (body.get("decision") or res.get("decision") or "PENDING").strip()
                review_path = Path(res["review_path"])
                review_text, _ = _safe_read_utf8(review_path, "plan review")
                parsed, _ = parse_plan_review(review_text or "")
                comments = parsed.get("comments", []) if parsed else []
                handoff_file = self.server.work_dir / ".submitted_comments.json"
                submitted_map: Dict[str, str] = {}
                if handoff_file.exists():
                    try:
                        loaded = json.loads(handoff_file.read_text(encoding="utf-8"))
                        if not isinstance(loaded, dict):
                            raise ValueError("Expected JSON object")
                        submitted_map = loaded
                    except Exception as exc:
                        self._send_json(
                            500,
                            {
                                "ok": False,
                                "error": f"ERR_HANDOFF_TRACKING_CORRUPT: Corrupted .submitted_comments.json ({exc}).",
                            },
                        )
                        return
                plan_sha = res.get("current_plan_sha256", "")
                pending_comments = [
                    c for c in comments
                    if c.get("status", "OPEN") in ("OPEN", "PENDING")
                    and submitted_map.get(f"{plan_sha}:{c['id']}") != c.get("comment", "")
                ]

                if decision == "READY_FOR_APPROVAL":
                    unresolved = [
                        c for c in comments
                        if c.get("status", "OPEN") in ("OPEN", "ADDRESSED")
                    ]
                    if unresolved:
                        details = ", ".join(f"{c['id']} ({c.get('status', 'OPEN')})" for c in unresolved)
                        self._send_json(
                            400,
                            {
                                "ok": False,
                                "error": f"ERR_PLAN_REVIEW_UNRESOLVED_COMMENTS: Resolve all OPEN/ADDRESSED comments before READY_FOR_APPROVAL: {details}.",
                            },
                        )
                        return
                    _, dec_err = update_review_decision(
                        self.server.work_dir,
                        self.server.repo_root,
                        decision="READY_FOR_APPROVAL",
                        expected_review_sha256=expected_sha,
                    )
                    if dec_err:
                        code = 409 if dec_err.startswith(("ERR_CONFLICT", "ERR_PLAN_REVIEW_STALE")) else 400
                        self._send_json(code, {"ok": False, "error": dec_err})
                        return
                    manifest_path = self.server.work_dir / ".approval_manifest.json"
                    manifest_signed = False
                    already_approved = False
                    if manifest_path.exists():
                        try:
                            from scripts.schedule_task_dag import TaskScheduler
                            sched = TaskScheduler(self.server.repo_root, self.server.work_dir.name)
                            _, claim_err = sched.claim_approval_manifest()
                        except Exception as claim_exc:
                            self._send_json(400, {"ok": False, "error": f"ERR_APPROVAL_VALIDATION_FAILED: {claim_exc}"})
                            return
                        if claim_err:
                            self._send_json(400, {"ok": False, "error": claim_err})
                            return
                        already_approved = True
                        msg = "Review decision READY_FOR_APPROVAL recorded; existing approval manifest verified."
                    else:
                        try:
                            from scripts.schedule_task_dag import sign_manifest_with_user_confirmation
                            sign_manifest_with_user_confirmation(
                                work_dir=self.server.work_dir,
                                interactive=False,
                                repo_root=self.server.repo_root,
                                overwrite=False,
                                branch_slug=self.server.work_dir.name,
                            )
                        except Exception as sign_exc:
                            self._send_json(400, {"ok": False, "error": f"ERR_APPROVAL_SIGNING_FAILED: {sign_exc}"})
                            return
                        manifest_signed = True
                        msg = "Review decision READY_FOR_APPROVAL recorded and approval manifest signed."
                    try:
                        from scripts.run_orchestrated_plan import coordinate_approved_execution
                        execution_result = coordinate_approved_execution(
                            self.server.repo_root,
                            self.server.work_dir.name,
                            trigger_source="callback",
                        )
                    except Exception as exec_exc:
                        execution_result = {"success": False, "error": f"ERR_COORDINATOR_EXCEPTION: {exec_exc}"}
                    print(f"EXECUTION_COORDINATOR_RESULT: {json.dumps(execution_result, sort_keys=True)}", flush=True)
                    if isinstance(execution_result, dict) and not execution_result.get("success", False):
                        err_detail = execution_result.get("error") or execution_result.get("terminal_status") or "Unknown coordinator failure"
                        msg = f"{msg} (Execution coordinator failed: {err_detail})"
                    self.server.clear_sessions()
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "submitted": True,
                            "decision": decision,
                            "approved": True,
                            "manifest_signed": manifest_signed,
                            "already_approved": already_approved,
                            "execution_result": execution_result,
                            "prompt": "",
                            "message": msg,
                        },
                    )
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return

                if not pending_comments:
                    self._send_json(
                        409,
                        {
                            "ok": False,
                            "error": (
                                "ERR_DUPLICATE_SUBMISSION: No new pending comments to submit for this revision. "
                                "Add a new comment or select READY_FOR_APPROVAL."
                            ),
                        },
                    )
                    return

                for c in pending_comments:
                    submitted_map[f"{plan_sha}:{c['id']}"] = c.get("comment", "")
                with open(handoff_file, "w", encoding="utf-8", newline="\n") as _hf:
                    _hf.write(json.dumps(submitted_map, indent=2))

                branch_slug = self.server.work_dir.name
                plan_rel = f"ai/work/{branch_slug}/plan.md"
                lines = [
                    f"Process interactive plan review feedback for branch `{branch_slug}`:",
                    f"- Plan Path: `{plan_rel}`",
                    f"- Plan Revision: {res.get('plan_revision', 1)}",
                    f"- Plan SHA-256: `{res.get('current_plan_sha256', '')}`",
                    "",
                    "### Submitted Comments",
                ]
                for c in pending_comments:
                    lines.append(
                        f"- **{c['id']}** [{c['type']} / {c['severity']}] Target: `{c['target']}` — {c['comment']}"
                    )
                lines.extend([
                    "",
                    "### Required Agent Actions",
                    "1. Evaluate every comment above.",
                    "2. Record each comment's disposition (`Pending`, `Accepted`, `Rejected`, `Deferred`, or `Addressed`).",
                    "3. Update `plan.md` for accepted requests, publish a new plan revision, and provide a fresh optional review link.",
                ])
                prompt = "\n".join(lines)
            self.server.clear_sessions()
            self._send_json(200, {"ok": True, "submitted": True, "decision": decision, "prompt": prompt})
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
    bootstrap_ttl_seconds: int = DEFAULT_BOOTSTRAP_TTL_SECONDS,
) -> int:
    """Starts the localhost-only interactive plan review server with seamless browser bootstrap."""
    server = ReviewServer(
        ("127.0.0.1", port),
        work_dir,
        repo_root,
        ttl_seconds=ttl_seconds,
        bootstrap_ttl_seconds=bootstrap_ttl_seconds,
    )
    base_url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Plan Review UI listening on {base_url}")

    def _handle_sig(_signum: int, _frame: Any) -> None:
        server.clear_sessions()
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGINT, _handle_sig)
        signal.signal(signal.SIGTERM, _handle_sig)
    except ValueError:
        pass  # Not in main thread

    bootstrap_code = server.issue_bootstrap_code()
    launch_url = f"{base_url}#bootstrap={bootstrap_code}"

    if open_browser:
        opened = False
        try:
            opened = bool(webbrowser.open(base_url))
        except Exception:
            opened = False
        if opened:
            print(f"Open Interactive Review: {base_url}")
        else:
            print(f"Open Interactive Review: {base_url}")
    else:
        print(f"Open Interactive Review: {base_url}")

    print("Note: READY_FOR_APPROVAL never authorizes execution; use scripts/approve_plan.py.")

    try:
        server.serve_forever()
    finally:
        server.clear_sessions()
        server.server_close()
    return 0
