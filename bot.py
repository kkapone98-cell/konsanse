import os, json, time, pathlib, shutil, subprocess, logging, sys
import msvcrt
from urllib import request
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters
from scripts.modules.chat_improve_bridge import enqueue_improve_request

load_dotenv()

ROOT = pathlib.Path(r"C:\Users\Thinkpad\Desktop\KonstanceAI")
LOGS_DIR = ROOT / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOGS_DIR / "bot.log"

DATA = ROOT / "data"
BACKUPS = ROOT / "backups"
DATA.mkdir(parents=True, exist_ok=True)
BACKUPS.mkdir(parents=True, exist_ok=True)

_LOCK_FH = None


def _acquire_single_instance_lock():
    """
    Prevent multiple bot instances on Windows (Telegram getUpdates conflict).
    Uses a non-blocking file lock held for the process lifetime.
    """
    global _LOCK_FH
    lock_path = DATA / "bot.lock"
    _LOCK_FH = open(lock_path, "a+", encoding="utf-8")
    try:
        msvcrt.locking(_LOCK_FH.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        raise RuntimeError(f"Another bot instance is already running (lock file: {lock_path}).")
    _LOCK_FH.seek(0)
    _LOCK_FH.truncate(0)
    _LOCK_FH.write(f"pid={os.getpid()} started_ts={int(time.time())}\n")
    _LOCK_FH.flush()

def _setup_logging():
    log = logging.getLogger("konstance.bot")
    log.setLevel(logging.DEBUG)
    if log.handlers:
        return log
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(ch)
    return log

log = _setup_logging()

def _load_token_from_file(name: str, default: str = "") -> str:
    p = ROOT / name
    if p.exists():
        try:
            return p.read_text(encoding="utf-8").strip()
        except Exception as e:
            log.warning("Could not read %s: %s", name, e)
    return default

TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
_token_source = "env"
if not TOKEN or ":" not in TOKEN:
    TOKEN = _load_token_from_file("telegram_token.txt")
    _token_source = "file:telegram_token.txt"
if not TOKEN or ":" not in TOKEN:
    log.error("Missing or invalid TELEGRAM_BOT_TOKEN. Set in .env as TELEGRAM_BOT_TOKEN or put token in telegram_token.txt (format: 123456:ABC-DEF...).")
    raise RuntimeError("Missing or invalid TELEGRAM_BOT_TOKEN in .env or telegram_token.txt")
log.info("Telegram token loaded from %s.", _token_source)
log.debug("TELEGRAM_BOT_TOKEN present and valid (format check).")

_hf = (os.getenv("HUGGINGFACE_TOKEN") or os.getenv("HF_TOKEN") or "").strip()
_hf_source = "env"
if not _hf:
    _hf = _load_token_from_file("huggingface_token.txt")
    _hf_source = "file:huggingface_token.txt"
if _hf:
    os.environ["HUGGINGFACE_HUB_TOKEN"] = _hf
    os.environ["HF_TOKEN"] = _hf
    log.info("HuggingFace token loaded from %s.", _hf_source)
else:
    log.debug("No HuggingFace token (optional); loaded from neither env nor file.")

from scripts.agent_bridge import create_agent, list_agents, run_agent
from scripts.script_bridge import create_script, list_scripts, run_script
from scripts.action_bridge import do_action, list_jobs, approve_job
from scripts.self_audit_bridge import run_self_audit
from scripts.money_memory_bridge import money_menu, best_next_play, add_play, log_outcome
from scripts.modules.workflow_critic_bridge import run_workflow_critic
from scripts.modules.improve_proposer_bridge import run_improve_proposer
from scripts.modules.improve_apply_bridge import run_improve_apply
from scripts.modules.autoplan_bridge import run_autoplan_goal

PENDING = DATA / "pending_edits.json"
PREFS = DATA / "prefs.json"
PROFILE = DATA / "profile.json"
TASKS = DATA / "tasks.json"
LLMCFG = DATA / "llm.json"
ROUTER = DATA / "router.json"
MISSION = DATA / "mission.json"
AUTOPLAN = DATA / "autoplan.json"
AUDIT = DATA / "audit.jsonl"
HEALTH = DATA / "health.json"
OWNER_ID = "8158300788"


def now_ts(): return int(time.time())
def normalize(s: str) -> str: return (s or "").strip().lower()

def loadj(path, default):
    try:
        raw = path.read_text(encoding="utf-8-sig") if path.exists() else ""
        return json.loads(raw) if raw.strip() else default
    except Exception:
        return default

def savej(path, obj): path.write_text(json.dumps(obj, indent=2), encoding="utf-8")

def append_audit(event, user_id="", detail=""):
    row = {"ts": now_ts(), "event": event, "user_id": str(user_id), "detail": detail}
    try:
        with open(AUDIT, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass

def health_touch(**kwargs):
    h = loadj(HEALTH, {"last_start":0,"last_message":0,"llm_ok":False,"cloud_ok":False,"errors":0})
    for k,v in kwargs.items(): h[k]=v
    savej(HEALTH,h)

def is_owner(update: Update):
    return str(update.effective_user.id) == OWNER_ID

def owner_required(update: Update, action: str):
    if not is_owner(update):
        append_audit("deny:"+action, update.effective_user.id)
        return False
    return True


def latest_pending():
    items = loadj(PENDING, [])
    if not items:
        return None
    pending_items = [x for x in items if x.get("status") == "pending"]
    return pending_items[-1] if pending_items else None


def rollback_latest_internal(user_id=None):
    backups = sorted(BACKUPS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True) if BACKUPS.exists() else []
    if not backups:
        return []
    restored = []
    latest = backups[0]
    try:
        data = json.loads(latest.read_text(encoding="utf-8"))
        target = DATA / latest.name
        savej(target, data)
        restored.append(latest.name)
        append_audit("rollback", user_id, latest.name)
    except Exception as e:
        append_audit("rollback_error", user_id, str(e))
    return restored


def approve_latest_internal(user_id=None):
    items = loadj(PENDING, [])
    pending_items = [x for x in items if x.get("status") == "pending"]
    if not pending_items:
        return None, []
    item = pending_items[-1]
    applied = []
    try:
        changes = item.get("changes", {})
        for key, val in changes.items():
            target = DATA / f"{key}.json"
            if BACKUPS.exists() or not BACKUPS.exists():
                BACKUPS.mkdir(parents=True, exist_ok=True)
            if target.exists():
                shutil.copy(target, BACKUPS / f"{key}.json")
            savej(target, val)
            applied.append(key)
        item["status"] = "applied"
        savej(PENDING, items)
        append_audit("approve_latest", user_id, str(applied))
    except Exception as e:
        append_audit("approve_error", user_id, str(e))
    return item, applied


def add_task(text: str):
    data = loadj(TASKS, {"tasks": []})
    task = {"id": now_ts(), "text": text, "done": False, "created": now_ts()}
    data["tasks"].append(task)
    savej(TASKS, data)
    return task


def list_open_tasks(limit: int = 10):
    data = loadj(TASKS, {"tasks": []})
    open_tasks = [t for t in data.get("tasks", []) if not t.get("done")]
    return open_tasks[:limit]


def mark_task_done(partial: str):
    data = loadj(TASKS, {"tasks": []})
    for task in data["tasks"]:
        if not task.get("done") and partial.lower() in task["text"].lower():
            task["done"] = True
            task["done_ts"] = now_ts()
            savej(TASKS, data)
            return task
    return None



def mission_text():
    m = loadj(MISSION, {})
    if not m:
        return "Mission file not found."
    lines = []
    lines.append(f"Identity: {m.get('identity','Konstance')}")
    lines.append(f"Role: {m.get('role','assistant')}")
    lines.append(f"Owner: {m.get('owner','')}")
    lines.append(f"Primary Goal: {m.get('primary_goal','')}")
    if m.get('pillars'):
        lines.append("Pillars:")
        lines.extend([f"- {x}" for x in m.get('pillars', [])])
    return "\n".join(lines)



async def purpose(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(mission_text())


async def northstar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = loadj(MISSION, {})
    goal = m.get("primary_goal", "No goal set.")
    await update.message.reply_text(f"Northstar: {goal}")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    append_audit("start_cmd", update.effective_user.id); await update.message.reply_text("Konstance Phase Gv2 online ✅")

async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    prefs=loadj(PREFS,{"verbosity":"medium","tone":"friendly","memory":[]}); llm=loadj(LLMCFG,{"primary":"qwen2.5:3b","fallback":"phi3:mini","timeout_sec":60}); router=loadj(ROUTER,{"mode":"local_first"})
    cloud_ok=bool((os.getenv("OPENCLAW_RELAY_URL") or "").strip())
    await update.message.reply_text(f"Status: running\nTone: {prefs.get('tone')}\nVerbosity: {prefs.get('verbosity')}\nOpen tasks: {len(loadj(TASKS, {"tasks": []}).get("tasks", []))}\nLLM: {llm.get('primary')} -> {llm.get('fallback')}\nRouter: {router.get('mode')} | Cloud configured: {cloud_ok}")

async def health(update: Update, context: ContextTypes.DEFAULT_TYPE):
    h=loadj(HEALTH,{"last_start":0,"last_message":0,"llm_ok":False,"cloud_ok":False,"errors":0})
    await update.message.reply_text(f"Health:\nlast_start={h.get('last_start')}\nlast_message={h.get('last_message')}\nllm_ok={h.get('llm_ok')}\ncloud_ok={h.get('cloud_ok')}\nerrors={h.get('errors')}")

async def router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(json.dumps(loadj(ROUTER,{}),indent=2))

async def cloudtest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    prefs=loadj(PREFS,{"verbosity":"medium","tone":"friendly","memory":[]}); profile=loadj(PROFILE,{"name":"","timezone":"America/Chicago","goals":[]})
    # Local import to avoid runtime NameError if globals are stale.
    from scripts.modules.smart_reply_engine import openclaw_generate as _openclaw_generate
    out=_openclaw_generate("Reply with exactly: CLOUD_OK",prefs,profile,timeout_sec=20)
    await update.message.reply_text("Cloud test: OK" if out else "Cloud test: FAILED (check OPENCLAW_RELAY_URL/TOKEN)")

async def askcloud(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update,"askcloud"): await update.message.reply_text("Not authorized for this action."); return
    text=" ".join(context.args).strip() if context.args else ""
    if not text: await update.message.reply_text("Usage: /askcloud <message>"); return
    prefs=loadj(PREFS,{"verbosity":"medium","tone":"friendly","memory":[]}); profile=loadj(PROFILE,{"name":"","timezone":"America/Chicago","goals":[]})
    await update.message.reply_text(llm_reply(text,prefs,profile,force_cloud=True))

async def improve(update: Update, context: ContextTypes.DEFAULT_TYPE):
    req=" ".join(context.args).strip() if context.args else ""
    if not req: await update.message.reply_text("Usage: /improve <change request>"); return
    x=enqueue_improve_request(req, requested_by=str(update.effective_user.id)); await update.message.reply_text(f"Draft saved ✅\nID: {x['id']}\nUse /approve_latest")

async def pending(update: Update, context: ContextTypes.DEFAULT_TYPE):
    x=latest_pending(); await update.message.reply_text("No pending drafts." if not x else f"Latest pending:\nID: {x['id']}\nRequest: {x['request']}")

async def approve_latest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update,"approve_latest"): await update.message.reply_text("Not authorized for this action."); return
    x,applied=approve_latest_internal(update.effective_user.id); await update.message.reply_text("No pending drafts." if not x else "Applied ✅ " + (", ".join(applied) if applied else "no direct mapping"))

async def rollback_latest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update,"rollback_latest"): await update.message.reply_text("Not authorized for this action."); return
    r=rollback_latest_internal(update.effective_user.id); await update.message.reply_text("No backups found." if not r else "Rollback ✅ " + ", ".join(r))









async def autoplan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cfg = loadj(AUTOPLAN, {"enabled": True, "cloud_escalation": True, "max_tasks_per_goal": 5})
    await update.message.reply_text(json.dumps(cfg, indent=2))




async def critic_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    code, msg = run_workflow_critic()
    await update.message.reply_text(msg)


async def propose_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    goal = " ".join(context.args).strip() if context.args else "improve workflows"
    code, msg = run_improve_proposer(goal)
    await update.message.reply_text(msg)


async def apply_improve_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    code, msg = run_improve_apply()
    await update.message.reply_text(msg)

async def goal_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    goal = " ".join(context.args).strip() if context.args else ""
    if not goal:
        await update.message.reply_text("Usage: /goal <objective>")
        return
    code, msg = run_autoplan_goal(goal)
    await update.message.reply_text(msg)

async def do_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # /do <action> <payload>
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text("Usage: /do <action> <payload>")
        return

    action = args[0]
    payload = " ".join(args[1:]).strip()

    # convenience parsing for create_script/run_script when user omits '|'
    if action in ["create_script", "run_script", "create_agent", "run_agent"] and "|" not in payload:
        parts = payload.split()
        if len(parts) >= 2:
            first = parts[0]
            rest = " ".join(parts[1:]).strip()
            payload = f"{first}|{rest}"

    code, msg = do_action(action, payload)
    await update.message.reply_text(msg)






async def money_menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    code, msg = money_menu()
    await update.message.reply_text(msg)


async def best_play_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    code, msg = best_next_play()
    await update.message.reply_text(msg)


async def add_play_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    args = context.args or []
    if len(args) < 3:
        await update.message.reply_text("Usage: /add_play <name> <lane> <roi> [effort] [notes]")
        return
    name = args[0]
    lane = args[1]
    roi = args[2]
    effort = args[3] if len(args) > 3 else "medium"
    notes = " ".join(args[4:]).strip() if len(args) > 4 else ""
    code, msg = add_play(name, lane, roi, effort, notes)
    await update.message.reply_text(msg)

async def self_audit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    code, msg = run_self_audit()
    await update.message.reply_text(msg[:3800])

async def jobs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    code, msg = list_jobs()
    await update.message.reply_text(msg)


async def approve_job_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    args = context.args or []
    if len(args) < 1:
        await update.message.reply_text("Usage: /approve_job <job_id>")
        return
    code, msg = approve_job(args[0])
    await update.message.reply_text(msg)

async def scripts_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    code, msg = list_scripts()
    await update.message.reply_text(msg if msg else "No scripts yet.")


async def create_script_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text("Usage: /create_script <name> <purpose>")
        return
    name = args[0]
    purpose = " ".join(args[1:]).strip()
    code, msg = create_script(name, purpose)
    await update.message.reply_text(msg)


async def run_script_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    args = context.args or []
    if len(args) < 1:
        await update.message.reply_text("Usage: /run_script <name> [input]")
        return
    name = args[0]
    input_text = " ".join(args[1:]).strip() if len(args) > 1 else ""
    code, msg = run_script(name, input_text)
    await update.message.reply_text(msg)

async def agents(update: Update, context: ContextTypes.DEFAULT_TYPE):
    code, msg = list_agents()
    await update.message.reply_text(msg if msg else "No agents yet.")


async def create_agent_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text("Usage: /create_agent <name> <purpose>")
        return
    name = args[0]
    purpose = " ".join(args[1:]).strip()
    code, msg = create_agent(name, purpose)
    await update.message.reply_text(msg)


async def run_agent_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_required(update, "approve_latest"):
        await update.message.reply_text("Not authorized for this action.")
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text("Usage: /run_agent <name> <task>")
        return
    name = args[0]
    task = " ".join(args[1:]).strip()
    code, msg = run_agent(name, task)
    await update.message.reply_text(msg)

async def addtask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text=" ".join(context.args).strip() if context.args else ""
    if not text: await update.message.reply_text("Usage: /addtask <task text>"); return
    t=add_task(text); append_audit("task_add",update.effective_user.id,text); await update.message.reply_text(f"Task added ✅ {t['text']}")

async def today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    items=list_open_tasks(10); await update.message.reply_text("No open tasks." if not items else "\n".join(["Today:"]+[f"- {x['text']}" for x in items]))

async def done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text=" ".join(context.args).strip() if context.args else ""
    if not text: await update.message.reply_text("Usage: /done <part of task>"); return
    x=mark_task_done(text); append_audit("task_done",update.effective_user.id,text); await update.message.reply_text(f"Done ✅ {x['text']}" if x else "No matching open task found.")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    health_touch(last_message=now_ts())
    text=(update.message.text or "").strip(); n=normalize(text)

    if n.startswith("remember this") or n.startswith("improve ") or "change your" in n or "be more" in n:
        x=enqueue_improve_request(text, requested_by=str(update.effective_user.id)); await update.message.reply_text(f"Draft created ✅\nID: {x['id']}\nSay: approve latest"); return
    if n in ["show pending","pending","what is pending"]:
        x=latest_pending(); await update.message.reply_text("No pending drafts." if not x else f"Latest pending:\nID: {x['id']}\nRequest: {x['request']}"); return
    if n in ["approve latest","apply latest","approve it"]:
        if not owner_required(update,"approve_latest"): await update.message.reply_text("Not authorized for this action."); return
        await update.message.reply_text("Approval path is queued. Use /approve_latest command."); return
    if n in ["rollback latest","undo last change","rollback"]:
        if not owner_required(update,"rollback_latest"): await update.message.reply_text("Not authorized for this action."); return
        r=rollback_latest_internal(update.effective_user.id); await update.message.reply_text("No backups found." if not r else "Rollback ✅ " + ", ".join(r)); return

    if n.startswith("add task "):
        t=add_task(text[9:].strip()); append_audit("task_add",update.effective_user.id,t["text"]); await update.message.reply_text(f"Task added ✅ {t['text']}"); return
    if n in ["today","show tasks","what are my tasks"]:
        items=list_open_tasks(10); await update.message.reply_text("No open tasks." if not items else "\n".join(["Today:"]+[f"- {x['text']}" for x in items])); return
    if n.startswith("done "):
        x=mark_task_done(text[5:].strip()); append_audit("task_done",update.effective_user.id,text[5:].strip()); await update.message.reply_text(f"Done ✅ {x['text']}" if x else "No matching open task found."); return

    prefs=loadj(PREFS,{"verbosity":"medium","tone":"friendly","memory":[]}); profile=loadj(PROFILE,{"name":"","timezone":"America/Chicago","goals":[]})
    try:
        reply=llm_reply(text,prefs,profile,force_cloud=False)
        await update.message.reply_text(reply)
    except Exception as e:
        log.exception("handle_message error: %s", e)
        h=loadj(HEALTH,{"last_start":0,"last_message":0,"llm_ok":False,"cloud_ok":False,"errors":0}); h["errors"]=int(h.get("errors",0))+1; savej(HEALTH,h)
        append_audit("error",update.effective_user.id,str(e))
        await update.message.reply_text(style(f"Got it. You said: {text}",prefs))


from scripts.modules.smart_reply_engine import smart_reply, style_text, openclaw_generate, relay_available, ollama_fallback_available


def _chunk_text(text: str, limit: int = 3000):
    t = text or ""
    if len(t) <= limit:
        return [t]
    out = []
    while t:
        if len(t) <= limit:
            out.append(t)
            break
        cut = t.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        out.append(t[:cut])
        t = t[cut:].lstrip("\n")
    return out


async def safe_reply(update: Update, text: str):
    MAX_TOTAL = 12000
    t = (text or "")[:MAX_TOTAL]
    parts = _chunk_text(t, 3000)
    if len(parts) == 1:
        await update.message.reply_text(parts[0])
        return
    for i, part in enumerate(parts, 1):
        await update.message.reply_text(f"[{i}/{len(parts)}]\n{part}")


def style(text, prefs):
    return style_text(text, prefs)


def llm_reply(user_text, prefs, profile, force_cloud=False):
    if force_cloud:
        out = openclaw_generate(user_text, prefs, profile, timeout_sec=45)
        if out:
            return style_text(out, prefs)
        return style_text("Cloud unavailable (check OPENCLAW_RELAY_URL/TOKEN).", prefs)
    return smart_reply(user_text, prefs, profile)


def _log_startup_status():
    """Verbose startup: OpenClaw relay and Ollama fallback status."""
    relay_ok = relay_available()
    ollama_ok = ollama_fallback_available()
    log.info("OpenClaw relay: %s.", "available" if relay_ok else "unavailable (will use Ollama fallback)")
    log.info("Ollama fallback: %s.", "available" if ollama_ok else "unavailable (replies may echo only)")
    llm_cfg = loadj(LLMCFG, {"primary": "", "fallback": "qwen2.5:3b"})
    log.debug("LLM config: primary=%s fallback=%s", llm_cfg.get("primary"), llm_cfg.get("fallback"))


def main():
    log.info("Starting Konstance bot (Phase Gv2)...")
    _acquire_single_instance_lock()
    try:
        _log_startup_status()
    except Exception as e:
        log.warning("Startup status check failed (non-fatal): %s", e)
    health_touch(last_start=now_ts()); append_audit("bot_start")
    app=Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start",start))
    app.add_handler(CommandHandler("status",status))
    app.add_handler(CommandHandler("purpose",purpose))
    app.add_handler(CommandHandler("northstar",northstar))
    app.add_handler(CommandHandler("health",health))
    app.add_handler(CommandHandler("router",router))
    app.add_handler(CommandHandler("cloudtest",cloudtest))
    app.add_handler(CommandHandler("askcloud",askcloud))
    app.add_handler(CommandHandler("improve",improve))
    app.add_handler(CommandHandler("pending",pending))
    app.add_handler(CommandHandler("approve_latest",approve_latest))
    app.add_handler(CommandHandler("rollback_latest",rollback_latest))
    app.add_handler(CommandHandler("addtask",addtask))
    app.add_handler(CommandHandler("agents",agents))
    app.add_handler(CommandHandler("create_agent",create_agent_cmd))
    app.add_handler(CommandHandler("run_agent",run_agent_cmd))
    app.add_handler(CommandHandler("scripts",scripts_cmd))
    app.add_handler(CommandHandler("create_script",create_script_cmd))
    app.add_handler(CommandHandler("run_script",run_script_cmd))
    app.add_handler(CommandHandler("do",do_cmd))
    app.add_handler(CommandHandler("goal",goal_cmd))
    app.add_handler(CommandHandler("critic",critic_cmd))
    app.add_handler(CommandHandler("propose",propose_cmd))
    app.add_handler(CommandHandler("apply_improve",apply_improve_cmd))
    app.add_handler(CommandHandler("autoplan",autoplan_cmd))
    app.add_handler(CommandHandler("jobs",jobs_cmd))
    app.add_handler(CommandHandler("self_audit",self_audit_cmd))
    app.add_handler(CommandHandler("money_menu",money_menu_cmd))
    app.add_handler(CommandHandler("best_play",best_play_cmd))
    app.add_handler(CommandHandler("add_play",add_play_cmd))
    app.add_handler(CommandHandler("approve_job",approve_job_cmd))
    app.add_handler(CommandHandler("today",today))
    app.add_handler(CommandHandler("done",done))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    log.info("Konstance Phase Gv2 started.")
    try:
        app.run_polling(drop_pending_updates=True)
    except Exception as e:
        log.exception("Bot polling error: %s", e)
        raise


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        msg = str(e)
        log.error("Startup failed: %s", msg)
        # Distinct exit code so launcher can back off on single-instance conflicts.
        if "Another bot instance is already running" in msg:
            sys.exit(11)
        sys.exit(1)
    except Exception as e:
        log.exception("Unexpected error: %s", e)
        sys.exit(1)
