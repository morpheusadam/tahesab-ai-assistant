"""Tutor speech daemon: keeps Whisper loaded on the GPU and Edge TTS warm.

Loading large-v3-turbo costs ~4 s and the Python start ~1 s, which made every
voice message feel slow when the bridge did it per request. This daemon binds
to 127.0.0.1 only (never reachable from the LAN), is started on demand by the
bridge, and exits by itself after IDLE_EXIT seconds without a request.

POST /stt  body = 16-bit PCM WAV        -> {"text": ...} | {"error": ...}
POST /tts  body = {"text","voice"} JSON -> audio/mpeg bytes
GET  /health                            -> "ok"

Settings: environment variables or tutor.env (see tutor.env.example).
"""
import asyncio
import io
import json
import os
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import tutor_config

tutor_config.load_env()
HOST, PORT = "127.0.0.1", 8771
PROXY = tutor_config.proxy()  # optional; empty = direct
WHISPER_MODEL = os.environ.get("TUTOR_WHISPER_MODEL", "large-v3-turbo")
STT_LANGUAGE = os.environ.get("TUTOR_STT_LANGUAGE", "fa")
VOICES = {"fa-IR-FaridNeural", "fa-IR-DilaraNeural"}
IDLE_EXIT = 3 * 3600

_last = time.time()
_model = None
_model_lock = threading.Lock()


def _cuda_dlls():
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


def _get_model():
    global _model
    with _model_lock:
        if _model is None:
            _cuda_dlls()
            from faster_whisper import WhisperModel
            try:
                m = WhisperModel(WHISPER_MODEL, device="cuda", compute_type="float16")
                import numpy as np
                list(m.transcribe(np.zeros(16000, dtype=np.float32), language=STT_LANGUAGE)[0])
                _model = m
            except Exception:
                _model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
        return _model


def stt(data: bytes) -> dict:
    import numpy as np
    with wave.open(io.BytesIO(data)) as w:
        rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        frames = w.readframes(w.getnframes())
    if width != 2:
        return {"error": "need 16-bit PCM WAV"}
    audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        audio = audio.reshape(-1, ch).mean(axis=1)
    if rate != 16000:
        n = int(len(audio) * 16000 / rate)
        audio = np.interp(np.linspace(0, len(audio), n, endpoint=False),
                          np.arange(len(audio)), audio).astype(np.float32)
    segs, info = _get_model().transcribe(audio, language=STT_LANGUAGE, vad_filter=True, beam_size=5)
    return {"text": " ".join(s.text.strip() for s in segs).strip(), "language": info.language}


GEMINI_TTS_MODELS = ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts")
GEMINI_VOICE = "Kore"
_gemini_off_until = 0.0  # set after a quota error, so we fall back to Edge for a while


def _gemini_key() -> str:
    """GEMINI_API_KEY from the environment or the user's registry environment."""
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                key = winreg.QueryValueEx(k, "GEMINI_API_KEY")[0]
        except OSError:
            key = ""
    key = key.strip()
    while key.startswith("AQ.AQ."):  # a pasted key sometimes carries the prefix twice
        key = key[3:]
    return key


def tts_gemini(text: str) -> bytes:
    """Gemini TTS -> WAV bytes, or b"" so the caller falls back to Edge.

    Gemini speaks Persian more naturally than Edge, but the free tier allows
    only a handful of requests per minute/day. A quota error switches Gemini
    off for 10 minutes instead of failing the answer.
    """
    global _gemini_off_until
    key = _gemini_key()
    if not key or time.time() < _gemini_off_until:
        return b""
    import base64
    import urllib.error
    import urllib.request
    body = json.dumps({
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": GEMINI_VOICE}}},
        },
    }).encode("utf-8")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": PROXY, "http": PROXY} if PROXY else {}))
    for model in GEMINI_TTS_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json", "x-goog-api-key": key})
        try:
            with opener.open(req, timeout=30) as r:
                data = json.loads(r.read().decode("utf-8"))
            part = data["candidates"][0]["content"]["parts"][0]["inlineData"]
            pcm = base64.b64decode(part["data"])
            rate = 24000
            mime = part.get("mimeType", "")
            if "rate=" in mime:
                rate = int(mime.split("rate=")[1].split(";")[0])
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(pcm)
            return buf.getvalue()
        except urllib.error.HTTPError as e:
            if e.code == 429:
                _gemini_off_until = time.time() + 600
                return b""
            continue  # model not available on this key: try the next one
        except Exception:
            continue
    return b""


def tts(req: dict) -> bytes:
    import edge_tts
    text = str(req.get("text") or "").strip()[:6000]
    voice = req.get("voice") if req.get("voice") in VOICES else "fa-IR-DilaraNeural"
    if not text:
        return b""
    if req.get("engine", "gemini") == "gemini":
        audio = tts_gemini(text)
        if audio:
            return audio

    async def run():
        chunks = []
        async for c in edge_tts.Communicate(text, voice, proxy=PROXY or None).stream():
            if c["type"] == "audio":
                chunks.append(c["data"])
        return b"".join(chunks)

    return asyncio.run(run())


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body: bytes, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(200, b"ok", "text/plain")

    def do_POST(self):
        global _last
        _last = time.time()
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            if self.path == "/stt":
                self._send(200, json.dumps(stt(body), ensure_ascii=False).encode("utf-8"), "application/json")
            elif self.path == "/tts":
                self._send(200, tts(json.loads(body.decode("utf-8"))), "audio/mpeg")
            else:
                self._send(404, b"", "text/plain")
        except Exception as e:
            self._send(500, json.dumps({"error": str(e)}).encode("utf-8"), "application/json")
        _last = time.time()


def _idle_watch(server):
    while True:
        time.sleep(60)
        if time.time() - _last > IDLE_EXIT:
            server.shutdown()
            return


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    threading.Thread(target=_idle_watch, args=(server,), daemon=True).start()
    threading.Thread(target=_get_model, daemon=True).start()  # warm the GPU model now
    server.serve_forever()


if __name__ == "__main__":
    main()
