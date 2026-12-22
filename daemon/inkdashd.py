#!/usr/bin/env python3
"""InkDash daemon: collect coding-agent session states, serve them over LAN HTTP.

Single file, stdlib only, Python 3.9+.

Subcommands:
  serve                 run the HTTP daemon (default)
  report ...            push a generic status event
  hook-claude           read a Claude Code hook JSON on stdin and push it
  hook-codex            read a Codex notify JSON on stdin and push it
  install-hooks         merge InkDash hooks into ~/.claude/settings.json
  show                  print config (token, LAN url)
  token reset           regenerate the auth token
"""
import argparse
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
    tool = p.get("tool_name") or ""
    if name == "SessionStart":
        return sid, "claude-code", project, "running", "会话开始"
    if name == "UserPromptSubmit":
        return sid, "claude-code", project, "running", "提问: " + excerpt(p.get("prompt"))
    if name == "PreToolUse":
        detail = "工具: " + tool
        cmd = (p.get("tool_input") or {}).get("command")
        if cmd:
            detail += " | " + excerpt(cmd, 40)
        return sid, "claude-code", project, "running", detail
    if name == "Notification":
        return sid, "claude-code", project, "waiting_input", excerpt(p.get("message") or "需要确认")
    if name == "Stop":
        return sid, "claude-code", project, "done", "回合结束"
    if name == "SessionEnd":
        return sid, "claude-code", project, "ended", ""
    return None


def normalize_codex(p):
    cwd = p.get("cwd") or ""
    sid = "codex-" + (os.path.basename(cwd) or "local")
    project = os.path.basename(cwd) or "?"
    typ = p.get("type", "")
    if typ == "agent-turn-complete":
        return sid, "codex", project, "done", excerpt(p.get("last-assistant-message"))
    return sid, "codex", project, "running", typ or "运行中"


def normalize_event(ev):
    """Return (sid, harness, project, status, detail) or None."""
    src = ev.get("source", "generic")
    payload = ev.get("payload") or {}
    if src == "claude-code":
        return normalize_claude(payload)
    if src == "codex":
        return normalize_codex(payload)
    status = ev.get("status", "running")
    if status not in VALID_STATUS and status != "ended":
        return None
    harness = ev.get("harness", "generic")
    sid = ev.get("session_id") or "{}-{}".format(harness, ev.get("project", "default"))
    return sid, harness, ev.get("project", "default"), status, excerpt(ev.get("detail"), 80)


# ---------------------------------------------------------------------- store

class Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}
        self.version = 0
        self.done_today = {"date": time.strftime("%Y-%m-%d"), "count": 0}

    def apply(self, ev):
        norm = normalize_event(ev)
        if not norm:
            return False
        sid, harness, project, status, detail = norm
        with self.lock:
            if status == "ended":
                if self.sessions.pop(sid, None) is not None:
                    self.version += 1
                return True
            old = self.sessions.get(sid)
            now = time.time()
            sess = {
                "id": sid,
                "harness": harness,
                "project": project,
                "status": status,
                "detail": detail,
                "started_at": old["started_at"] if old else now,
                "updated_at": now,
                "turns": (old["turns"] if old else 0) + (1 if status == "running" else 0),
            }
            if status == "done" and (not old or old["status"] != "done"):
                today = time.strftime("%Y-%m-%d")
                if self.done_today["date"] != today:
                    self.done_today = {"date": today, "count": 0}
                self.done_today["count"] += 1
            self.sessions[sid] = sess
            self.version += 1
        return True

    def snapshot(self):
        now = time.time()
        with self.lock:
            for sid in [s for s, v in self.sessions.items()
                        if v["status"] in ("done", "stale") and now - v["updated_at"] > SESSION_TTL]:
                del self.sessions[sid]
            sessions = []
            counts = {"running": 0, "waiting": 0, "stale": 0}
            for s in sorted(self.sessions.values(), key=lambda v: v["updated_at"], reverse=True):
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
                    "harness": s["harness"],
                    "project": s["project"],
                    "status": status,
                    "detail": s["detail"],
                    "turns": s["turns"],
                    "elapsed_s": int(now - s["started_at"]),
                    "updated_at": datetime.fromtimestamp(s["updated_at"]).astimezone().isoformat(timespec="seconds"),
                })
            waiting_first = sorted(sessions, key=lambda v: v["status"] != "waiting_input")
            today = time.strftime("%Y-%m-%d")
            done = self.done_today["count"] if self.done_today["date"] == today else 0
            state = {
                "version": self.version,
                "summary": {"running": counts["running"], "waiting": counts["waiting"],
                            "stale": counts["stale"], "done_today": done},
                "sessions": waiting_first,
            }
        return state


STORE = Store()


# ------------------------------------------------------------- server-side UI

CSS = """
*{box-sizing:border-box}
body{margin:0;background:#fff;color:#000;font-family:sans-serif;-webkit-text-size-adjust:100%;padding-bottom:46px}
header{padding:8px 12px 6px;border-bottom:3px solid #000;display:flex;justify-content:space-between;align-items:baseline;gap:8px}
h1{font-size:17px;margin:0;letter-spacing:1px}
#sub{font-size:10px;text-align:right;max-width:46%}
#err{display:none;position:fixed;left:50%;top:50%;transform:translate(-50%,-50%);background:#fff;border:3px solid #000;padding:16px 22px;font-weight:700;font-size:16px;text-align:center;max-width:80%;z-index:9}
#root{padding:12px 12px 4px}
nav{position:fixed;left:0;right:0;bottom:0;display:flex;border-top:2px solid #000;background:#fff}
nav a{flex:1;text-align:center;padding:9px 0;font-size:13px;font-weight:700;text-decoration:none;color:#000;border-right:1px solid #000}
nav a:last-child{border-right:0}
nav a.on{background:#000;color:#fff}
.chip{display:inline-block;border:2px solid currentColor;padding:1px 7px;font-size:12px;font-weight:700;margin-right:8px;vertical-align:2px}
.meta{font-size:12px}
.lg{width:15px;height:15px;vertical-align:-3px;margin-right:5px}
.wait .lg{filter:invert(1)}
.detail{font-size:14px;margin-top:6px}
/* cards */
.card{border:2px solid #000;margin:0 0 12px;padding:10px 12px}
.card.wait{background:#000;color:#fff}
.row{display:flex;justify-content:space-between;align-items:baseline;gap:8px;flex-wrap:wrap}
.proj{font-size:19px;font-weight:700}
.card .detail{border-top:1px solid currentColor;padding-top:6px}
/* compact */
#root.compact{padding:0 12px}
.line{display:flex;gap:10px;align-items:baseline;padding:9px 2px;border-bottom:1px solid #000;font-size:15px}
.line.wait{background:#000;color:#fff;padding-left:8px;padding-right:8px}
.line .grow{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* big */
.big{border:3px solid #000;margin:0 0 14px;padding:34px 18px;text-align:center}
.big.wait{background:#000;color:#fff}
.big .t{font-size:30px;font-weight:800;letter-spacing:3px}
.big .sub{font-size:15px;margin-top:10px}
/* grid */
#root.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;padding:12px}
.tile{border:2px solid #000;padding:10px 12px;display:flex;flex-direction:column;gap:6px;min-height:118px}
.tile.wait{background:#000;color:#fff}
.tile .proj{font-size:17px;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tile .detail{font-size:13px;flex:1;margin-top:0;overflow:hidden;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical}
.tile .foot{display:flex;justify-content:space-between;font-size:11px;border-top:1px solid currentColor;padding-top:5px}
/* paper */
#root.paper{padding:14px 16px;font-family:serif}
.art{border-bottom:1px solid #000;padding:11px 0}
.art:first-child{padding-top:0}
.art .kicker{font-size:11px;font-weight:700;letter-spacing:3px}
.art .proj{font-size:21px;font-weight:700;margin:3px 0}
.art .detail{font-size:14px;line-height:1.55;margin-top:2px}
.art.wait{border:2px solid #000;padding:11px 12px;background:#000;color:#fff}
"""

JS = """
const INK=window.INK;let VIEW=INK.view;let last="",etag="";
const VIEWS=[["cards","卡片"],["compact","紧凑"],["grid","磁贴"],["big","大字"],["paper","报刊"]];
const LABEL={running:"运行中",waiting_input:"待确认",done:"完成",stale:"失联",idle:"空闲"};
const LOGO={claude:"claude.svg",anthropic:"claude.svg",codex:"openai.svg",openai:"openai.svg",gpt:"openai.svg",chatgpt:"openai.svg",antigravity:"antigravity.png",qoder:"qoder.png",cursor:"cursor.png",gemini:"gemini.svg"};
function lg(h){const k=String(h||"").toLowerCase();for(const p in LOGO)if(k.indexOf(p)>=0)return `<img class="lg" src="/static/logo-${LOGO[p]}?v=${INK.lv}" alt="">`;return "";}
const esc=s=>String(s==null?"":s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
function el(s){
  if(s<60)return s+"秒";if(s<3600)return(s/60|0)+"分";return(s/3600|0)+"时"+((s%3600)/60|0)+"分";
}
const chip=s=>`<span class="chip">${LABEL[s]||s}</span>`;
const empty=()=>`<div class="big"><div class="t">暂无会话</div><div class="sub">电脑上启动 agent 后这里会出现状态</div></div>`;
function cards(ss){return ss.map(s=>`<div class="card${s.status=="waiting_input"?" wait":""}">
<div class="row"><span>${chip(s.status)}<span class="proj">${esc(s.project)}</span></span>
<span class="meta">${lg(s.harness)}${esc(s.harness)} · ${el(s.elapsed_s)}</span></div>
${s.detail?`<div class="detail">${esc(s.detail)}</div>`:""}</div>`).join("")||empty();}
function compact(ss){return ss.map(s=>`<div class="line${s.status=="waiting_input"?" wait":""}">
${chip(s.status)}${lg(s.harness)}<span class="grow"><b>${esc(s.project)}</b>　${esc(s.detail)}</span>
<span class="meta">${el(s.elapsed_s)}</span></div>`).join("")||empty();}
function grid(ss){return ss.map(s=>`<div class="tile${s.status=="waiting_input"?" wait":""}">
<div>${chip(s.status)}</div><div class="proj">${esc(s.project)}</div>
<div class="detail">${esc(s.detail)}</div>
<div class="foot"><span>${lg(s.harness)}${esc(s.harness)}</span><span>${el(s.elapsed_s)}</span></div></div>`).join("")||empty();}
function big(ss){
  const w=ss.filter(s=>s.status=="waiting_input");
  if(w.length)return w.map(s=>`<div class="big wait"><div class="t">待确认 · ${esc(s.project)}</div><div class="sub">${lg(s.harness)}${esc(s.detail)}</div></div>`).join("");
  const r=ss.filter(s=>s.status=="running");
  if(r.length)return `<div class="big"><div class="t">${r.length} 个任务运行中</div><div class="sub">${lg(r[0].harness)}${esc(r[0].project)}：${esc(r[0].detail)}</div></div>`;
  return `<div class="big"><div class="t">全部空闲</div><div class="sub">没有进行中的 agent 任务</div></div>`;
}
function paper(ss){return ss.map(s=>`<div class="art${s.status=="waiting_input"?" wait":""}">
<div class="kicker">${lg(s.harness)}${esc(s.harness.toUpperCase())} · ${el(s.elapsed_s)}</div>
<div class="proj">${chip(s.status)}${esc(s.project)}</div>
${s.detail?`<div class="detail">${esc(s.detail)}</div>`:""}</div>`).join("")||empty();}
const RENDER={cards,compact,grid,big,paper};
function nav(){
  document.getElementById("nav").innerHTML=VIEWS.map(([v,label])=>
    `<a href="/?t=${INK.t}&view=${v}&every=${INK.every}" class="${v==VIEW?"on":""}">${label}</a>`).join("");
}
function render(st){
  const m=st.summary;
  document.getElementById("sum").textContent=
    `运行 ${m.running} · 待确认 ${m.waiting} · 今日完成 ${m.done_today}`+(m.stale?` · 失联 ${m.stale}`:"");
  const root=document.getElementById("root");
  root.className=VIEW;
  root.innerHTML=(RENDER[VIEW]||cards)(st.sessions);
}
function fail(on,msg){
  const e=document.getElementById("err");
  e.style.display=on?"block":"none";
  if(on)e.textContent=msg||("与电脑失联（渠道 "+(INK.ch||"默认")+"），重试中…");
}
function stamp(){
  const d=new Date(),p=n=>(n<10?"0":"")+n;
  document.getElementById("sub").textContent=
    `更新于 ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())} · 每 ${INK.every/1000}s`;
}
async function tick(){
  try{
    const h={Authorization:"Bearer "+INK.t};
    if(etag)h["If-None-Match"]=etag;
    const r=await fetch("/v1/state",{headers:h});
    if(r.status==401){fail(true,"token 不正确：请在渠道管理里更新 token");return;}
    if(r.status==304){fail(false);stamp();return;}
    etag=r.headers.get("ETag")||"";
    const st=await r.json();const j=JSON.stringify(st);
    if(j!==last){last=j;render(st);}
    fail(false);stamp();
  }catch(e){fail(true);}
}
nav();tick();setInterval(tick,INK.every);
if(window.Android){
  document.getElementById("nav").style.display="none";
  document.body.style.paddingBottom="0";
}
"""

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

VIEWS = ("cards", "compact", "grid", "big", "paper")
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
            sys.stderr.write("{} {} 401 auth header: {!r}\n".format(
                time.strftime("%Y-%m-%d %H:%M:%S"), self.client_address[0], auth))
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
        etag = '"{}"'.format(STORE.version)
        if self.headers.get("If-None-Match") == etag:
            self._send(304)
            return
        body = json.dumps(STORE.snapshot(), ensure_ascii=False).encode("utf-8")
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
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


# ------------------------------------------------------------------ push (CLI)

def push(event):
    cfg = load_config()
    import urllib.request
    url = "http://127.0.0.1:{}/v1/event".format(cfg["port"])
    req = urllib.request.Request(
        url, data=json.dumps(event).encode(),
        headers={"Authorization": "Bearer " + cfg["token"],
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status == 200
    except OSError as e:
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
