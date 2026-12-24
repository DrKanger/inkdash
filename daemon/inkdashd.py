#!/usr/bin/env python3
"""InkDash daemon: collect coding-agent session states, serve them over LAN HTTP.

Stdlib only, Python 3.9+. Companion modules: inkdash_hook.py (native hooks),
inkdash_metadata.py (Codex title/archive sync).

Subcommands:
  serve                 run the HTTP daemon (default)
  report ...            push a generic status event
  hook-claude           read a Claude Code hook JSON on stdin and push it
  hook-codex            read a Codex notify JSON on stdin and push it
  install-hooks         merge InkDash hooks into ~/.claude/settings.json
  show                  print config (token, LAN url)
  ips                   list interface addresses (WiFi / Bluetooth PAN)
  token reset           regenerate the auth token
"""
import argparse
import hashlib
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import zlib
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "inkdash"
CONFIG_FILE = CONFIG_DIR / "config.json"
DEFAULT_PORT = 7788
# 去掉 0/O、1/l/I 等易混字符；8 位小写字母+数字，方便电纸书手输
TOKEN_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def make_token():
    return "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(8))
STALE_AFTER = 90          # running -> stale when no event for this long
SESSION_TTL = 6 * 3600    # drop done/stale sessions after this
VALID_STATUS = {"running", "waiting_input", "done", "stale", "idle"}
DAEMON_PATH = Path(__file__).resolve()

CLAUDE_EVENTS = ["SessionStart", "UserPromptSubmit", "PreToolUse",
                 "Notification", "Stop", "SessionEnd"]

# Codex 0.177.4 native events and their additional displayable fields.
CODEX_HOOK_FIELDS = {
    "SessionStart": ("session_source",),
    "UserPromptSubmit": (),
    "PreModelRequest": ("thread_id", "request_kind", "request_id", "attempt_number"),
    "PostModelRequest": ("thread_id", "request_kind", "request_id", "attempt_number", "model_request_status"),
    "PreToolUse": ("tool_name", "tool_call_id", "parent_tool_call_id"),
    "PermissionRequest": ("tool_name",),
    "PostToolUse": ("tool_name", "tool_call_id", "parent_tool_call_id"),
    "PreCompact": ("compact_trigger",),
    "PostCompact": ("compact_trigger",),
    "SubagentStart": (),
    "SubagentStop": ("stop_hook_active",),
    "Stop": ("stop_hook_active",),
    "Interrupt": (),
    "SessionEnd": ("termination_reason",),
}
CODEX_COMMON_FIELDS = ("model", "turn_id", "permission_mode", "agent_id", "agent_type")


def load_config():
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE) as f:
            cfg = json.load(f)
        cfg.setdefault("token", make_token())
        cfg.setdefault("host", "0.0.0.0")
        cfg.setdefault("port", DEFAULT_PORT)
        return cfg
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    cfg = {"token": make_token(), "host": "0.0.0.0", "port": DEFAULT_PORT}
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(CONFIG_FILE, 0o600)
    return cfg


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def excerpt(text, limit=60):
    text = " ".join(str(text or "").split())
    return text[:limit] + ("…" if len(text) > limit else "")


# ---------------------------------------------------------------- normalization

def normalize_claude(p):
    name = p.get("hook_event_name", "")
    sid = "claude-" + str(p.get("session_id", "unknown"))[:8]
    project = os.path.basename(p.get("cwd") or "") or "?"
    if name == "SessionStart":
        return sid, "claude-code", project, "running", "会话开始"
    if name == "UserPromptSubmit":
        return sid, "claude-code", project, "running", "正在处理请求"
    if name == "PreToolUse":
        tool = debug_fields({"tool_name": p.get("tool_name")}).get("tool_name")
        return sid, "claude-code", project, "running", f"工具: {tool}" if tool else "正在调用工具"
    if name == "Notification":
        return sid, "claude-code", project, "waiting_input", "需要确认"
    if name == "Stop":
        return sid, "claude-code", project, "done", "回合结束"
    if name == "SessionEnd":
        return sid, "claude-code", project, "ended", ""
    return None


def normalize_codex(p):
    # Legacy notify and the native hook refer to the same Codex thread.
    thread_id = p.get("thread-id")
    if not isinstance(thread_id, str) or not thread_id or p.get("type") != "agent-turn-complete":
        return None
    project = os.path.basename(p.get("cwd") or "") or "本机会话"
    return "codex-live-" + thread_id, "codex", project, "done", "回合结束"


def normalize_event(ev):
    """Return (sid, harness, project, status, detail) or None."""
    if not isinstance(ev, dict):
        return None
    src = ev.get("source", "generic")
    payload = ev.get("payload") or {}
    if not isinstance(payload, dict):
        return None
    if src == "claude-code":
        return normalize_claude(payload)
    if src == "codex":
        return normalize_codex(payload)
    status = ev.get("status", "running")
    if not isinstance(status, str) or (status not in VALID_STATUS and status not in ("ended", "hook_only")):
        return None
    harness = ev.get("harness", "generic")
    sid = ev.get("session_id") or "{}-{}".format(harness, ev.get("project", "default"))
    project = ev.get("project", "default")
    if not all(isinstance(v, str) for v in (sid, harness, project)):
        return None
    return sid, harness, project, status, excerpt(ev.get("detail"), 80)


# Only structured, bounded metadata may enter the debug snapshot.
DEBUG_IDENTIFIERS = ("event", "model", "tool_name", "tool_call_id", "termination_reason", "request_kind",
                     "turn_id", "thread_id", "permission_mode", "agent_id", "agent_type", "session_source",
                     "request_id", "model_request_status", "parent_tool_call_id", "compact_trigger")
DEBUG_COUNTS = ("step_index", "workspace_count", "attempt_number")
DEBUG_FLAGS = ("fully_idle", "tool_failed", "stop_hook_active")


def debug_fields(values):
    if not isinstance(values, dict):
        return {}
    fields = {k: values[k] for k in DEBUG_IDENTIFIERS
              if isinstance(values.get(k), str) and re.fullmatch(r"[A-Za-z0-9_.:+/-]{1,160}", values[k])
              and ("/" not in values[k] or (k == "model" and values[k].count("/") == 1
                   and not values[k].startswith("/") and "/.." not in values[k]))}
    fields.update({k: values[k] for k in DEBUG_COUNTS
                   if type(values.get(k)) is int and 0 <= values[k] <= 2**31 - 1})
    fields.update({k: values[k] for k in DEBUG_FLAGS if isinstance(values.get(k), bool)})
    return fields


# ---------------------------------------------------------------------- store

class Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}
        self.version = 0
        self.debug_updates = 0
        self.done_today = {"date": time.strftime("%Y-%m-%d"), "count": 0}

    def apply(self, ev):
        norm = normalize_event(ev)
        if not norm:
            return False
        sid, harness, project, status, detail = norm
        diagnostics = debug_fields(ev.get("diagnostics"))
        event_name = diagnostics.get("event")
        native_codex = (harness == "codex" and ev.get("source", "generic") == "generic"
                        and event_name in CODEX_HOOK_FIELDS)
        hook_only = status == "hook_only"
        if hook_only and not native_codex:
            return False
        with self.lock:
            key = (harness, sid)
            if status == "ended":
                if self.sessions.pop(key, None) is not None:
                    self.version += 1
                return True
            old = self.sessions.get(key)
            now = time.time()
            # Diagnostic hooks must not refresh the live board's staleness clock.
            if hook_only:
                status, detail, project = ((old["status"], old["detail"], old["project"]) if old else
                                           ("idle", "仅收到 Hook 诊断", project))
            debug_only = hook_only and (old is None or old["debug_only"])
            sess = {
                "id": sid,
                "harness": harness,
                "project": project,
                "status": status,
                "detail": detail,
                "title": (old or {}).get("title", ""),
                "root_id": (old or {}).get("root_id"),
                "archived": (old or {}).get("archived"),
                "diagnostics": dict((old or {}).get("diagnostics", {})),
                "started_at": old["started_at"] if old else now,
                "updated_at": old["updated_at"] if hook_only and not debug_only else now,
                "turns": (old["turns"] if old else 0) + int(not hook_only and status == "running"),
                "debug_only": debug_only,
                "codex_hooks": (old or {}).get("codex_hooks", {}),
                "codex_latest_hook": (old or {}).get("codex_latest_hook"),
            }
            if ev.get("source", "generic") == "generic":
                self._set_metadata(sess, ev)
                root_id = ev.get("root_id")
                if isinstance(root_id, str) and root_id.strip():
                    sess["root_id"] = root_id
                sess["diagnostics"].update(diagnostics)
            elif ev.get("source") == "claude-code":
                payload = ev["payload"]
                sess["diagnostics"].update(debug_fields({"event": payload.get("hook_event_name"),
                                                           "tool_name": payload.get("tool_name")}))
            elif ev.get("source") == "codex":
                sess["diagnostics"]["event"] = "agent-turn-complete"
            if native_codex:
                hooks = sess["codex_hooks"]
                keys = CODEX_COMMON_FIELDS + CODEX_HOOK_FIELDS[event_name]
                hooks[event_name] = {
                    "received_at": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
                    "count": hooks.get(event_name, {}).get("count", 0) + 1,
                    "fields": {k: diagnostics[k] for k in keys if k in diagnostics},
                }
                sess["codex_latest_hook"] = event_name
            if not hook_only and status == "done" and (not old or old["status"] != "done"):
                today = time.strftime("%Y-%m-%d")
                if self.done_today["date"] != today:
                    self.done_today = {"date": today, "count": 0}
                self.done_today["count"] += 1
            self.sessions[key] = sess
            if hook_only:
                self.debug_updates += 1
            else:
                self.version += 1
        return True

    @staticmethod
    def _set_metadata(session, values):
        changed = False
        for field, kind in (("title", str), ("archived", bool)):
            value = values.get(field)
            if isinstance(value, kind):
                value = excerpt(value, 120) if field == "title" else value
                if session[field] != value:
                    session[field] = value
                    changed = True
        return changed

    def live_ids(self, harness, prefix):
        with self.lock:
            return {sid[len(prefix):] for h, sid in self.sessions if h == harness and sid.startswith(prefix)}

    def update_metadata(self, harness, by_id):
        with self.lock:
            for sid, values in by_id.items():
                session = self.sessions.get((harness, sid))
                if session is not None and self._set_metadata(session, values):
                    if session["debug_only"]:
                        self.debug_updates += 1
                    else:
                        self.version += 1

    def snapshot(self, debug=False):
        now = time.time()
        with self.lock:
            for key, session in list(self.sessions.items()):
                if (session["status"] in ("done", "stale", "running", "idle")
                        and now - session["updated_at"] > SESSION_TTL):
                    del self.sessions[key]
            sessions = []
            counts = {"running": 0, "waiting": 0, "stale": 0}
            for s in sorted(self.sessions.values(), key=lambda v: v["updated_at"], reverse=True):
                root = self.sessions.get((s["harness"], s["root_id"]))
                if s["archived"] or (root and root["archived"]) or (s["debug_only"] and not debug):
                    continue
                status = s["status"]
                if status == "running" and now - s["updated_at"] > STALE_AFTER:
                    status = "stale"
                if status == "running":
                    counts["running"] += 1
                elif status == "waiting_input":
                    counts["waiting"] += 1
                elif status == "stale":
                    counts["stale"] += 1
                sessions.append({
                    "id": s["id"],
                    "root_id": s["root_id"],
                    "harness": s["harness"],
                    "project": s["project"],
                    "title": s["title"],
                    "status": status,
                    "detail": s["detail"],
                    "turns": s["turns"],
                    "elapsed_s": int(now - s["started_at"]),
                    "updated_at": datetime.fromtimestamp(s["updated_at"]).astimezone().isoformat(timespec="seconds"),
                })
                if debug:
                    sessions[-1].update({
                        "reported_status": None if s["debug_only"] else s["status"],
                        "archive_status": s["archived"],
                        "started_at": datetime.fromtimestamp(s["started_at"]).astimezone().isoformat(timespec="seconds"),
                        "seconds_since_event": int(now - s["updated_at"]),
                        "diagnostics": dict(s["diagnostics"]),
                    })
                    if s["harness"] == "codex":
                        sessions[-1].update(codex_hooks=dict(s["codex_hooks"]),
                                            codex_latest_hook=s["codex_latest_hook"])
            priority = {"waiting_input": 0, "running": 1, "done": 2, "idle": 3, "stale": 4}
            ordered = sorted(sessions, key=lambda v: priority[v["status"]])
            today = time.strftime("%Y-%m-%d")
            done = self.done_today["count"] if self.done_today["date"] == today else 0
            state = {
                "version": self.version + (self.debug_updates if debug else 0),
                "summary": {"running": counts["running"], "waiting": counts["waiting"],
                            "stale": counts["stale"], "done_today": done},
                "sessions": ordered,
            }
            if debug:
                state["settings"] = {"stale_after_s": STALE_AFTER, "session_ttl_s": SESSION_TTL}
        return state


STORE = Store()


# ------------------------------------------------------------- server-side UI

CSS = """
*{box-sizing:border-box}
body{margin:0;background:#fff;color:#000;font-family:sans-serif;-webkit-text-size-adjust:100%}
header{padding:12px 14px 10px;border-bottom:3px solid #000}
h1{font-size:21px;margin:0;letter-spacing:1px}
#sub{font-size:11px;margin-top:4px}
#err{display:none;background:#000;color:#fff;padding:6px 14px;font-weight:700;font-size:14px}
#root{padding:12px 12px 4px}
nav{display:flex;border-top:2px solid #000;margin-top:8px}
nav a{flex:1;text-align:center;padding:9px 0;font-size:13px;font-weight:700;text-decoration:none;color:#000;border-right:1px solid #000}
nav a:last-child{border-right:0}
nav a.on{background:#000;color:#fff}
.chip,.project-tag{display:inline-block;border:1px solid currentColor;padding:1px 6px;border-radius:3px;font-size:12px;line-height:1.4;font-weight:700}
.project-tag{background:#eee;color:#111;max-width:100%;overflow-wrap:anywhere}
.meta{font-size:12px;white-space:nowrap}
.lg{width:27px;height:27px;flex:none;object-fit:contain}
.harness{display:inline-flex;gap:6px;align-items:center;font:800 16px/1.2 system-ui,sans-serif;overflow-wrap:anywhere}
.identity,.session-name{display:flex;align-items:center;gap:6px 8px;flex-wrap:wrap;min-width:0}
.session-id{display:inline-block;font:600 11px/1.4 ui-monospace,monospace;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;border:1px solid #666;border-radius:3px;padding:0 4px}
.children{grid-column:1/-1;font:12px/1.4 system-ui,sans-serif;border-inline-start:2px solid #999;padding-inline-start:8px;margin-inline-start:5px;min-width:0;display:flex;gap:4px 8px;align-items:center;flex-wrap:wrap}
.child-chip{display:inline-flex;align-items:center;gap:3px;min-width:0;max-width:100%;white-space:nowrap}
.child-chip .child-status{font-weight:700}
.child-chip.urgent .child-status{background:#000;color:#fff;padding:0 3px;border-radius:2px}
.children details{max-width:100%}
.children summary{cursor:pointer;width:max-content}
.more-children{display:flex;flex-wrap:wrap;gap:4px 8px;margin-top:4px}
.session-title{font-size:19px;font-weight:750;overflow-wrap:anywhere;min-width:0}
.detail{font-size:14px;line-height:1.4;overflow-wrap:anywhere}
.session{display:grid;gap:4px 14px;align-items:center;padding:8px 10px;min-width:0}
.session.wait .chip{background:#000;color:#fff;border-color:#000}
.session.wait{box-shadow:inset 4px 0 #000}
.session .identity{grid-column:1;grid-row:1}
.card{border:1px solid #000;margin-bottom:7px}
.card{grid-template-columns:minmax(0,1fr) auto}
.card .detail{grid-column:1/-1}
.card .meta{grid-column:2;grid-row:1}
.card .session-name{grid-column:1/-1;grid-row:2}
.card-board{display:grid;grid-template-columns:minmax(0,1fr);gap:8px;max-width:1280px;margin-inline:auto;align-items:start}
.card-board .card:only-child{grid-column:1/-1}
.card-board .card{margin:0;padding:9px 11px;grid-template-columns:minmax(0,1fr);gap:6px}
.card-board .card-head{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:4px 12px;min-width:0}
.card-board .card .card-body{display:flex;flex-wrap:wrap;align-items:flex-start;gap:5px 14px;min-width:0}
.card-board .card-body .session-name{flex:1 1 240px;min-width:0}
.card-board .card-statuscol{flex:1 1 200px;min-width:0;border-inline-start:1px solid #000;padding-inline-start:12px}
@media(max-width:559px){.card-board .card-statuscol{border-inline-start:0;padding-inline-start:0}}
.card-board .card .meta{display:flex;align-items:center;flex-wrap:wrap;gap:2px 6px;grid-column:auto;grid-row:auto;white-space:normal;font-size:13px}
.card-board .harness .lg{width:42px;height:42px}
.card-board .harness{font-size:17px;gap:8px;min-width:0}
/* Dark status header links the whole active card without inverting the body. */
.card-board .card[data-attention="running"]{border-inline-start-width:6px}
.card-board .card[data-attention="running"] .card-head{margin:-9px -11px 2px;padding:8px 11px;background:#111;color:#fff}
/* 单色 logo 在黑底卡头里加白底框，保证电纸书上轮廓清晰 */
.card-board .card[data-attention="running"] .card-head .lg{background:#fff;border:2px solid #fff;border-radius:5px}
.card-board .card[data-attention="running"] .card-head .task-state{background:#fff;color:#111;border-color:#fff}
.card-sections .session-call-sign{display:inline-flex;align-items:center;gap:5px;font-weight:800;color:#000;white-space:nowrap}
.card-board .session-name .session-call-sign{font-size:18px}
.card-sections .session-shape{display:inline-block;min-width:1em;text-align:center;line-height:1}
.card-sections .session-call-sign+.session-id{color:#4a4a4a;border-color:transparent;font-size:10px}
.card-board .card[data-attention="waiting_input"]{border:4px double #000;box-shadow:none}
.card-board .card[data-attention="stale"]{border-style:dashed}
.card-board .task-state{display:inline-flex;align-items:center;gap:5px;padding:4px 11px;border:1px solid #000;border-radius:3px;font-size:17px;font-weight:800;line-height:1.25}
.card-board [data-state="running"]{background:#000;color:#fff}
.card-board .task-state[data-state="waiting_input"]{background:#000;color:#fff;border-radius:0}
.card-board .task-state[data-state="stale"],.card-board .child-status[data-state="stale"]{border:1px dashed #000}
.card-board .child-status{padding:0 4px;border-radius:2px}
.card-board .child-status[data-state="done"]{border:1px solid #000}
.card-board .meta .card-age{font-variant-numeric:tabular-nums}
.card-board .card .session-name,.card-board .card .detail{grid-column:1;grid-row:auto}
.card-board .card .children{margin:0;border-color:#000}
.card-board .card .session-title{font-size:18px}
.card-sections{max-width:1280px;margin-inline:auto}
.card-section+.card-section{margin-top:14px}
.card-section h2{margin:0 0 6px;padding:0 0 4px;border-bottom:2px solid #000;font-size:18px;line-height:1.3}
.card-section h2 span{margin-inline-start:6px;font-size:14px;font-weight:700}
.card-board .group-status{font-size:14px;font-weight:800;line-height:1.45}
.done-list{list-style:none;margin:0;padding:0}
.done-list li{min-width:0;border-bottom:1px solid #999}
.done-row{display:flex;align-items:center;flex-wrap:wrap;gap:3px 8px;padding:6px 4px;font-size:13px;min-width:0}
.done-row .lg{width:24px;height:24px}
.done-row .harness,.done-row .session-title{font-size:14px}
.done-row .done-age{margin-inline-start:auto;white-space:nowrap}
.done-row .done-extra{font-size:12px}
.done-list summary.done-row{cursor:pointer}
.done-list summary.done-row::-webkit-details-marker{display:none}
.done-list summary .done-extra::before{content:"▸ "}
.done-list details[open] summary .done-extra::before{content:"▾ "}
.done-content{padding:0 4px 7px;display:grid;gap:5px}
@media(min-width:640px) and (orientation:landscape){
  .card-board{grid-template-columns:repeat(2,minmax(0,1fr));gap:9px 12px;align-items:stretch}
  .card-board .card{align-content:start}
}
.art{border-bottom:1px solid #555}
.big{border:2px solid #000;margin:0 0 8px;padding:18px 12px;text-align:center}
.big .t{font-size:26px;font-weight:800}
.big .sub{font-size:15px;margin-top:5px}
#root.paper{padding:6px 12px;font-family:serif}
.art{grid-template-columns:minmax(0,1fr) auto}
.art .detail{grid-column:1/-1}
.art .session-name,.art .session-title{font-family:system-ui,sans-serif}
@media(min-width:700px){
  .art{grid-template-columns:minmax(155px,auto) minmax(0,1fr) auto}
  .art .session-name{grid-column:2;grid-row:1}
  .art .detail{grid-column:2/-1;grid-row:2}
  .art .meta{grid-column:3;grid-row:1}
}
@media(max-width:699px){
  .art .session-name{grid-column:1/-1;grid-row:2}
  .art .meta{grid-column:2;grid-row:1}
}
@media(min-width:1050px){
  .art{grid-template-columns:178px minmax(0,1.25fr) minmax(0,1fr) auto}
  .art .detail{grid-column:3;grid-row:1}
  .art .meta{grid-column:4;grid-row:1}
}

#root.debug{max-width:1350px;margin:auto}
.debug-controls{display:flex;align-items:center;gap:8px 12px;flex-wrap:wrap;padding:10px 12px 0;max-width:1350px;margin:auto}
.debug-controls label{font-size:14px;font-weight:700}
.debug-controls select{max-width:100%;padding:6px;border:1px solid #000;background:#fff;color:#000;font:inherit}
.debug-panel{border:1px solid #000;padding:12px;margin-bottom:10px}
.debug-panel h2{display:flex;align-items:center;flex-wrap:wrap;gap:6px 10px;font-size:18px;margin:0 0 8px}
.debug-panel h3{font-size:14px;margin:12px 0 4px}
.debug-panel small,.debug-panel p{font-size:12px;font-weight:400}
.debug-panel p{margin:8px 0 0;line-height:1.5}
.debug-fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,240px),1fr));gap:0 12px;margin:0}
.debug-fields div{border-top:1px solid #999;padding:5px 0;min-width:0;overflow-wrap:anywhere}
.debug-fields dt{font-size:12px;font-weight:700}
.debug-fields code{font-size:11px;font-weight:400}
.debug-fields dd{margin:2px 0 0;font:13px/1.4 ui-monospace,monospace}
.debug-fields .missing{color:#595959}
"""

JS = """
const INK=window.INK;let VIEW=INK.view;let last="",etag="";
const VIEWS=[["cards","卡片"],["big","大字"],["paper","报刊"],["debug","调试"]];
const LABEL={running:"运行中",waiting_input:"待确认",done:"完成",stale:"失联",idle:"空闲"};
const LOGO={claude:"claude.svg",anthropic:"claude.svg",codex:"openai.svg",openai:"openai.svg",gpt:"openai.svg",chatgpt:"openai.svg",antigravity:"antigravity.png",qoder:"qoder.png",cursor:"cursor.png",gemini:"gemini.svg"};
function lg(h){const k=String(h||"").toLowerCase();for(const p in LOGO)if(k.indexOf(p)>=0)return `<img class="lg" src="/static/logo-${LOGO[p]}?v=${INK.lv}" alt="">`;return "";}
const esc=s=>String(s==null?"":s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
function el(s){
  if(s<60)return s+"秒";if(s<3600)return(s/60|0)+"分";return(s/3600|0)+"时"+((s%3600)/60|0)+"分";
}
const chip=s=>`<span class="chip">${esc(LABEL[s]||s)}</span>`;
const empty=()=>`<div class="big"><div class="t">暂无会话</div><div class="sub">电脑上启动 agent 后这里会出现状态</div></div>`;
const BRANDS={codex:"Codex",antigravity:"Antigravity","claude-code":"Claude Code"};
const active=s=>s.status==="waiting_input"||s.status==="running";
const sessionKey=(h,id)=>JSON.stringify([h,id]);
let openGroups=new Set();
function sessionId(h,id){
  const prefix=h+"-live-";
  const raw=id.startsWith(prefix)?id.slice(prefix.length):id;
  return `<code class="session-id" title="${esc(raw)}">${esc(raw.length>8?raw.slice(-8):raw)}</code>`;
}
function groups(ss){
  const rows=new Map(ss.map(s=>[sessionKey(s.harness,s.id),s]));
  const grouped=new Map();
  for(const s of ss){
    const root=s.root_id||s.id;
    const key=sessionKey(s.harness,root);
    if(!grouped.has(key))grouped.set(key,{key,main:rows.get(key)||{id:root,harness:s.harness,project:s.project},children:[]});
    if(root!==s.id)grouped.get(key).children.push(s);
  }
  return [...grouped.values()];
}
function childrenStrip(children,key,board=false,showAll=false){
  if(!children.length)return "";
  const label=c=>`<span class="child-chip${c.status==="waiting_input"?" urgent":""}">${board?boardCallSign(c):""}${sessionId(c.harness,c.id)} <span class="child-status"${board?` data-state="${esc(c.status)}"`:""}>${esc(LABEL[c.status]||c.status)}</span></span>`;
  const visible=c=>active(c)||c.status==="stale";
  const head=(showAll?children:board?children.filter(visible):children.slice(0,3)).map(label).join("");
  const rest=showAll?[]:board?children.filter(c=>!visible(c)):children.slice(3);
  const moreLabel=board&&rest.every(c=>c.status==="done")?`另有 ${rest.length} 个已完成`:
    `另 ${rest.length} 个${rest.some(active)?`（${rest.filter(active).length} 活跃）`:""}`;
  const more=rest.length?`<details data-group="${esc(key)}"${openGroups.has(key)?" open":""}><summary>${moreLabel}</summary><div class="more-children">${rest.map(label).join("")}</div></details>`:"";
  return `<div class="children"><span>子会话 ${children.length}</span>${head}${more}</div>`;
}
function session({main:s,children,key},style){
  const brand=Object.prototype.hasOwnProperty.call(BRANDS,s.harness)?BRANDS[s.harness]:s.harness;
  const title=s.harness!=="antigravity"&&s.title?`<strong class="session-title">${esc(s.title)}</strong>`:"";
  return `<article class="session ${style}${s.status=="waiting_input"||children.some(c=>c.status==="waiting_input")?" wait":""}">
  <div class="identity"><span class="harness">${lg(s.harness)}${esc(brand)}</span></div>
  <div class="session-name"><span class="project-tag">${esc(s.project)}</span>${title}${sessionId(s.harness,s.id)}</div>
  <div class="detail">${esc(s.detail||"")}</div>
  <div class="meta">${s.status?`${chip(s.status)} · ${el(s.elapsed_s)}`:"主会话未上报"}</div>
  ${childrenStrip(children,key)}</article>`;
}
const list=(ss,style)=>groups(ss).map(g=>session(g,style)).join("")||empty();
const paper=ss=>list(ss,"art");
const STATE_MARK=new Map([["running","▶"],["done","✓"],["waiting_input","!"],["stale","×"]]);
function boardIdentity(s){
  const brand=Object.prototype.hasOwnProperty.call(BRANDS,s.harness)?BRANDS[s.harness]:s.harness;
  return `<span class="harness">${lg(s.harness)}${esc(brand)}</span>`;
}
const CALL_SHAPES=["◆","◀","▲","■","◇","▷","△","□"];
function boardCallSign(s){
  if(s.harness!=="antigravity")return "";
  let hash=2166136261;
  for(const char of s.id)hash=Math.imul(hash^char.codePointAt(0),16777619);
  const bits=(hash^(hash>>>16))>>>0;
  const shape=CALL_SHAPES[bits&7];
  const number=String((bits>>>3)%10000).padStart(4,"0");
  return `<span class="session-call-sign"><span class="session-shape" aria-hidden="true">${shape}</span>会话 ${number}</span>`;
}
function boardName(s){
  const title=s.harness!=="antigravity"&&s.title?`<strong class="session-title">${esc(s.title)}</strong>`:"";
  return `<span class="session-name"><span class="project-tag">${esc(s.project)}</span>${title}${boardCallSign(s)}${sessionId(s.harness,s.id)}</span>`;
}
function boardDetail(s){
  return s.detail&&!(s.status==="done"&&s.detail==="回合结束")?`<div class="detail">${esc(s.detail)}</div>`:"";
}
function boardCard({main:s,children,key},attention){
  const waiting=children.filter(c=>c.status==="waiting_input");
  const running=children.filter(c=>c.status==="running");
  const childrenSummary=[waiting.length?`${waiting.length} 个子会话待确认`:"",running.length?`${running.length} 个子会话运行中`:""].filter(Boolean);
  const mainSummary=s.status==="done"?"主会话已完成":s.status?`主会话${LABEL[s.status]||s.status}`:"主会话未上报";
  const status=attention==="other"?s.status:attention;
  const symbol=STATE_MARK.get(status);
  const state=`<span class="task-state" data-state="${esc(status)}">${symbol?`<span aria-hidden="true">${symbol}</span>`:""}${esc(LABEL[status]||status)}</span>`;
  const groupStatus=childrenSummary.length||(status!==s.status&&status==="stale")
    ?`<div class="group-status">${esc([mainSummary,...childrenSummary].join(" · "))}</div>`:"";
  const statusCol=[groupStatus,boardDetail(s)].filter(Boolean).join("");
  return `<article class="session card" data-attention="${attention}">
    <div class="card-head">${boardIdentity(s)}
      <span class="meta">${status?state:"主会话未上报"}${s.status?` <span class="card-age">${el(s.elapsed_s)}</span>`:""}</span></div>
    <div class="card-body">${boardName(s)}${statusCol?`<div class="card-statuscol">${statusCol}</div>`:""}</div>
    ${childrenStrip([...waiting,...running,...children.filter(c=>!active(c))],key,true)}</article>`;
}
function doneRow({main:s,children,key}){
  const detail=boardDetail(s);
  const extra=[children.length?`子会话 ${children.length}`:"",detail?"摘要":""].filter(Boolean).join(" · ");
  const identity=`${boardIdentity(s)}${boardName(s)}${extra?`<span class="done-extra">${extra}</span>`:""}<span class="done-age"><span aria-hidden="true">✓</span> ${el(s.elapsed_s)}前</span>`;
  if(!extra)return `<li><div class="done-row">${identity}</div></li>`;
  const rowKey=JSON.stringify(["done",key]);
  return `<li><details data-group="${esc(rowKey)}"${openGroups.has(rowKey)?" open":""}>
    <summary class="done-row">${identity}</summary><div class="done-content">${detail}${childrenStrip(children,key,true,true)}</div></details></li>`;
}
const BOARD_SECTIONS=[["waiting_input","待确认"],["running","运行中"],["stale","失联"],["other","其他会话"],["done","最近完成"]];
function boardSection(g){
  for(const status of ["waiting_input","running","stale"]){
    if(g.main.status===status||g.children.some(c=>c.status===status))return status;
  }
  return g.main.status==="done"?"done":"other";
}
function cards(ss){
  if(!ss.length)return empty();
  const buckets=new Map(BOARD_SECTIONS.map(([id])=>[id,[]]));
  for(const g of groups(ss))buckets.get(boardSection(g)).push(g);
  const sections=BOARD_SECTIONS.map(([id,label])=>{
    const entries=buckets.get(id);
    if(!entries.length)return "";
    if(id==="done")entries.sort((a,b)=>a.main.elapsed_s-b.main.elapsed_s);
    return `<section class="card-section" data-section="${id}" aria-labelledby="card-${id}">
      <h2 id="card-${id}">${label}<span>${entries.length}</span></h2>
      ${id==="done"?`<ul class="done-list">${entries.map(doneRow).join("")}</ul>`:
        `<div class="card-board">${entries.map(g=>boardCard(g,id)).join("")}</div>`}</section>`;
  });
  return `<div class="card-sections">${sections.join("")}</div>`;
}
function big(ss){
  const visible=groups(ss).filter(g=>active(g.main)||g.children.some(active));
  if(visible.length)return visible.map(g=>session(g,"card")).join("");
  return `<div class="big"><div class="t">没有进行中的会话</div><div class="sub">可切换到其他视图查看最近状态</div></div>`;
}
const RENDER={cards,big,paper};
const diagnosticLabels={event:"最近事件",model:"模型",tool_name:"最近工具",tool_call_id:"工具调用 ID",
  step_index:"步骤编号",workspace_count:"工作区数量",termination_reason:"最近停止原因",
  fully_idle:"最近停止时已完全空闲",request_kind:"最近请求类型",tool_failed:"最近工具是否失败"};
const codexHookFields=__CODEX_HOOK_FIELDS__;
const codexCommonFields=__CODEX_COMMON_FIELDS__;
const codexLabels={...diagnosticLabels,tool_name:"工具名称",termination_reason:"会话结束原因",request_kind:"请求类型",
  turn_id:"回合 ID",thread_id:"线程 ID",permission_mode:"权限模式",agent_id:"子 Agent ID",agent_type:"子 Agent 类型",
  session_source:"会话启动来源",request_id:"模型请求 ID",attempt_number:"请求尝试序号",model_request_status:"模型请求结果",
  parent_tool_call_id:"上层工具调用 ID",compact_trigger:"压缩触发方式",stop_hook_active:"Stop Hook 已处于激活状态"};
let codexHookFilter="";
const field=(label,value,key)=>`<div><dt>${esc(label)}${key?` <code>${esc(key)}</code>`:""}</dt><dd${value==null||value===""?' class="missing"':""}>${value==null||value===""?"未上报 / 不适用":esc(value)}</dd></div>`;
const fields=rows=>`<dl class="debug-fields">${rows.map(row=>field(...row)).join("")}</dl>`;
function codexHookOptions(){
  return `<option value="">最近收到的 Hook</option>${Object.keys(codexHookFields).map(name=>`<option>${name}</option>`).join("")}`;
}
function codexHookDetails(s){
  const name=codexHookFilter||s.codex_latest_hook;
  const event=(s.codex_hooks||{})[name];
  if(!event){
    if(!name&&s.diagnostics&&s.diagnostics.event==="agent-turn-complete"){
      return "<h3>Codex Hook</h3><p>只收到旧版通知 <code>agent-turn-complete</code></p>";
    }
    return `<h3>Codex Hook ${name?`<code>${esc(name)}</code>`:""}</h3><p>尚未收到${name?"该事件":"原生 Hook 事件"}。</p>`;
  }
  const keys=[...codexCommonFields,...codexHookFields[name]];
  return `<h3>Codex Hook <code>${esc(name)}</code></h3>${fields([
    ["最近收到时间",event.received_at],["收到次数",event.count],
    ...keys.map(k=>[codexLabels[k],event.fields[k],k])])}`;
}
function debug(st){
  const ss=st.sessions;
  const index=new Map(ss.map(s=>[sessionKey(s.harness,s.id),s]));
  const body=ss.map(s=>{
    const child=s.root_id&&s.root_id!==s.id;
    const relation=child?(index.has(sessionKey(s.harness,s.root_id))?"子会话":"子会话 · 主会话未上报"):
      s.root_id?"顶层会话":"未提供关联 ID";
    const shown=s.reported_status===null?"仅收到 Hook 诊断":(LABEL[s.status]||s.status)+" / "+s.status;
    const d=s.diagnostics||{};
    return `<article class="debug-panel"><h2>${lg(s.harness)}${esc(s.harness)} <span class="project-tag">${esc(s.project)}</span><span class="chip">${esc(shown)}</span></h2>
      ${fields([["完整会话 ID",s.id,"id"],["顶层会话 ID",s.root_id,"root_id"],["关联方式",relation],
      ["标题",s.title,"title"],["项目",s.project,"project"],["客户端",s.harness,"harness"],
      ["展示状态",shown,"status"],["上报状态",s.reported_status,"reported_status"],
      ["状态说明",s.detail,"detail"],["归档",s.archive_status==null?null:s.archive_status?"已归档":"未归档","archive_status"],
      ["首次收到事件",s.started_at,"started_at"],["最近收到事件",s.updated_at,"updated_at"],
      ["距首次事件（秒）",s.elapsed_s,"elapsed_s"],["距最近事件（秒）",s.seconds_since_event,"seconds_since_event"],
      ["运行态事件次数（不等于回合数）",s.turns,"turns"]])}
      ${s.harness==="codex"?codexHookDetails(s):`<h3>Hook 元数据 <small>各字段保留最近一次有效值，不一定来自同一事件</small></h3>
      ${fields(Object.entries(diagnosticLabels).map(([k,label])=>[label,d[k],k]))}`}</article>`;
  }).join("");
  return `<section class="debug-panel"><h2>调试 · 数据概览</h2>
    ${fields([["状态版本",st.version,"version"],["可见会话数",ss.length],["运行",st.summary.running,"running"],
    ["待确认",st.summary.waiting,"waiting"],["失联",st.summary.stale,"stale"],["今日完成回合",st.summary.done_today,"done_today"],
    ["失联阈值（秒）",(st.settings||{}).stale_after_s,"stale_after_s"],["会话过期阈值（秒）",(st.settings||{}).session_ttl_s,"session_ttl_s"],
    ["轮询周期（秒）",INK.every/1000]])}
    <p>所有可见会话逐条列出，不折叠子会话；已归档会话仍隐藏。时间数字以最近收到的快照为准。</p>
    <p>字段边界：模型、工具名称、调用 ID 等取决于客户端及事件；未上报不会补猜。Antigravity 没有接入原生标题和归档；对话正文、工具参数 / 输出、原始错误、完整本机路径和凭据不纳入调试数据。</p>
    </section>${body||empty()}`;
}
function nav(){
  const menu=document.getElementById("nav");
  const old=document.querySelector(".debug-controls");
  if(old)old.remove();
  const root=document.getElementById("root");
  if(VIEW==="debug"){
    const filters=document.createElement("div");
    filters.className="debug-controls";
    filters.innerHTML=`<label for="codex-hook">Codex Hook 事件</label><select id="codex-hook">${codexHookOptions()}</select>`;
    filters.querySelector("select").addEventListener("change",e=>{
      codexHookFilter=e.target.value;
      if(last)render(JSON.parse(last));
    });
    root.before(menu,filters);
  }else{
    root.after(menu);
  }
  menu.innerHTML=VIEWS.map(([v,label])=>
    `<a href="/?t=${INK.t}&view=${v}&every=${INK.every}" class="${v==VIEW?"on":""}">${label}</a>`).join("");
}
function render(st){
  const m=st.summary;
  document.getElementById("sum").textContent=
    `运行 ${m.running} · 待确认 ${m.waiting} · 今日完成 ${m.done_today}`+(m.stale?` · 失联 ${m.stale}`:"");
  const root=document.getElementById("root");
  openGroups=new Set(Array.from(root.querySelectorAll("details[data-group][open]"),d=>d.dataset.group));
  root.className=VIEW;
  root.innerHTML=VIEW==="debug"?debug(st):(RENDER[VIEW]||cards)(st.sessions);
}
function fail(on,msg){
  const e=document.getElementById("err");
  e.style.display=on?"block":"none";
  if(on)e.textContent=msg||("与电脑失联（渠道 "+(INK.ch||"默认")+"），重试中…");
}
function stamp(){
  const d=new Date(),p=n=>(n<10?"0":"")+n;
  document.getElementById("sub").textContent=
    `更新于 ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())} · 每 ${INK.every/1000} 秒刷新 · 数据仅传 JSON，样式已缓存`;
}
async function tick(){
  try{
    const h={Authorization:"Bearer "+INK.t};
    if(etag)h["If-None-Match"]=etag;
    const r=await fetch(VIEW==="debug"?"/v1/state?view=debug":"/v1/state",{headers:h});
    if(r.status==401){fail(true,"token 不正确：请在渠道管理里更新 token");return;}
    if(r.status==304){fail(false);stamp();return;}
    if(!r.ok)throw new Error("poll failed");
    etag=r.headers.get("ETag")||"";
    const st=await r.json();const j=JSON.stringify(st);
    if(j!==last){last=j;render(st);}
    fail(false);stamp();
  }catch(e){fail(true);}
}
function setView(v){
  if(v!=="debug"&&!RENDER[v])return;
  VIEW=v;last="";etag="";
  nav();
  tick();
}
nav();tick();setInterval(tick,INK.every);
if(window.Android){
  document.getElementById("nav").style.display="none";
}
""".replace("__CODEX_HOOK_FIELDS__", json.dumps(CODEX_HOOK_FIELDS)) \
   .replace("__CODEX_COMMON_FIELDS__", json.dumps(CODEX_COMMON_FIELDS))

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>InkDash</title>
<link rel="stylesheet" href="/static/inkdash.css?v=__CSSV__">
</head><body>
<div id="err"></div>
<header><h1 id="sum">…</h1><div id="sub"></div></header>
<div id="root"></div>
<nav id="nav"></nav>
<script>window.INK={t:"__TOKEN__",view:"__VIEW__",every:__EVERY__,lv:"__LOGOV__",ch:"__CH__"};</script>
<script src="/static/inkdash.js?v=__JSV__"></script>
</body></html>"""

VIEWS = ("cards", "big", "paper", "debug")
LOGO_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logos")


def load_logos():
    out = {}
    if os.path.isdir(LOGO_DIR):
        for fn in sorted(os.listdir(LOGO_DIR)):
            if fn.endswith((".svg", ".png")):
                with open(os.path.join(LOGO_DIR, fn), "rb") as f:
                    out["logo-" + fn] = f.read()
    return out


STATIC = {"inkdash.css": CSS.encode("utf-8"), "inkdash.js": JS.encode("utf-8")}
STATIC.update(load_logos())
STATIC_VER = {k: format(zlib.crc32(v) & 0xFFFFFFFF, "08x") for k, v in STATIC.items()}
LOGO_VER = format(zlib.crc32(b"".join(STATIC[k] for k in sorted(STATIC) if k.startswith("logo-"))) & 0xFFFFFFFF, "08x")


def serve_page(handler, query):
    params = {}
    for part in query.split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            params[k] = urllib.parse.unquote(v)
    if params.get("t", "") != handler.token:
        handler._send(401, b'{"error":"bad token"}')
        return
    cfg = load_config()
    view = params.get("view") or cfg.get("view", "cards")
    if view not in VIEWS:
        view = "cards"
    try:
        every = max(5000, min(600000, int(params.get("every", 15000))))
    except ValueError:
        every = 15000
    body = PAGE.replace("__TOKEN__", handler.token) \
               .replace("__VIEW__", view) \
               .replace("__EVERY__", str(every)) \
               .replace("__CSSV__", STATIC_VER["inkdash.css"]) \
               .replace("__JSV__", STATIC_VER["inkdash.js"]) \
               .replace("__LOGOV__", LOGO_VER) \
               .replace("__CH__", json.dumps(params.get("ch", ""))[1:-1])
    handler._send(200, body.encode("utf-8"), content_type="text/html; charset=utf-8")


def serve_static(handler, name):
    blob = STATIC.get(name)
    if blob is None:
        handler._send(404, b'{"error":"not found"}')
        return
    if name.endswith(".css"):
        ctype = "text/css; charset=utf-8"
    elif name.endswith(".js"):
        ctype = "application/javascript; charset=utf-8"
    elif name.endswith(".svg"):
        ctype = "image/svg+xml"
    else:
        ctype = "image/png"
    handler._send(200, blob, content_type=ctype,
                  extra={"Cache-Control": "public, max-age=31536000, immutable"})


# ----------------------------------------------------------------- http server

class Handler(BaseHTTPRequestHandler):
    token = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        line = re.sub(r"([?&])t=[^&\s\"]+", r"\1t=***", fmt % args)
        sys.stderr.write("{} {} {}\n".format(
            time.strftime("%Y-%m-%d %H:%M:%S"), self.client_address[0], line))

    def handle(self):
        try:
            BaseHTTPRequestHandler.handle(self)
        except (ConnectionResetError, BrokenPipeError):
            pass

    def _auth(self):
        auth = self.headers.get("Authorization", "")
        ok = secrets.compare_digest(auth, "Bearer " + self.token)
        if not ok:
            sys.stderr.write("{} {} 401 auth mismatch (value not logged)\n".format(
                time.strftime("%Y-%m-%d %H:%M:%S"), self.client_address[0]))
        return ok

    def _send(self, code, body=b"", etag=None, content_type="application/json", extra=None):
        self.send_response(code)
        if etag:
            self.send_header("ETag", etag)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if body:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        raw = self.path.split("?")
        path = raw[0]
        if path == "/healthz":
            self._send(200, b"ok", content_type="text/plain")
            return
        if path == "/":
            serve_page(self, raw[1] if len(raw) > 1 else "")
            return
        if path.startswith("/static/"):
            serve_static(self, path[len("/static/"):])
            return
        if path != "/v1/state":
            self._send(404, b'{"error":"not found"}')
            return
        if not self._auth():
            self._send(401, b'{"error":"bad token"}')
            return
        debug = len(raw) > 1 and raw[1] == "view=debug"
        state = STORE.snapshot(debug=debug)
        # A weak validator ignores the ticking elapsed counter, but detects
        # archive/rename, natural staleness, expiration and daemon restarts.
        stable = dict(state, sessions=[{k: v for k, v in row.items() if k not in ("elapsed_s", "seconds_since_event")}
                                       for row in state["sessions"]])
        etag = 'W/"{}"'.format(hashlib.sha256(json.dumps(stable).encode()).hexdigest())
        if self.headers.get("If-None-Match") == etag:
            self._send(304, etag=etag)
            return
        body = json.dumps(state, ensure_ascii=False).encode("utf-8")
        self._send(200, body, etag=etag)

    def do_POST(self):
        if self.path.split("?")[0] != "/v1/event":
            self._send(404, b'{"error":"not found"}')
            return
        if not self._auth():
            self._send(401, b'{"error":"bad token"}')
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            ev = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._send(400, b'{"error":"bad json"}')
            return
        ok = STORE.apply(ev)
        self._send(200 if ok else 422,
                   json.dumps({"ok": ok, "version": STORE.version}).encode())


def cmd_serve(args):
    cfg = load_config()
    Handler.token = cfg["token"]
    server = ThreadingHTTPServer((cfg["host"], cfg["port"]), Handler)
    print("inkdashd listening on :{}  lan url: http://{}:{}".format(
        cfg["port"], lan_ip(), cfg["port"]))
    from inkdash_metadata import watch
    stop = threading.Event()
    threading.Thread(target=watch, args=(STORE, stop), daemon=True).start()
    try:
        with server:
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()


# ------------------------------------------------------------------ push (CLI)

def push(event, timeout=3, quiet=False):
    cfg = load_config()
    import urllib.request
    url = "http://127.0.0.1:{}/v1/event".format(cfg["port"])
    req = urllib.request.Request(
        url, data=json.dumps(event).encode(),
        headers={"Authorization": "Bearer " + cfg["token"],
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except OSError as e:
        if not quiet:
            print("inkdash: daemon unreachable ({})".format(e), file=sys.stderr)
        return False


def cmd_report(args):
    ok = push({"source": "generic", "harness": args.harness, "project": args.project,
               "status": args.status, "detail": args.detail, "session_id": args.session_id})
    sys.exit(0 if ok else 1)


def cmd_hook_claude(args):
    try:
        payload = json.load(sys.stdin)
    except (ValueError, json.JSONDecodeError):
        sys.exit(0)
    push({"source": "claude-code", "payload": payload})
    sys.exit(0)


def cmd_hook_codex(args):
    try:
        payload = json.load(sys.stdin)
    except (ValueError, json.JSONDecodeError):
        sys.exit(0)
    push({"source": "codex", "payload": payload})
    sys.exit(0)


# -------------------------------------------------------------- install-hooks

MARKER = "inkdashd.py hook-claude"


def cmd_install_hooks(args):
    settings_path = Path.home() / ".claude" / "settings.json"
    settings = {}
    if settings_path.exists():
        with open(settings_path) as f:
            settings = json.load(f)
    text = json.dumps(settings, ensure_ascii=False)
    if MARKER in text:
        print("hooks already installed in", settings_path)
        return
    if args.dry_run:
        print("would add hooks for:", ", ".join(CLAUDE_EVENTS))
        return
    backup = settings_path.with_suffix(".json.bak-inkdash-" + time.strftime("%Y%m%d%H%M%S"))
    if settings_path.exists():
        backup.write_text(text)
        print("backup:", backup)
    cmd = "python3 {} hook-claude".format(DAEMON_PATH)
    hooks = settings.setdefault("hooks", {})
    for event in CLAUDE_EVENTS:
        entry = {"matcher": "*", "hooks": [{"type": "command", "command": cmd}]} \
            if event == "PreToolUse" else \
            {"hooks": [{"type": "command", "command": cmd}]}
        hooks.setdefault(event, []).append(entry)
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    with open(settings_path, "w") as f:
        json.dump(settings, f, ensure_ascii=False, indent=2)
    print("installed hooks for:", ", ".join(CLAUDE_EVENTS))


def cmd_show(args):
    cfg = load_config()
    print("config :", CONFIG_FILE)
    print("token  :", cfg["token"])
    print("url    : http://{}:{}".format(lan_ip(), cfg["port"]))
    print("health : http://{}:{}/healthz".format(lan_ip(), cfg["port"]))


def cmd_token(args):
    cfg = load_config()
    cfg["token"] = make_token()
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)
    print("new token:", cfg["token"])


def cmd_view(args):
    cfg = load_config()
    if args.name not in VIEWS:
        print("view must be one of:", ", ".join(VIEWS))
        sys.exit(1)
    cfg["view"] = args.name
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)
    print("default view:", args.name)


def cmd_ips(args):
    import subprocess
    out = subprocess.run(["ifconfig"], capture_output=True, text=True).stdout
    iface = ""
    for line in out.splitlines():
        if line and not line[0].isspace() and ": " in line:
            iface = line.split(":")[0]
        elif line.strip().startswith("inet "):
            print("{} {}".format(iface, line.split()[1]))


def main():
    ap = argparse.ArgumentParser(prog="inkdashd", description=__doc__)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("serve")
    p = sub.add_parser("report")
    p.add_argument("--harness", default="generic")
    p.add_argument("--project", default="default")
    p.add_argument("--status", default="running",
                   choices=sorted(VALID_STATUS - {"stale"}))
    p.add_argument("--detail", default="")
    p.add_argument("--session-id", default=None)
    sub.add_parser("hook-claude")
    sub.add_parser("hook-codex")
    p = sub.add_parser("install-hooks")
    p.add_argument("--dry-run", action="store_true")
    sub.add_parser("show")
    sub.add_parser("ips")
    sub.add_parser("token")
    p = sub.add_parser("view")
    p.add_argument("name")
    args = ap.parse_args()
    {"serve": cmd_serve, "report": cmd_report, "hook-claude": cmd_hook_claude,
     "hook-codex": cmd_hook_codex, "install-hooks": cmd_install_hooks,
     "show": cmd_show, "ips": cmd_ips, "token": cmd_token, "view": cmd_view}.get(args.cmd or "serve", cmd_serve)(args)


if __name__ == "__main__":
    main()