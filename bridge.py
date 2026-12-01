"""Tutor bridge: the forced SSH command for the student's key on the tutor PC.

The tutor PC runs Claude Code; the student PC runs the desktop client. The
client connects with an SSH key that is locked to this script in
administrators_authorized_keys (command="..."), so it never gets a shell. It
picks a mode with the SSH command string (SSH_ORIGINAL_COMMAND), and the bridge
does exactly one job:

  ping            -> one JSON line
  chat            -> first stdin line is JSON {"model","system_prompt","effort","mcp"}; then a
                     persistent Claude Code session speaking stream-json is
                     piped both ways until the client disconnects
  stt             -> stdin = WAV bytes until EOF; stdout = {"text": ...}
  tts             -> stdin = JSON {"text","voice"}; stdout = MP3 bytes
  parse           -> stdin = {"len": N[, "b64": true]} + image; stdout = UI elements
  put-tahesab     -> stdin = live app data pushed by a watcher on the student PC
  live            -> diagnostic: is a live digest available?
  speechd-restart -> restart the speech daemon

Settings: environment variables or tutor.env (see tutor.env.example).
"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import tutor_config as cfgmod

cfgmod.load_env()
HOME = Path.home()
CLAUDE = Path(cfgmod.path("TUTOR_CLAUDE_CLI", str(
    Path(os.environ.get("APPDATA", str(HOME / "AppData" / "Roaming"))) / "npm" / "claude.cmd")))
WORKDIR = Path(cfgmod.path("TUTOR_WORKDIR", str(HOME / "tutor-bridge")))
WATCH_SILENCE = 240  # s without any output while a question is pending
WATCH_RETRIES = 4    # API retry attempt that ends the session
BASE = Path(__file__).resolve().parent
LOGDIR = Path(cfgmod.path("TUTOR_LOG_DIR", str(BASE / "logs")))
NODE_DIR = cfgmod.path("TUTOR_NODE_DIR", r"C:\Program Files\nodejs")
PROXY = cfgmod.proxy()  # optional; empty = direct
MODELS = {"haiku", "sonnet", "opus"}
VOICES = {"fa-IR-FaridNeural", "fa-IR-DilaraNeural"}
WHISPER_MODEL = os.environ.get("TUTOR_WHISPER_MODEL", "large-v3-turbo")
STT_LANGUAGE = os.environ.get("TUTOR_STT_LANGUAGE", "fa")
DISABLED_TOOLS = (
    "Bash,Read,Write,Edit,Glob,Grep,WebFetch,WebSearch,NotebookEdit,TodoWrite,"
    "Task,BashOutput,KillShell,SlashCommand,ExitPlanMode,AskUserQuestion"
)


def log(line):
    try:
        LOGDIR.mkdir(parents=True, exist_ok=True)
        with open(LOGDIR / f"{time.strftime('%Y-%m-%d')}.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {line}\n")
    except OSError:
        pass


def out_json(obj):
    sys.stdout.buffer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def proxy_env():
    env = os.environ.copy()
    env["PATH"] = NODE_DIR + os.pathsep + env.get("PATH", "")
    if PROXY:
        for k in ("HTTPS_PROXY", "HTTP_PROXY"):
            env.setdefault(k, PROXY)
    env.setdefault("NO_PROXY", "localhost,127.0.0.1,::1")
    return env


# ------------------------------------------------------------------ chat

_live_last = {"text": None, "sections": None}


def _live_sections(text):
    """live.txt -> [(title, [indented lines])]; the first line is the header."""
    lines = [l for l in text.splitlines() if l.strip()]
    head, secs = (lines[0] if lines else ""), []
    for line in lines[1:]:
        if line.startswith("  ") and secs:
            secs[-1][1].append(line)
        else:
            secs.append((line, []))
    return head, secs


def live_delta(text):
    """Token saver: the full digest goes once per session; later messages carry only
    the lines that were added / changed / removed since the previous message."""
    head, secs = _live_sections(text)
    old = _live_last["sections"]
    _live_last["sections"] = secs
    if old is None:
        return ("[Tahesab live data, read automatically from the program's database; the student "
                "did not type this. Full state now; later messages show only what changed.]\n" + text)
    oldmap = {t.split("(")[0].strip(): set(b) for t, b in old}
    out = []
    for title, body in secs:
        key = title.split("(")[0].strip()
        before = oldmap.get(key)
        if before is None:
            out.append(title)
            out += body
            continue
        added = [l for l in body if l not in before]
        removed = [] if key.startswith("Change journal") else [l for l in before if l not in set(body)]
        if added or removed:
            out.append(title)
            out += added
            out += ["  (no longer present) " + l.strip() for l in removed][:15]
    if not out:
        return "[Tahesab live data: unchanged since the previous message.]"
    return ("[Tahesab live data - ONLY what changed since the previous message (everything else is as "
            "before; use tahesab_db for any detail):]\n" + head + "\n" + "\n".join(out))


# Pushed by a watcher on the student PC (put-tahesab). The watcher is not part of
# this repo; see README "Live app data" for the format.
TAHESAB_DIR = Path(cfgmod.path("TUTOR_LIVE_DIR", str(BASE / "tahesab-live")))


def put_tahesab():
    """stdin: {"b64": true} then one base64 line of gzip'd JSON {live, journal, dump, at}.
    The watcher on the student PC pushes here after every change: ssh from this side
    back to the student PC hangs inside an sshd session, so data flows student -> tutor only."""
    import base64
    import gzip
    try:
        json.loads(sys.stdin.buffer.readline().decode("utf-8"))
        payload = json.loads(gzip.decompress(base64.b64decode(sys.stdin.buffer.readline().strip())).decode("utf-8"))
        TAHESAB_DIR.mkdir(parents=True, exist_ok=True)
        for name, data in (("live.txt", payload.get("live") or ""), ("journal.jsonl", payload.get("journal") or ""),
                           ("dump.json", json.dumps(payload.get("dump") or {}, ensure_ascii=False))):
            tmp = TAHESAB_DIR / (name + ".tmp")
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:  # no \r\r\n doubling
                fh.write(data.replace("\r\n", "\n"))
            os.replace(tmp, TAHESAB_DIR / name)
        out_json({"type": "put-tahesab", "ok": True})
        return 0
    except Exception as e:
        log(f"put-tahesab failed {e!r}")
        out_json({"type": "put-tahesab", "ok": False, "error": str(e)[:200]})
        return 1


def fetch_tahesab_live():
    """The digest of Tahesab's database last pushed by the watcher on the student PC."""
    try:
        f = TAHESAB_DIR / "live.txt"
        if f.exists():
            age = time.time() - f.stat().st_mtime
            txt = f.read_text(encoding="utf-8").strip()
            if txt:
                return txt if age < 3600 else f"(digest is {int(age // 60)} min old: the student PC may be offline)\n" + txt
    except OSError as e:
        log(f"live read failed {e!r}")
    return None


def inject_tahesab(line):
    """Smart hook: append Tahesab's live data to every student message (full when changed)."""
    try:
        msg = json.loads(line.decode("utf-8"))
        content = msg.get("message", {}).get("content")
        if msg.get("type") != "user" or content is None:
            return line
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        if any(t.strip().startswith("/") and len(t.strip()) < 20 for t in texts):
            if any(t.strip() == "/clear" for t in texts):
                _live_last["text"] = _live_last["sections"] = None  # fresh context: resend full digest
            return line  # CLI commands like /clear
        live = fetch_tahesab_live()
        if live is None:
            note = "[Tahesab live data: unavailable right now (student PC unreachable); use tahesab_db or the screen.]"
        elif live == _live_last["text"]:
            note = "[Tahesab live data: unchanged since the previous message.]"
        else:
            note = live_delta(live)
            _live_last["text"] = live
        content.append({"type": "text", "text": note})
        msg["message"]["content"] = content
        return (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
    except Exception as e:  # never break the chat
        log(f"inject_tahesab failed: {e}")
        return line


def chat():
    first = sys.stdin.buffer.readline()
    try:
        cfg = json.loads(first.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        cfg = {}
    model = cfg.get("model") if cfg.get("model") in MODELS else "sonnet"
    system_prompt = str(cfg.get("system_prompt") or "You are a helpful assistant.")[:50000]
    # Passed as a file: claude.cmd runs through cmd.exe, whose 8191-char command
    # line limit breaks a long prompt (the session exits at once with code 1).
    WORKDIR.mkdir(parents=True, exist_ok=True)
    prompt_file = WORKDIR / f"system-prompt-{os.getpid()}.txt"
    prompt_file.write_text(system_prompt, encoding="utf-8")
    cmd = [
        str(CLAUDE), "-p",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--include-partial-messages", "--verbose",
        "--model", model,
        # Think properly before teaching: exact steps and math beat a fast guess.
        "--effort", cfg.get("effort") if cfg.get("effort") in ("low", "medium", "high", "xhigh") else "high",
        "--system-prompt-file", str(prompt_file),
        "--setting-sources", "",
        "--strict-mcp-config",
        "--disallowedTools", DISABLED_TOOLS,
    ]
    if cfg.get("mcp"):
        # Give the session hands on the student PC: only the tutor MCP tools, nothing on this PC.
        mcp_cfg = BASE / "tutor-mcp.json"
        mcp_cfg.write_text(json.dumps({"mcpServers": {"tutor": {
            "command": sys.executable, "args": [str(BASE / "tutor_mcp.py")]}}}), encoding="utf-8")
        cmd += ["--mcp-config", str(mcp_cfg), "--allowedTools", "mcp__tutor"]
    WORKDIR.mkdir(parents=True, exist_ok=True)
    log(f"chat start model={model} mcp={bool(cfg.get('mcp'))}")
    proc = subprocess.Popen(cmd, cwd=str(WORKDIR), env=proxy_env(), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)

    def pump_in():
        try:
            while True:
                line = sys.stdin.buffer.readline()
                if not line:
                    break
                line = inject_tahesab(line)
                state["pending"], state["last"] = True, time.time()
                proc.stdin.write(line)
                proc.stdin.flush()
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    # Watchdog (2026-11-25 incident: a 330k-token session got ECONNRESET on every
    # retry for 20+ min and the student saw nothing). Kill the session when a
    # question gets no output for WATCH_SILENCE s, or the API keeps retrying;
    # The client then starts a fresh, small session and reprimes it.
    state = {"pending": False, "last": time.time(), "killed": ""}

    def kill_tree(why):
        if state["killed"]:
            return
        state["killed"] = why
        log(f"watchdog kill: {why}")
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def watch():
        while proc.poll() is None:
            time.sleep(5)
            if state["pending"] and time.time() - state["last"] > WATCH_SILENCE:
                kill_tree(f"no output for {WATCH_SILENCE}s")

    threading.Thread(target=pump_in, daemon=True).start()
    threading.Thread(target=watch, daemon=True).start()
    for line in proc.stdout:
        state["last"] = time.time()
        if b'"api_retry"' in line:
            try:
                attempt = int(json.loads(line).get("attempt") or 0)
            except (ValueError, AttributeError):
                attempt = 0
            if attempt >= WATCH_RETRIES:
                kill_tree(f"api_retry attempt {attempt}")
                continue
        elif b'"type":"result"' in line or b'"type": "result"' in line:
            state["pending"] = False
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
    err = proc.stderr.read().decode("utf-8", "replace").strip()
    code = proc.wait()
    if state["killed"]:
        out_json({"type": "bridge_error", "message":
                  "اتصال به Claude چند بار قطع شد؛ جلسه تازه شد. همان پیام را دوباره بفرست."})
    elif code != 0 and err:
        out_json({"type": "bridge_error", "message": err[-1500:]})
    log(f"chat end code={code}" + (f" err={err[-300:]!r}" if code and err else ""))
    try:
        prompt_file.unlink()
    except OSError:
        pass
    return code


# ------------------------------------------------------------------- stt

_whisper = None


def stt():
    """Input must be a 16-bit PCM WAV (the client records 16 kHz mono).

    Decoded with the standard library instead of PyAV: PyAV's open() is broken
    against this faster-whisper build on Windows N.
    """
    import io
    import wave

    import numpy as np

    data = sys.stdin.buffer.read()
    if not data:
        out_json({"error": "no audio"})
        return 2
    os.environ.update({k: v for k, v in proxy_env().items() if k.endswith("PROXY")})
    try:
        with wave.open(io.BytesIO(data)) as w:
            rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
            frames = w.readframes(w.getnframes())
        if width != 2:
            raise ValueError("need 16-bit PCM WAV")
        audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
        if ch > 1:
            audio = audio.reshape(-1, ch).mean(axis=1)
        if rate != 16000:
            n = int(len(audio) * 16000 / rate)
            audio = np.interp(np.linspace(0, len(audio), n, endpoint=False), np.arange(len(audio)), audio).astype(np.float32)
        # CUDA 12 runtime from the nvidia-cublas-cu12 / nvidia-cudnn-cu12 wheels.
        try:
            import nvidia.cublas
            import nvidia.cudnn
            for pkg in (nvidia.cublas, nvidia.cudnn):
                for p in pkg.__path__:
                    b = os.path.join(p, "bin")
                    if os.path.isdir(b):
                        os.add_dll_directory(b)
                        os.environ["PATH"] = b + os.pathsep + os.environ.get("PATH", "")
        except Exception:
            pass
        from faster_whisper import WhisperModel

        def run(device, compute):
            m = WhisperModel(WHISPER_MODEL, device=device, compute_type=compute)
            segs, inf = m.transcribe(audio, language=STT_LANGUAGE, vad_filter=True, beam_size=5)
            return " ".join(s.text.strip() for s in segs).strip(), inf

        try:  # the GPU needs CUDA 12 runtime DLLs; fall back to CPU without them
            text, info = run("cuda", "float16")
        except Exception:
            text, info = run("cpu", "int8")
        out_json({"text": text, "language": info.language})
        log(f"stt ok chars={len(text)}")
        return 0
    except Exception as e:
        out_json({"error": f"stt failed: {e}"})
        log(f"stt error {e}")
        return 1


# ------------------------------------------------------------------- tts

def tts():
    try:
        req = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return 2
    text = str(req.get("text") or "").strip()[:6000]
    voice = req.get("voice") if req.get("voice") in VOICES else "fa-IR-FaridNeural"
    if not text:
        return 2
    import asyncio
    import edge_tts

    async def run():
        chunks = []
        com = edge_tts.Communicate(text, voice, proxy=PROXY or None)
        async for c in com.stream():
            if c["type"] == "audio":
                chunks.append(c["data"])
        return b"".join(chunks)

    try:
        audio = asyncio.run(run())
    except Exception as e:
        log(f"tts error {e}")
        return 1
    sys.stdout.buffer.write(audio)
    sys.stdout.buffer.flush()
    log(f"tts ok bytes={len(audio)}")
    return 0


# --------------------------------------------------------- speech daemon

SPEECHD = "http://127.0.0.1:8771"


def _daemon_post(path, body, timeout=120):
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # localhost: never via a proxy
    req = urllib.request.Request(SPEECHD + path, data=body, method="POST")
    with opener.open(req, timeout=timeout) as r:
        return r.read()


def _ensure_daemon():
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        opener.open(SPEECHD + "/health", timeout=1).read()
        return True
    except Exception:
        pass
    # Started through WMI, not as our child: a child of the SSH session keeps the
    # session open until it exits (measured: the client hung after the reply).
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = str(pyw if pyw.exists() else sys.executable)
    ps = (f"Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments "
          f"@{{CommandLine='\"{exe}\" \"{BASE / 'speechd.py'}\"'; CurrentDirectory='{BASE}'}} | Out-Null")
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"speechd spawn failed: {e}")
        return False
    for _ in range(40):
        time.sleep(0.5)
        try:
            opener.open(SPEECHD + "/health", timeout=1).read()
            return True
        except Exception:
            continue
    return False


def _read_wav():
    """Read exactly one WAV from stdin using its RIFF size, so no EOF is needed.

    Windows OpenSSH does not always deliver EOF for small piped inputs, which
    left a request hanging; sizes from the header avoid depending on it.
    """
    inp = sys.stdin.buffer
    head = inp.read(8)
    if head[:1] == b"{":  # JSON header + one base64 line (the app's framing)
        import base64
        hdr_line = head + inp.readline()
        try:
            if json.loads(hdr_line.decode("utf-8")).get("b64"):
                return base64.b64decode(inp.readline().strip() or b"")
        except (ValueError, UnicodeDecodeError):
            return b""
    if len(head) < 8 or head[:4] != b"RIFF":
        return head + inp.read()
    size = int.from_bytes(head[4:8], "little")
    body = bytearray()
    while len(body) < size:
        chunk = inp.read(min(65536, size - len(body)))
        if not chunk:
            break
        body += chunk
    return head + bytes(body)


def _read_json_line():
    return sys.stdin.buffer.readline()


VISIOND = "http://127.0.0.1:8772"
VISION_PY = Path(cfgmod.path("TUTOR_VISION_PYTHON", str(BASE / "vision-venv" / "Scripts" / "pythonw.exe")))


def _ensure_visiond():
    """Same WMI start trick as the speech daemon, inside the vision venv."""
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        opener.open(VISIOND + "/health", timeout=1).read()
        return True
    except Exception:
        pass
    if not VISION_PY.exists():
        return False
    ps = (f"Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments "
          f"@{{CommandLine='\"{VISION_PY}\" \"{BASE / 'visiond.py'}\"'; CurrentDirectory='{BASE}'}} | Out-Null")
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"visiond spawn failed: {e}")
        return False
    for _ in range(120):  # torch + models take a while on the first start
        time.sleep(0.5)
        try:
            opener.open(VISIOND + "/health", timeout=1).read()
            return True
        except Exception:
            continue
    return False


def parse_screen():
    """stdin: one JSON line {"len": N} then exactly N image bytes (no EOF needed)."""
    import urllib.request
    try:
        hdr = json.loads(sys.stdin.buffer.readline().decode("utf-8"))
        n = int(hdr.get("len", 0))
    except (ValueError, UnicodeDecodeError):
        out_json({"error": "bad header"})
        return 2
    log(f"parse header len={n}")
    data = bytearray()
    if hdr.get("b64"):  # one base64 line: binary stdin stalls Windows OpenSSH
        import base64
        data = bytearray(base64.b64decode(sys.stdin.buffer.readline().strip() or b""))
        n = len(data)
    raw = sys.stdin.buffer.raw if hasattr(sys.stdin.buffer, "raw") else sys.stdin.buffer
    while len(data) < n:
        chunk = raw.read(min(65536, n - len(data)))
        if not chunk:
            break
        data += chunk
    log(f"parse read {len(data)}/{n}")
    if not data or not _ensure_visiond():
        out_json({"error": "vision service unavailable"})
        return 1
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        req = urllib.request.Request(VISIOND + "/parse", data=bytes(data), method="POST")
        with opener.open(req, timeout=90) as r:
            body = r.read()
    except Exception as e:
        out_json({"error": f"parse failed: {e}"})
        return 1
    sys.stdout.buffer.write(body.rstrip(b"\n") + b"\n")
    sys.stdout.buffer.flush()
    log(f"parse ok bytes_in={len(data)}")
    return 0


def stt_fast():
    data = _read_wav()
    if _ensure_daemon():
        try:
            sys.stdout.buffer.write(_daemon_post("/stt", data).rstrip(b"\n") + b"\n")
            sys.stdout.buffer.flush()
            log("stt via daemon")
            return 0
        except Exception as e:
            log(f"daemon stt failed: {e}")
    sys.stdin = type("S", (), {"buffer": __import__("io").BytesIO(data)})()
    return stt()


def tts_fast():
    body = _read_json_line()
    if _ensure_daemon():
        try:
            audio = _daemon_post("/tts", body)
            sys.stdout.buffer.write(audio)
            sys.stdout.buffer.flush()
            log(f"tts via daemon bytes={len(audio)}")
            return 0
        except Exception as e:
            log(f"daemon tts failed: {e}")
    sys.stdin = type("S", (), {"buffer": __import__("io").BytesIO(body)})()
    return tts()


def main():
    mode = (os.environ.get("SSH_ORIGINAL_COMMAND") or (sys.argv[1] if len(sys.argv) > 1 else "ping")).strip().split(" ")[0].lower()
    if mode == "put-tahesab":
        return put_tahesab()
    if mode == "live":  # diagnostic: can this context read Tahesab's live digest?
        live = fetch_tahesab_live()
        out_json({"type": "live", "ok": live is not None, "chars": len(live or "")})
        return 0
    if mode == "chat":
        return chat()
    if mode == "stt":
        return stt_fast()
    if mode == "tts":
        return tts_fast()
    if mode == "parse":
        return parse_screen()
    if mode == "speechd-restart":
        # The daemon runs with the SSH session's elevated token, so only a
        # session like this one can stop it (to load a new speechd.py).
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "$p=(Get-NetTCPConnection -LocalPort 8771 -State Listen -ErrorAction SilentlyContinue).OwningProcess;"
                        "if($p){Stop-Process -Id $p -Force}"], capture_output=True, timeout=30)
        out_json({"restarted": _ensure_daemon()})
        return 0
    out_json({"type": "pong", "host": os.environ.get("COMPUTERNAME", ""), "claude": CLAUDE.exists()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
