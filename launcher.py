"""
KonstanceAI Launcher: starts OpenClaw (optional), verifies Ollama fallback, starts bot.py, monitors and auto-restarts.
Logs to console and logs/launcher.log. Run: python launcher.py
"""
import os
import sys
import time
import json
import subprocess
import logging
from pathlib import Path
from urllib import request as urllib_request

# Absolute root for Windows
ROOT = Path(r"C:\Users\Thinkpad\Desktop\KonstanceAI")
os.chdir(ROOT)
LOGS_DIR = ROOT / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
LAUNCHER_LOG = LOGS_DIR / "launcher.log"

# Load .env so OPENCLAW_* and TELEGRAM_* are available to child processes
try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Logging: console + file (verbose)
# ---------------------------------------------------------------------------
def _setup_logging():
    log = logging.getLogger("konstance.launcher")
    log.setLevel(logging.DEBUG)
    log.handlers.clear()
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    fh = logging.FileHandler(LAUNCHER_LOG, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(ch)
    return log

log = _setup_logging()

# ---------------------------------------------------------------------------
# Environment and token checks (warn if missing)
# ---------------------------------------------------------------------------
def _check_env_and_warn():
    """Warn in logs if .env or token files are missing."""
    if not (ROOT / ".env").exists():
        log.warning(".env not found; using environment variables or token files only.")
    else:
        log.debug(".env found and loaded.")
    telegram_ok = bool((os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()) or (ROOT / "telegram_token.txt").exists()
    if not telegram_ok:
        log.warning("TELEGRAM_BOT_TOKEN not set and telegram_token.txt not found; bot may fail to start.")
    openclaw_url = (os.getenv("OPENCLAW_RELAY_URL") or "").strip()
    if openclaw_url:
        log.info("OPENCLAW_RELAY_URL configured: %s", openclaw_url[:50] + "..." if len(openclaw_url) > 50 else openclaw_url)
    else:
        log.debug("OPENCLAW_RELAY_URL not set; bot will use Ollama fallback only.")

# ---------------------------------------------------------------------------
# OpenClaw relay (HTTP; ws:// -> http://)
# ---------------------------------------------------------------------------
def _relay_http_url():
    url = (os.getenv("OPENCLAW_RELAY_URL") or "").strip()
    if not url:
        return ""
    if url.startswith("ws://"):
        return "http://" + url[5:]
    if url.startswith("wss://"):
        return "https://" + url[6:]
    return url


def openclaw_relay_up(timeout_sec=5):
    """Return True if OpenClaw relay responds."""
    url = _relay_http_url()
    if not url:
        return False
    token = (os.getenv("OPENCLAW_RELAY_TOKEN") or "").strip()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = json.dumps({"message": "ping", "context": {"probe": True}}).encode("utf-8")
    try:
        req = urllib_request.Request(url, data=payload, headers=headers, method="POST")
        with urllib_request.urlopen(req, timeout=timeout_sec) as r:
            return 200 <= getattr(r, "status", 200) < 300
    except Exception:
        return False


def wait_for_openclaw(timeout_sec=90, poll_interval=3):
    """Wait until relay responds or timeout. Returns True if ready."""
    url = _relay_http_url()
    if not url:
        log.info("OPENCLAW_RELAY_URL not set; skipping OpenClaw wait.")
        return True
    log.info("Waiting up to %s s for OpenClaw relay at %s...", timeout_sec, url)
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if openclaw_relay_up(timeout_sec=5):
            log.info("OpenClaw relay is up: %s", url)
            return True
        log.debug("OpenClaw not ready yet; retrying in %s s.", poll_interval)
        time.sleep(poll_interval)
    log.warning("OpenClaw relay did not become ready within %s s (bot will use Ollama fallback).", timeout_sec)
    return False


def start_openclaw_process():
    """Start OpenClaw only if OPENCLAW_CMD is set and relay is not already up. Return subprocess.Popen or None."""
    if openclaw_relay_up(timeout_sec=3):
        log.info("OpenClaw relay already running; not starting OPENCLAW_CMD.")
        return None
    cmd = (os.getenv("OPENCLAW_CMD") or "").strip()
    if not cmd:
        log.debug("OPENCLAW_CMD not set; skipping OpenClaw start.")
        return None
    cwd = (os.getenv("OPENCLAW_CWD") or "").strip() or str(ROOT)
    cwd_path = Path(cwd)
    if not cwd_path.is_absolute():
        cwd_path = ROOT / cwd_path
    cwd = str(cwd_path.resolve()) if cwd_path.exists() else str(ROOT)
    log.info("Starting OpenClaw: %s (cwd=%s)", cmd, cwd)
    try:
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        p = subprocess.Popen(
            cmd,
            shell=True,
            cwd=cwd,
            env=os.environ.copy(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        log.info("OpenClaw started (pid=%s).", p.pid)
        return p
    except Exception as e:
        log.warning("Failed to start OpenClaw: %s", e)
        return None


def _ollama_fallback_model():
    """Read fallback model from data/llm.json."""
    llm_cfg = DATA_DIR / "llm.json"
    try:
        if llm_cfg.exists():
            cfg = json.loads(llm_cfg.read_text(encoding="utf-8"))
            model = (cfg.get("fallback") or cfg.get("primary") or "qwen2.5:3b").strip()
            if ":" in model and model.split(":")[-1].lower() == "cloud":
                model = "qwen2.5:3b"
            return model
    except Exception:
        pass
    return "qwen2.5:3b"


def verify_ollama_ready(timeout_sec=30, poll_interval=2):
    """Verify Ollama is running and fallback model responds. Returns True if ready."""
    model = _ollama_fallback_model()
    log.info("Verifying Ollama fallback (model=%s)...", model)
    payload = {"model": model, "prompt": "Reply with exactly: OK", "stream": False}
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            req = urllib_request.Request(
                "http://127.0.0.1:11434/api/generate",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib_request.urlopen(req, timeout=15) as r:
                obj = json.loads(r.read().decode("utf-8", errors="ignore"))
                if (obj.get("response") or "").strip():
                    log.info("Ollama fallback ready (model=%s).", model)
                    return True
        except Exception as e:
            log.debug("Ollama not ready yet: %s", e)
        time.sleep(poll_interval)
    log.warning("Ollama did not become ready within %s s; bot may echo only when relay is down.", timeout_sec)
    return False


def start_bot_process():
    """Start bot.py. Return subprocess.Popen."""
    bot_script = ROOT / "bot.py"
    if not bot_script.exists():
        raise FileNotFoundError(f"bot.py not found at {bot_script}")
    python = sys.executable
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    log.info("Starting bot.py (python=%s)...", python)
    p = subprocess.Popen(
        [python, str(bot_script)],
        cwd=str(ROOT),
        env=os.environ.copy(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=creationflags,
    )
    log.info("bot.py started (pid=%s).", p.pid)
    return p


def run_forever():
    openclaw_proc = None
    bot_proc = None
    bot_restarts = 0
    openclaw_restarts = 0
    last_bot_exit = None
    last_healthcheck = 0.0

    log.info("=== Launcher loop starting (ROOT=%s) ===", ROOT)
    _check_env_and_warn()

    while True:
        # If bot is running, we mostly just monitor and occasionally healthcheck.
        bot_running = bot_proc is not None and bot_proc.poll() is None

        # 1) Start OpenClaw only when needed (on startup or after it dies), and only if relay isn't already up
        need_openclaw = bool((os.getenv("OPENCLAW_CMD") or "").strip())
        relay_up = openclaw_relay_up(timeout_sec=3)
        openclaw_dead = openclaw_proc is not None and openclaw_proc.poll() is not None
        if need_openclaw and not relay_up and (openclaw_proc is None or openclaw_dead):
            if openclaw_dead:
                openclaw_restarts += 1
                log.warning("OpenClaw exited (code=%s); restart #%s.", openclaw_proc.returncode, openclaw_restarts)
            p = start_openclaw_process()
            if p is not None:
                openclaw_proc = p
                log.info("Waiting 5 s for OpenClaw to bind...")
                time.sleep(5)
                # After starting OpenClaw, wait once for relay
                wait_for_openclaw(timeout_sec=90, poll_interval=3)

        # 2) Start or restart bot (only do preflight checks when we're about to start it)
        if bot_proc is None or bot_proc.poll() is not None:
            if bot_proc is not None:
                bot_restarts += 1
                last_bot_exit = bot_proc.returncode
                log.warning("bot.py exited (code=%s); restart #%s.", last_bot_exit, bot_restarts)
                if last_bot_exit == 11:
                    log.error("bot.py reports another instance is already running (lock conflict). Backing off 30s to avoid restart loop.")
                    time.sleep(30)
            # Preflight checks before starting bot
            if (os.getenv("OPENCLAW_RELAY_URL") or "").strip():
                wait_for_openclaw(timeout_sec=25, poll_interval=3)
            if not verify_ollama_ready(timeout_sec=30, poll_interval=2):
                log.warning("Ollama fallback not ready; starting bot anyway (replies may echo if relay down).")
            try:
                bot_proc = start_bot_process()
            except Exception as e:
                log.exception("Failed to start bot: %s", e)
                time.sleep(10)
                continue

        # 3) Periodic healthcheck (keeps logs informative but not noisy)
        now = time.monotonic()
        if bot_running and (now - last_healthcheck) >= 60:
            last_healthcheck = now
            relay = openclaw_relay_up(timeout_sec=2)
            log.debug("Healthcheck: bot=running relay=%s", "up" if relay else "down")

        # 4) Brief sleep then re-check
        time.sleep(5)


if __name__ == "__main__":
    log.info("KonstanceAI launcher started (ROOT=%s).", ROOT)
    try:
        run_forever()
    except KeyboardInterrupt:
        log.info("Launcher stopped by user.")
        sys.exit(0)
    except Exception as e:
        log.exception("Launcher error: %s", e)
        sys.exit(1)
