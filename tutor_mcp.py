"""MCP server (stdio) that lets the tutor's Claude session act on the student's desktop.

Claude runs on the tutor PC; the student's screen and mouse live on the student
PC. The desktop client on the student PC exposes a localhost-only control server
(127.0.0.1:8790, token-protected) inside the student's desktop session. This
server reaches it through an SSH port forward over the LAN
(`ssh -L 18790:127.0.0.1:8790 $TUTOR_SSH_HOST`, key-based login tutor PC ->
student PC must already work) and offers it to Claude as MCP tools. It also
serves the local Tahesab knowledge folder and the live data pushed by the bridge.

Settings: environment variables or tutor.env (see tutor.env.example).

Plain JSON-RPC over stdio (no `mcp` package), protocol 2024-11-05.
"""
import base64
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import tutor_config as cfgmod

cfgmod.load_env()
LOCAL_PORT = int(os.environ.get("TUTOR_LOCAL_PORT", "18790"))
REMOTE = os.environ.get("TUTOR_CONTROL_ADDR", "127.0.0.1:8790")
SSH_HOST = os.environ.get("TUTOR_SSH_HOST", "student-pc")
# Read on the student PC with `cmd /c type`, so %VARS% expand there. ';'-separated.
TOKEN_PATHS = tuple(p.strip() for p in os.environ.get(
    "TUTOR_TOKEN_PATHS", r"%USERPROFILE%\.moonwalker\control.token").split(";") if p.strip())
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SSH = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe")
if not os.path.exists(SSH):
    SSH = "ssh"

_tunnel = None
_token = None
_lock = threading.Lock()


def _log(msg):
    try:
        d = cfgmod.path("TUTOR_LOG_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs"))
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"mcp-{time.strftime('%Y-%m-%d')}.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except OSError:
        pass


def _ssh(args, timeout=15):
    # -n + DEVNULL: ssh must never read this server's stdin (the JSON-RPC pipe).
    return subprocess.run([SSH, "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", SSH_HOST, *args],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, creationflags=NO_WINDOW)


def _ensure():
    """Open the tunnel and read the current token (it changes on every app start)."""
    global _tunnel, _token
    with _lock:
        if _tunnel is None or _tunnel.poll() is not None:
            _tunnel = subprocess.Popen(
                [SSH, "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                 "-o", "ServerAliveInterval=15", "-L", f"{LOCAL_PORT}:{REMOTE}", SSH_HOST],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW)
            time.sleep(1.2)
            _token = None
        if not _token:
            for p in TOKEN_PATHS:
                r = _ssh(["cmd", "/c", "type", p])
                tok = r.stdout.decode("ascii", "ignore").strip()
                if r.returncode == 0 and len(tok) >= 32:
                    _token = tok
                    break
        if not _token:
            raise RuntimeError("The student PC is not reachable or the client app is not running there.")


def call(path, payload=None, timeout=60):
    """POST to the student PC's control server; retry once after re-reading the token."""
    global _token, _tunnel
    for attempt in (1, 2):
        _ensure()
        req = urllib.request.Request(
            f"http://127.0.0.1:{LOCAL_PORT}{path}", method="POST",
            data=json.dumps(payload or {}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Token": _token})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 1:
                _token = None
                continue
            return {"error": f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}"}
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            if _tunnel is not None:
                _tunnel.kill()
                _tunnel = None
            if attempt == 2:
                return {"error": f"student PC unreachable: {e}"}
    return {"error": "unauthorised"}


# --------------------------------------------------------------- tools

def _num(d, k):
    return {"type": "number", "description": d} if k else {"type": "number"}


TOOLS = [
    {"name": "desktop_screenshot", "description": "Screenshot of the student's whole screen. Call it before acting and after each action to check the result.",
     "inputSchema": {"type": "object", "properties": {"max_width": {"type": "integer", "default": 1400}}}},
    {"name": "desktop_elements", "description": "UI elements of the foreground window on the student PC (UI Automation; falls back to vision parsing). Returns ids, names, types and screen rectangles. Prefer clicking by id.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "desktop_click", "description": "Click on the student PC, by element id (preferred) or screen pixel x/y. Set risky=true when the click saves, posts, deletes or otherwise changes accounting data; the user at the student PC is then asked to confirm.",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "integer"}, "x": {"type": "number"}, "y": {"type": "number"},
         "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
         "double": {"type": "boolean", "default": False}, "risky": {"type": "boolean", "default": False}}}},
    {"name": "desktop_type", "description": "Type text (Persian or English) into the focused field on the student PC.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}, "risky": {"type": "boolean", "default": False}}, "required": ["text"]}},
    {"name": "desktop_key", "description": "Press a key or chord on the student PC, e.g. enter, tab, esc, f2, ctrl+s, alt+f4. risky=true for save/post/delete.",
     "inputSchema": {"type": "object", "properties": {"combo": {"type": "string"}, "risky": {"type": "boolean", "default": False}}, "required": ["combo"]}},
    {"name": "desktop_scroll", "description": "Scroll at screen x/y on the student PC; dy>0 scrolls up, dy<0 down (wheel notches).",
     "inputSchema": {"type": "object", "properties": {"x": {"type": "number"}, "y": {"type": "number"}, "dy": {"type": "integer"}}, "required": ["dy"]}},
    {"name": "desktop_move", "description": "Move the mouse pointer on the student PC to screen x/y (to show the student where something is).",
     "inputSchema": {"type": "object", "properties": {"x": {"type": "number"}, "y": {"type": "number"}}, "required": ["x", "y"]}},
    {"name": "desktop_drag", "description": "Drag on the student PC from [x,y] to [x,y].",
     "inputSchema": {"type": "object", "properties": {"from": {"type": "array", "items": {"type": "number"}}, "to": {"type": "array", "items": {"type": "number"}}}, "required": ["from", "to"]}},
    {"name": "desktop_windows", "description": "List top-level windows on the student PC (title, process, hwnd, rect, foreground).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "desktop_focus", "description": "Bring a window on the student PC to the foreground by hwnd.",
     "inputSchema": {"type": "object", "properties": {"hwnd": {"type": "integer"}}, "required": ["hwnd"]}},
    {"name": "desktop_launch", "description": "Start a program on the student PC by path or Start-menu name (e.g. 'ته حساب').",
     "inputSchema": {"type": "object", "properties": {"path_or_name": {"type": "string"}}, "required": ["path_or_name"]}},
    {"name": "desktop_status", "description": "Whether the client app on the student PC is reachable and AI control is enabled.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "tahesab_menus", "description": "Full menu tree of the Tahesab Windows program (menus.txt in the knowledge folder). Use it before naming any menu path.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "tahesab_search", "description": "Search the Tahesab tutorial passages in the knowledge folder (docs.json: title, url, text) for how to do something. Query in Persian, e.g. 'ثبت فروش کار ساخته' or 'سند افتتاحیه'. Returns the best passages with source URLs.",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "default": 5}}, "required": ["query"]}},
    {"name": "tahesab_rules", "description": "Full reference of Tahesab's conventions: how to type weight/عیار/amount/date, document types and their effect on balances, accounts, tags, shortcut keys, on-screen colours and indicators, reports, common errors, settings, and how typed fields map to database columns. section = a word from a heading to get just that part (e.g. 'میانبر', 'نشانگر', 'اتیکت').",
     "inputSchema": {"type": "object", "properties": {"section": {"type": "string"}}}},
    {"name": "tahesab_exercise", "description": "The current practice exercise (file in the knowledge folder). part='student' = the brief the student follows; part='key' = the teacher's answer key (final balances, invoice amounts, common mistakes) - use it only to check work, never reveal numbers before the student answers. name = exercise file stem (default: the current one).",
     "inputSchema": {"type": "object", "properties": {"part": {"type": "string", "enum": ["student", "key"], "default": "student"}, "name": {"type": "string"}}}},
    {"name": "tahesab_db", "description": "Read-only SQL (Access/Jet dialect, SELECT only, TOP n instead of LIMIT) on the latest copy of the app's database pushed from the student PC (dump.json). Use mode='tables' to list tables and mode='schema' to list a table's columns. Wrap reserved column names in brackets, e.g. [no], [Count], [Check], [Status]. mode='schema' with table to list columns; mode='tables' for row counts.",
     "inputSchema": {"type": "object", "properties": {"mode": {"type": "string", "enum": ["query", "schema", "tables"], "default": "query"}, "sql": {"type": "string"}, "table": {"type": "string"}}}},
    {"name": "tahesab_journal", "description": "Full change journal of the app's database on the student PC: every row added, edited or deleted since the watcher started, with time. Use it to know what the student did (including deletions he did not mention). tail = number of last lines.",
     "inputSchema": {"type": "object", "properties": {"tail": {"type": "integer", "default": 80}}}},
    {"name": "tahesab_lesson", "description": "The tutor's Tahesab curriculum: a lesson with goal, exact menu path, accounting idea, steps, exercises, how to check, common mistakes. id like 'L00', 'L05'; omit id for the lesson list.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}}},
    {"name": "tahesab_ui", "description": "Complete map of Tahesab's screens, extracted from the program itself: every window, its exact on-screen fields, buttons, function keys, options, tabs, grid columns, right-click menus, messages and DB columns; plus menu->window index, how-to recipes, settings, reports, program messages and a data dictionary. Use BEFORE naming any field, button, tab, key or path. form = window id (e.g. 'TADDINSANAD', 'TKHAR_SAKHTE') or its title -> the full card. query = Persian words (e.g. 'اجرت طلایی فروش', 'سند افتتاحیه سکه', 'گرد کردن مالیات') -> best matching sections. topic = index (menu->window) | howto (recipes) | settings | reports | messages | db (data dictionary) | fields (every DB column -> window/label/input where it is typed, which operation writes it) | how (how the whole program works: document cycle, balances, tag lifecycle, SQL checks) | cards, to restrict the search (or alone to get that document's headings).",
     "inputSchema": {"type": "object", "properties": {"form": {"type": "string"}, "query": {"type": "string"},
                                                     "topic": {"type": "string", "enum": ["index", "howto", "settings", "reports", "messages", "db", "fields", "how", "cards"]},
                                                     "limit": {"type": "integer", "default": 4}}}},
]

_HERE = os.path.dirname(os.path.abspath(__file__))
# Your own knowledge folder (not shipped; see README "Knowledge folder format").
KB = cfgmod.path("TUTOR_KB_DIR", os.path.join(_HERE, "knowledge", "tahesab"))
DEFAULT_EXERCISE = os.environ.get("TUTOR_DEFAULT_EXERCISE", "exercise")
_docs = None


def _norm(s):
    s = s.replace("ي", "ی").replace("ك", "ک").replace("ة", "ه").replace("أ", "ا").replace("إ", "ا")
    s = re.sub(r"[ً-ْٰ‌‏‎]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _kb_read(name):
    try:
        with open(os.path.join(KB, name), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


LIVE_DIR = cfgmod.path("TUTOR_LIVE_DIR", os.path.join(_HERE, "tahesab-live"))  # pushed via bridge put-tahesab


def _db_local(args):
    """Read-only SQL over the latest pushed copy of Tahesab's tables (in-memory SQLite).
    Accepts the Access habits the tutor knows: SELECT TOP n ... becomes LIMIT n."""
    import sqlite3
    try:
        with open(os.path.join(LIVE_DIR, "dump.json"), encoding="utf-8") as f:
            dump = json.load(f)
        age = int((time.time() - os.path.getmtime(os.path.join(LIVE_DIR, "dump.json"))) // 60)
    except (OSError, ValueError):
        return "no database copy pushed yet (watcher on the student PC not running?)"
    con = sqlite3.connect(":memory:")
    for table, rows in dump.items():
        cols = []
        for r in rows:
            for k in r:
                if k not in cols:
                    cols.append(k)
        if not cols:
            continue
        con.execute(f'CREATE TABLE "{table}" ({", ".join(chr(34) + c + chr(34) for c in cols)})')
        con.executemany(f'INSERT INTO "{table}" VALUES ({", ".join("?" * len(cols))})',
                        [[(json.dumps(r.get(c), ensure_ascii=False) if isinstance(r.get(c), (list, dict)) else r.get(c)) for c in cols] for r in rows])
    mode = args.get("mode") or "query"
    if mode == "tables":
        return json.dumps({t: len(r) for t, r in dump.items() if r}, ensure_ascii=False) + f"  (copy {age} min old)"
    if mode == "schema":
        t = args.get("table") or ""
        rows = dump.get(t) or []
        return json.dumps(sorted({k for r in rows for k in r}), ensure_ascii=False) if rows else f"table {t} is empty or unknown (only non-empty columns are kept)"
    sql = str(args.get("sql") or "").strip().rstrip(";")
    if not re.match(r"(?is)^select\b", sql) or re.search(r"(?i)\b(insert|update|delete|drop|alter|create|attach|pragma)\b", sql):
        return "only SELECT queries"
    m = re.match(r"(?is)^select\s+(distinct\s+)?top\s+(\d+)\s+(.*)$", sql)
    if m:
        sql = f"SELECT {m.group(1) or ''}{m.group(3)} LIMIT {m.group(2)}"
    try:
        cur = con.execute(sql)
        names = [d[0] for d in cur.description]
        out = [{k: v for k, v in zip(names, row) if v not in (None, "")} for row in cur.fetchmany(200)]
        return json.dumps({"rows": out, "copy_age_min": age}, ensure_ascii=False)
    except sqlite3.Error as e:
        return f"error: {e} (empty columns are not stored, so a missing column means it is empty everywhere)"


UI_TOPICS = {"index": ["ui-index.md"], "howto": ["howto.md"], "settings": ["settings.md"], "reports": ["reports.md"],
             "messages": ["messages.md"], "db": ["db-dictionary.md"], "how": ["how-it-works.md"]}
_ui = None


def _ui_load():
    """Chunks (topic, title, text, normtext) of every card in ui/ and every reference file, split at ##/### headings."""
    global _ui
    if _ui is not None:
        return _ui
    _ui = []
    files = []
    ud = os.path.join(KB, "ui")
    if os.path.isdir(ud):
        files += [("cards", os.path.join(ud, f)) for f in sorted(os.listdir(ud)) if f.endswith(".md")]
    for t, names in UI_TOPICS.items():
        files += [(t, os.path.join(KB, n)) for n in names]
    fd = os.path.join(KB, "fields")  # column -> on-screen label maps, one file per table group
    if os.path.isdir(fd):
        files += [("fields", os.path.join(fd, f)) for f in sorted(os.listdir(fd)) if f.endswith(".md")]
    for topic, path in files:
        try:
            with open(path, encoding="utf-8") as f:
                txt = f.read()
        except OSError:
            continue
        if not txt.strip():
            continue
        head = txt.splitlines()[0].lstrip("# ").strip()
        # a card's header block (title, opened-from, tables, keywords) is glued to every chunk so a hit names its window
        hdr = "\n".join(l for l in txt.splitlines()[:6] if l.startswith(("#", ">"))) if topic == "cards" else "# " + head
        for part in re.split(r"(?m)^(?=#{2,3} )", txt):
            if not part.strip():
                continue
            sub = part.splitlines()[0].lstrip("# ").strip()
            body = part if part.startswith("# ") else hdr + "\n" + part
            _ui.append((topic, f"{head} › {sub}", body, _norm(body)))
    return _ui


def _ui_card(form):
    ud = os.path.join(KB, "ui")
    if not os.path.isdir(ud):
        return "UI cards not installed"
    names = [f[:-3] for f in os.listdir(ud) if f.endswith(".md")]
    key = form.strip().upper()
    cand = [n for n in names if n.upper() in (key, "T" + key)]
    if cand and "__" in cand[0]:  # a single part of a split card, e.g. TADDINSANAD__kar
        with open(os.path.join(ud, cand[0] + ".md"), encoding="utf-8") as f:
            return f.read()
    if not cand:  # by on-screen title
        q = _norm(form)
        for n in names:
            if "__" in n:
                continue
            with open(os.path.join(ud, n + ".md"), encoding="utf-8") as f:
                first = _norm(f.readline())
            if q and q in first:
                cand.append(n)
    if not cand:
        return f"no window '{form}'. Use query= to search, or topic='index' for the list."
    base = cand[0]
    parts = [base] + sorted(n for n in names if n.startswith(base + "__"))
    out = []
    for n in parts:
        with open(os.path.join(ud, n + ".md"), encoding="utf-8") as f:
            out.append(f.read())
    txt = "\n\n".join(out)
    if len(txt) > 28000 and len(parts) > 1:  # too big for one reply: overview + the part ids to ask for
        txt = out[0] + "\n\n(This window has more parts; call tahesab_ui with form=" + " / form=".join(parts[1:]) + ")"
    if len(cand) > 1:
        txt = f"(other windows with this title: {', '.join(cand[1:])})\n" + txt
    return txt


def _ui_tool(args):
    form = str(args.get("form") or "").strip()
    if form:
        return _ui_card(form)
    topic = str(args.get("topic") or "").strip()
    q = _norm(str(args.get("query") or ""))
    chunks = [c for c in _ui_load() if not topic or c[0] == topic]
    if not chunks:
        return "UI knowledge not installed" if not topic else f"topic {topic} empty"
    if not q:
        if topic:
            return "Headings (call again with query=):\n" + "\n".join(c[1] for c in chunks)[:12000]
        return "give form= or query= (topic optional)"
    words = [w for w in q.split() if len(w) > 1]
    scored = []
    for c in chunks:
        t = c[3]
        covered = sum(w in t for w in words)
        if not covered:
            continue
        s = covered * 10 + sum(min(t.count(w), 5) for w in words) + 4 * sum(w in _norm(c[1]) for w in words) + 8 * (q in t)
        if c[0] in ("howto", "index"):
            s += 2
        scored.append((s, c))
    scored.sort(key=lambda x: -x[0])
    lim = max(1, min(int(args.get("limit") or 4), 8))
    out, size = [], 0
    for _, c in scored[:lim]:
        body = c[2][:7000]
        out.append(f"### [{c[0]}] {c[1]}\n{body}")
        size += len(body)
        if size > 16000:
            break
    return "\n\n".join(out) if out else "no match; try other words or topic='index'"


def kb_tool(name, args):
    global _docs
    if name == "tahesab_ui":
        return _ui_tool(args)
    if name == "tahesab_menus":
        return _kb_read("menus.txt") or "menus.txt missing"
    if name == "tahesab_rules":
        txt = _kb_read("rules.md") or "rules.md missing"
        sec = str(args.get("section") or "").strip()
        parts = re.split(r"(?m)^(?=#{1,3} )", txt)
        heads = [p.splitlines()[0] for p in parts if p.strip()]
        if sec:
            hit = [p for p in parts if p.strip() and sec in p.splitlines()[0]]
            if not hit:  # search inside bullets instead of dumping 130 KB
                hit = ["\n".join(l for l in txt.splitlines() if sec in l)[:6000]]
            return "\n".join(hit)[:12000]
        return "Sections (call again with section=<a word from one>):\n" + "\n".join(heads)
    if name == "tahesab_lesson":
        cur = _kb_read("curriculum.md")
        if not cur:
            return "curriculum.md missing"
        parts = re.split(r"(?m)^(?=## L\d+)", cur)
        lid = str(args.get("id") or "").strip().upper()
        if not lid:
            return "\n".join(p.splitlines()[0] for p in parts if p.startswith("## L"))
        if re.fullmatch(r"L?\d+", lid):
            lid = "L%02d" % int(lid.lstrip("L"))
        for p in parts:
            if p.startswith(f"## {lid} ") or p.startswith(f"## {lid}·"):
                return p.strip()
        return f"lesson {lid} not found"
    if name == "tahesab_exercise":
        stem = str(args.get("name") or _kb_read("current-exercise.txt").strip() or DEFAULT_EXERCISE)
        stem = re.sub(r"[^\w\-]", "", stem)
        txt = _kb_read(stem + ".md")
        if not txt:
            return f"exercise {stem} not found"
        if not args.get("name") and stem == (_kb_read("current-exercise.txt").strip() or DEFAULT_EXERCISE):
            return "The current exercise (brief + teacher key) is already in your instructions; use it from there."
        brief, _, key = txt.partition("=== KEY ===")
        return key.strip() if args.get("part") == "key" else brief.strip()
    if name == "tahesab_db":
        return _db_local(args)
    if name == "tahesab_journal":
        n = max(1, min(int(args.get("tail") or 80), 400))
        try:
            with open(os.path.join(LIVE_DIR, "journal.jsonl"), encoding="utf-8") as f:
                lines = [l.rstrip("\n") for l in f if l.strip()]
            return "\n".join(lines[-n:]) or "no changes recorded yet"
        except OSError:
            return "no journal pushed yet (watcher on the student PC not running?)"
    if name == "tahesab_search":
        if _docs is None:
            try:
                with open(os.path.join(KB, "docs.json"), encoding="utf-8") as f:
                    _docs = [(d, _norm(d["title"] + " " + d["text"])) for d in json.load(f)]
            except (OSError, ValueError):
                _docs = []
        q = _norm(str(args.get("query", "")))
        words = [w for w in q.split() if len(w) > 1]
        if not words:
            return "empty query"
        scored = []
        for d, t in _docs:
            s = sum(t.count(w) for w in words) + 3 * sum(w in _norm(d["title"]) for w in words)
            s += 5 * (q in t)
            covered = sum(w in t for w in words)
            if covered:
                scored.append((covered * 10 + s, d))
        scored.sort(key=lambda x: -x[0])
        lim = max(1, min(int(args.get("limit") or 3), 8))
        out = [f"### {d['title']}\n{d['url']}\n{d['text']}" for _, d in scored[:lim]]
        return "\n\n".join(out) if out else "no match; try other words"
    return f"unknown tool {name}"

ROUTES = {"desktop_screenshot": "/screenshot", "desktop_elements": "/elements", "desktop_click": "/click",
          "desktop_type": "/type", "desktop_key": "/key", "desktop_scroll": "/scroll", "desktop_move": "/move",
          "desktop_drag": "/drag", "desktop_windows": "/windows", "desktop_focus": "/focus",
          "desktop_launch": "/launch", "desktop_status": "/status"}


def run_tool(name, args):
    if name.startswith("tahesab_"):  # local knowledge, no student PC needed
        txt = kb_tool(name, args)
        _log(f"{name} -> {len(txt)} chars" + (f" | {txt[:160]!r}" if name in ("tahesab_db", "tahesab_journal") and len(txt) < 400 else ""))
        return [{"type": "text", "text": txt[:30000]}], False
    route = ROUTES.get(name)
    if not route:
        return [{"type": "text", "text": f"unknown tool {name}"}], True
    try:
        res = call(route, args, timeout=120 if name in ("desktop_click", "desktop_key", "desktop_type") else 60)
    except Exception as e:
        return [{"type": "text", "text": str(e)}], True
    if res.get("needs_confirm"):  # risky action: the user approves in the client's panel, the app runs it
        cid, deadline = res.get("confirm_id"), time.time() + 120
        while time.time() < deadline:
            time.sleep(1)
            st = call("/confirm_status", {"confirm_id": cid})
            if st.get("state") in ("done", "rejected", "failed"):
                res = {"confirmed": st["state"] == "done", **st}
                break
        else:
            res = {"error": "the user did not confirm within 2 minutes"}
    _log(f"{name} -> {'error' if 'error' in res else 'ok'}")
    if name == "desktop_screenshot" and res.get("png_b64"):
        meta = {k: v for k, v in res.items() if k != "png_b64"}
        return [{"type": "image", "data": res["png_b64"], "mimeType": "image/png"},
                {"type": "text", "text": json.dumps(meta, ensure_ascii=False)}], False
    return [{"type": "text", "text": json.dumps(res, ensure_ascii=False)[:20000]}], "error" in res


# ------------------------------------------------------------ JSON-RPC

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    # MCP speaks UTF-8; the Windows console default (cp1252) breaks on Persian.
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mid, method = msg.get("id"), msg.get("method")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": msg.get("params", {}).get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "tutor", "version": "0.1.0"}}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            p = msg.get("params", {})
            content, is_error = run_tool(p.get("name"), p.get("arguments") or {})
            send({"jsonrpc": "2.0", "id": mid, "result": {"content": content, "isError": is_error}})
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}})


if __name__ == "__main__":
    main()
