"""Settings shared by bridge.py, speechd.py, visiond.py and tutor_mcp.py.

Every setting is a plain environment variable with a sane default. The bridge
runs as an SSH forced command, where setting environment variables is awkward,
so each script also reads KEY=VALUE lines from `tutor.env` next to the scripts
(or from the file named by TUTOR_ENV_FILE). Real environment variables always
win over the file. See tutor.env.example for the full list.
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))


def load_env():
    path = os.environ.get("TUTOR_ENV_FILE") or os.path.join(HERE, "tutor.env")
    try:
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key, value = key.strip(), value.strip().strip('"').strip("'")
                if key and value:
                    os.environ.setdefault(key, value)
    except OSError:
        pass


def proxy():
    """Outgoing proxy for Claude Code, Edge TTS and Gemini; empty = direct connection."""
    return (os.environ.get("TUTOR_PROXY") or os.environ.get("HTTPS_PROXY")
            or os.environ.get("https_proxy") or "").strip()


def path(name, default):
    """A path setting: environment value (with %VARS% / ~ expanded) or the default."""
    value = os.environ.get(name, "").strip()
    return os.path.expanduser(os.path.expandvars(value)) if value else default
