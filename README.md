# tahesab-ai-assistant

**An AI tutor / assistant backend for the Tahesab accounting app (and any other Windows desktop app), built on Claude Code, MCP, Whisper speech-to-text, Edge/Gemini text-to-speech and OmniParser-style screen understanding.**

A student sits at one Windows PC with the desktop app open. A second Windows PC (the "tutor PC") runs Claude Code. This repo is the tutor-PC side: an SSH forced-command bridge that streams chat to a persistent Claude Code session, local speech and vision daemons, and an MCP server that lets Claude see and operate the student's desktop and look things up in a knowledge folder you provide.

[Tahesab](https://tahesab.ir) is a commercial Iranian gold and jewellery accounting program. It is the integration target this was built for. This project is not affiliated with or endorsed by Tahesab, and it ships **no** Tahesab content, documentation, data or lessons.

> Desktop client: [Moonwalker](https://github.com/morpheusadam/Moonwalker) is the desktop assistant this backend was built alongside. The remote-tutor pieces the backend talks to (the SSH chat client and the localhost control server on the student PC) are **not** part of the public Moonwalker release at the time of writing, so the client side is documented here as a protocol you can implement or adapt.

## What it does

- **Chat with Claude Code over SSH.** The client opens `ssh tutor-pc chat`, sends one JSON settings line, then speaks Claude Code's `stream-json` protocol both ways. One persistent session per connection, with partial messages streamed live.
- **Locked-down Claude session.** All built-in Claude Code tools (Bash, Read, Write, Edit, web, etc.) are disabled, user settings are not loaded, and with MCP enabled only the `mcp__tutor` tools are allowed.
- **Watchdog.** If a question gets no output for 240 s, or the API keeps retrying (attempt 4+), the session is killed and the client gets a `bridge_error` line so it can start a fresh one.
- **Speech-to-text.** faster-whisper (`large-v3-turbo` by default, Persian by default) on the GPU with a CPU fallback, kept warm in a localhost daemon.
- **Text-to-speech.** Gemini TTS when `GEMINI_API_KEY` is set (switched off for 10 minutes after a quota error), otherwise Microsoft Edge neural voices (`fa-IR-FaridNeural`, `fa-IR-DilaraNeural`).
- **Screen parsing.** A localhost vision daemon finds clickable elements in a screenshot with the OmniParser v2 `icon_detect` YOLO model plus EasyOCR (Persian + English), for old Win32/Delphi forms that expose nothing to UI Automation.
- **MCP server for the tutor session** (`tutor_mcp.py`, plain JSON-RPC over stdio, no `mcp` package needed):
  - `desktop_screenshot`, `desktop_elements`, `desktop_click`, `desktop_type`, `desktop_key`, `desktop_scroll`, `desktop_move`, `desktop_drag`, `desktop_windows`, `desktop_focus`, `desktop_launch`, `desktop_status`: remote control of the student PC through an SSH tunnel to the client's token-protected control server. Actions marked `risky` (save, post, delete) wait up to 2 minutes for the person at the student PC to confirm.
  - `tahesab_menus`, `tahesab_rules`, `tahesab_ui`, `tahesab_search`, `tahesab_lesson`, `tahesab_exercise`: lookups in **your own** knowledge folder.
  - `tahesab_db` (read-only SELECT over an in-memory SQLite copy of pushed app data, Access-style `SELECT TOP n` accepted) and `tahesab_journal` (change journal).
- **Live app data.** A watcher on the student PC (not included) can push a digest of the app's database to the bridge. The bridge appends it to every student message, in full once and then only what changed, to save tokens.

## Architecture

```mermaid
flowchart LR
  subgraph Student PC
    C[Desktop client<br/>chat panel, mic, screenshots]
    CS[Control server<br/>127.0.0.1:8790, X-Token]
    W[App data watcher<br/>optional, not included]
  end
  subgraph Tutor PC
    SSHD[OpenSSH server<br/>forced command]
    B[bridge.py]
    CC[Claude Code CLI<br/>stream-json session]
    M[tutor_mcp.py<br/>MCP over stdio]
    SD[speechd.py<br/>127.0.0.1:8771]
    VD[visiond.py<br/>127.0.0.1:8772]
    KB[(knowledge folder<br/>yours)]
    LIVE[(tahesab-live/<br/>live.txt, journal, dump)]
  end
  C -- "ssh: chat / stt / tts / parse" --> SSHD --> B
  W -- "ssh: put-tahesab" --> SSHD
  B -- stdin/stdout --> CC
  CC -- MCP --> M
  B -- HTTP localhost --> SD
  B -- HTTP localhost --> VD
  B --> LIVE
  M --> KB
  M --> LIVE
  M -- "ssh -L 18790:127.0.0.1:8790" --> CS
```

## Files

| File | Runs on | Purpose |
|---|---|---|
| `bridge.py` | tutor PC | SSH forced command. Modes: `ping`, `chat`, `stt`, `tts`, `parse`, `put-tahesab`, `live`, `speechd-restart` |
| `speechd.py` | tutor PC | Whisper STT + Gemini/Edge TTS daemon, `127.0.0.1:8771`, exits after 3 h idle |
| `visiond.py` | tutor PC (own venv) | YOLO icon_detect + EasyOCR element detector, `127.0.0.1:8772`, exits after 3 h idle |
| `tutor_mcp.py` | tutor PC | MCP server started by the chat session (`mcp: true`) |
| `tutor_config.py` | tutor PC | Reads settings from environment variables or `tutor.env` |
| `install-sshd.ps1` | tutor PC | Installs OpenSSH Server and locks one client key to `bridge.py` |
| `tutor.env.example` | | All settings with defaults |
| `tutor-mcp.example.json` | | Use `tutor_mcp.py` from any other Claude Code session |

## Bridge protocol (for client authors)

The mode is the SSH command string (`SSH_ORIGINAL_COMMAND`). Windows OpenSSH does not always deliver EOF on small piped inputs, so the binary modes use a JSON header line with a length or `b64` flag.

| Mode | Client sends (stdin) | Bridge returns (stdout) |
|---|---|---|
| `ping` | nothing | `{"type":"pong","host":...,"claude":true}` |
| `chat` | line 1: `{"model":"haiku\|sonnet\|opus","system_prompt":"...","effort":"low\|medium\|high\|xhigh","mcp":true}`, then Claude Code stream-json user messages, one per line | Claude Code stream-json events; `{"type":"bridge_error","message":...}` on failure |
| `stt` | a 16-bit PCM WAV, or `{"b64":true}` + one base64 line | `{"text":...,"language":...}` or `{"error":...}` |
| `tts` | one line `{"text":...,"voice":"fa-IR-FaridNeural","engine":"gemini\|edge"}` | audio bytes (WAV from Gemini, MP3 from Edge) |
| `parse` | `{"len":N}` + N image bytes, or `{"len":N,"b64":true}` + one base64 line | `{"elements":[{"id","label","type","bbox","interactive"}],"ms":..,"size":[w,h]}`, bboxes normalised 0..1 |
| `put-tahesab` | `{"b64":true}` + one base64 line of gzip'd JSON `{"live","journal","dump","at"}` | `{"type":"put-tahesab","ok":true}` |
| `live` | nothing | whether a live digest is available |
| `speechd-restart` | nothing | `{"restarted":true}` |

**Control server expected on the student PC** (used by `tutor_mcp.py`): HTTP on `127.0.0.1:8790`, header `X-Token` must match the token file (default `%USERPROFILE%\.moonwalker\control.token`, at least 32 characters, may change on every app start; a `401` makes the MCP server re-read it). `POST` JSON to `/screenshot` (returns `png_b64`), `/elements`, `/click`, `/type`, `/key`, `/scroll`, `/move`, `/drag`, `/windows`, `/focus`, `/launch`, `/status`. A risky action may answer `{"needs_confirm":true,"confirm_id":...}`; the MCP server then polls `/confirm_status` until `done`, `rejected` or `failed`.

## Setup

Requirements: Windows 10/11 on both PCs, Python 3.10+ on the tutor PC, [Claude Code](https://docs.anthropic.com/en/docs/claude-code) installed and logged in on the tutor PC (`npm i -g @anthropic-ai/claude-code`), Node.js, and an NVIDIA GPU if you want fast Whisper and vision (both fall back to CPU).

1. **Get the code** on the tutor PC and install the speech dependencies:
   ```powershell
   git clone https://github.com/morpheusadam/tahesab-ai-assistant
   cd tahesab-ai-assistant
   pip install -r requirements.txt
   ```
2. **Optional: vision daemon** in its own venv:
   ```powershell
   python -m venv vision-venv
   .\vision-venv\Scripts\pip install -r requirements-vision.txt
   ```
   Then download the OmniParser weights yourself (see below) to `weights\icon_detect\model.pt`.
3. **Settings:** copy `tutor.env.example` to `tutor.env` and uncomment what you need (proxy, SSH host of the student PC, knowledge folder, Gemini key).
4. **SSH into the tutor PC:** create a key pair on the student PC and run, elevated, on the tutor PC:
   ```powershell
   .\install-sshd.ps1 -PublicKeyFile .\client_ed25519.pub -MsiPath .\OpenSSH-Win64-vX.Y.msi
   ```
   The key can now run `bridge.py` and nothing else. Windows OpenSSH reads `administrators_authorized_keys` for members of the Administrators group, so log in as an administrator account of the tutor PC. Test from the student PC: `ssh -i client_ed25519 user@tutor-pc ping`.
5. **SSH from the tutor PC to the student PC** (only for the `desktop_*` tools): the student PC needs an OpenSSH server too, and the tutor PC needs key-based login to it under the name in `TUTOR_SSH_HOST` (an alias in `~/.ssh/config` works).
6. **Knowledge folder** (only for the `tahesab_*` lookup tools): build your own, see the format below, and point `TUTOR_KB_DIR` at it.

## Configuration

All settings are environment variables; `tutor.env` next to the scripts (or the file in `TUTOR_ENV_FILE`) is read as a fallback, which is handy because forced SSH commands do not pick up a shell profile.

| Variable | Default | Used by |
|---|---|---|
| `TUTOR_PROXY` / `HTTPS_PROXY` | none (direct) | Claude Code, Edge TTS, Gemini |
| `TUTOR_CLAUDE_CLI` | `%APPDATA%\npm\claude.cmd` | bridge |
| `TUTOR_NODE_DIR` | `C:\Program Files\nodejs` | bridge |
| `TUTOR_WORKDIR` | `~/tutor-bridge` | bridge (Claude session folder) |
| `TUTOR_LOG_DIR` | `logs` next to the scripts | bridge, MCP |
| `TUTOR_LIVE_DIR` | `tahesab-live` next to the scripts | bridge, MCP |
| `TUTOR_VISION_PYTHON` | `vision-venv\Scripts\pythonw.exe` | bridge |
| `TUTOR_WHISPER_MODEL` | `large-v3-turbo` | bridge, speechd |
| `TUTOR_STT_LANGUAGE` | `fa` | bridge, speechd |
| `GEMINI_API_KEY` | none (Edge TTS only) | speechd (also read from the user registry environment) |
| `TUTOR_ICON_DETECT_WEIGHTS` | `weights\icon_detect\model.pt` | visiond |
| `TUTOR_SSH_HOST` | `student-pc` | MCP |
| `TUTOR_CONTROL_ADDR` | `127.0.0.1:8790` | MCP |
| `TUTOR_LOCAL_PORT` | `18790` | MCP |
| `TUTOR_TOKEN_PATHS` | `%USERPROFILE%\.moonwalker\control.token` | MCP (`;`-separated, read on the student PC) |
| `TUTOR_KB_DIR` | `knowledge\tahesab` next to the scripts | MCP |
| `TUTOR_DEFAULT_EXERCISE` | `exercise` | MCP |

The daemon ports (8771, 8772) are fixed in the code.

## Knowledge folder format

The `tahesab_*` lookup tools read plain files from `TUTOR_KB_DIR`. Nothing is shipped: build it from material you own or are licensed to use (your own notes, your own screenshots of the app, your own lessons). Every file is optional; a missing file gives a short "missing" answer.

| Path | Format | Tool |
|---|---|---|
| `menus.txt` | the app's menu tree as text | `tahesab_menus` |
| `rules.md` | conventions, split by `#`/`##`/`###` headings | `tahesab_rules` (by heading word) |
| `curriculum.md` | lessons as `## L00 Title`, `## L01 ...` | `tahesab_lesson` |
| `current-exercise.txt` | stem of the current exercise file | `tahesab_exercise` |
| `<stem>.md` | exercise brief, then a line `=== KEY ===`, then the answer key | `tahesab_exercise` |
| `docs.json` | `[{"title":..., "url":..., "text":...}]` passages | `tahesab_search` |
| `ui/<WINDOWID>.md` | one card per window; first line `# title`, header lines start with `#` or `>`; big cards may be split into `WINDOWID__part.md` | `tahesab_ui form=` |
| `ui-index.md`, `howto.md`, `settings.md`, `reports.md`, `messages.md`, `db-dictionary.md`, `how-it-works.md` | markdown, split at `##`/`###` | `tahesab_ui topic=` / `query=` |
| `fields/*.md` | database column to on-screen field maps | `tahesab_ui topic=fields` |

Search is simple keyword scoring with Persian letter normalisation (Arabic ي/ك to Persian ی/ک, diacritics and ZWNJ removed), no embeddings.

**Using it with another app:** the `desktop_*` tools are app-agnostic. Point `TUTOR_KB_DIR` at a folder about your app in the same format and describe the app in the client's system prompt; the tool names keep the `tahesab_` prefix.

## Live app data

`put-tahesab` stores three files in `TUTOR_LIVE_DIR`. They only exist if you run a watcher on the student PC that reads the app's database and pushes them; that watcher is not part of this repo.

- `live.txt`: a digest. First line is a header, then section title lines, each followed by its body lines indented with two spaces. Sections whose title starts with `Change journal` only report added lines in deltas.
- `journal.jsonl`: one JSON object per change, returned as-is by `tahesab_journal`.
- `dump.json`: `{"table": [{"column": value, ...}, ...]}`, loaded into in-memory SQLite for `tahesab_db`.

## Security model

- **Forced command.** The client's key in `administrators_authorized_keys` is bound to `command="python bridge.py"` with `no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty`. The firewall rule limits port 22 to the local subnet.
- **No tools on the tutor PC.** Claude Code runs with all built-in tools disabled, `--setting-sources ""`, `--strict-mcp-config`, and only `mcp__tutor` allowed. The remote user cannot make Claude read files or run commands on the tutor PC.
- **Localhost-only daemons.** speechd and visiond bind `127.0.0.1`. They are started through WMI, so they outlive the SSH session, and exit after 3 hours idle.
- **Token-protected control server.** The student PC's control server listens on `127.0.0.1` only and needs the `X-Token` header; the MCP server reaches it only through an SSH tunnel and reads the token over SSH.
- **Read-only data.** `tahesab_db` accepts only `SELECT` and runs on an in-memory copy, never on the app's real database.
- **Human confirmation** for clicks, keys and typing marked `risky`.

Things to know: the client chooses the model and system prompt, so whoever holds the client key spends your Claude Code usage; logs record request metadata (mode, sizes, errors), not message text, except short `tahesab_db`/`tahesab_journal` results. Keep `tutor.env`, keys and token files out of git (see `.gitignore`).

## OmniParser weights and AGPL-3.0

`visiond.py` needs the `icon_detect` model from Microsoft OmniParser v2 (`icon_detect/model.pt` in the [microsoft/OmniParser-v2.0](https://huggingface.co/microsoft/OmniParser-v2.0) Hugging Face repo). It is **not** included here. Download it yourself, for example:

```powershell
pip install huggingface_hub
huggingface-cli download microsoft/OmniParser-v2.0 icon_detect/model.pt --local-dir weights
```

The `icon_detect` weights are licensed **AGPL-3.0** (inherited from YOLO). This repo's code is MIT and does not contain them, but if you distribute the weights, or run a modified version as a network service for others, check your AGPL obligations. Without the weights the `parse` mode reports `vision service unavailable` and everything else still works.

## Limitations

- Windows only (WMI process start, `taskkill`, `claude.cmd`, Windows OpenSSH).
- Not included: the desktop client's SSH chat mode and control server, the app data watcher, any knowledge or lesson content, model weights.
- Persian is the default language for STT and the TTS voices; change `TUTOR_STT_LANGUAGE` and the `VOICES` set in the code for other languages.
- The Gemini TTS model names in `speechd.py` may need updating as Google renames models.

## License

MIT, see [LICENSE](LICENSE). Third-party models and packages keep their own licences.
