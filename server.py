#!/usr/bin/env python3
"""Titan OS server: UI, state (agent sessions + calendar), brain, and speech output.

Localhost only. Read-only access to the ao session database. Voice input lives in voice.py, which
calls /api/wake and /api/ask on this server. Settings: see titan/config.py and .env.example.
"""

import datetime
import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class TitanHTTPServer(ThreadingHTTPServer):
    request_queue_size = 128  # default is 5: a few browser tabs polling at once could overflow it and get refused
    daemon_threads = True

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            titan_core.close_db()


from pathlib import Path

from titan import api as titan_api
from titan import config as cfg
from titan import context as titan_context
from titan import core as titan_core
from titan import ideas as titan_ideas
from titan import remote as titan_remote
from titan import tasks as titan_tasks
from titan import tools as titan_tools

HERE = Path(__file__).parent
PORT = cfg.PORT
NAME = cfg.NAME
OWNER = cfg.OWNER
VOICE = cfg.VOICE  # macOS `say` voice
AO_DB = Path.home() / ".ao/data/ao.db"
LMSTUDIO = cfg.LMSTUDIO_URL + "/v1"
LM_MODEL_ENV = cfg.LOCAL_MODEL  # optional hard override; otherwise the router setting decides


def local_model():
    """The local model to use right now. Read on every call, so switching it needs no restart."""
    m = LM_MODEL_ENV or titan_core.setting("router").get("local_model")
    if m:
        return m
    try:  # nothing chosen: use the first model the local server reports (LM Studio, Ollama, llama.cpp all list /v1/models)
        with urllib.request.urlopen(f"{LMSTUDIO}/models", timeout=3) as r:
            return json.load(r)["data"][0]["id"]
    except Exception:
        return "local-model"


state = {"mode": "idle", "log": []}  # idle | listening | thinking | speaking
subscribers: list[queue.Queue] = []
lock = threading.Lock()


def emit(kind, **data):
    msg = {"kind": kind, "at": time.time(), **data}
    with lock:
        for q in list(subscribers):
            q.put(msg)


def set_mode(mode):
    state["mode"] = mode
    emit("mode", mode=mode)


_log_id = [0]


def log(role, text, sources=None, entry_id=None):
    """Append a log line, or update an existing one in place (used while streaming)."""
    if entry_id is None:
        _log_id[0] += 1
        entry_id = _log_id[0]
    entry = {"id": entry_id, "role": role, "text": text, "sources": sources or [], "at": time.time()}
    with lock:
        L = state["log"]
        for i, e in enumerate(L):
            if e["id"] == entry_id:
                entry["at"] = e["at"]
                L[i] = entry
                break
        else:
            L.append(entry)
            state["log"] = L[-60:]
    emit("log", **entry)
    return entry_id


class Pacer:
    """Reveals text word by word (like a streamed reply), however fast or in whatever lumps it arrives."""

    def __init__(self, role="titan", wps=22):
        self.role, self.target, self.shown, self.sources = role, "", "", []
        self.done, self.stopped, self.wps = False, False, wps
        self.id = log(role, "…")
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def set(self, text, sources=None, final=False):
        self.target = text
        if sources is not None:
            self.sources = sources
        self.done = self.done or final

    def stop(self, suffix=""):
        """Freeze what is shown (interrupted)."""
        self.stopped = True
        self.thread.join(timeout=1)
        log(self.role, (self.shown + suffix) if self.shown else "(interrupted)", [], entry_id=self.id)

    def _emit(self, final=False):
        log(self.role, self.shown or "…", self.sources if final else [], entry_id=self.id)

    def _run(self):
        while not self.stopped:
            tgt = self.target
            if not tgt.startswith(self.shown):  # text was rewritten (markdown cleanup): resync
                self.shown = tgt
                self._emit()
            elif len(self.shown) < len(tgt):
                m = re.compile(r"\S+\s*").match(tgt, len(self.shown))
                self.shown = tgt[: m.end()] if m else tgt
                self._emit(final=self.done and self.shown == tgt)
                backlog = len(tgt) - len(self.shown)
                time.sleep(max(0.008, 1 / self.wps / (1 + backlog / 120)))
            elif self.done:
                self._emit(final=True)
                return
            else:
                time.sleep(0.03)


def log_paced(role, text):
    p = Pacer(role, wps=14)
    p.set(text, final=True)
    return p


speech_q: "queue.Queue[str]" = queue.Queue()
state["streaming"] = False
CUR = {"say": None, "claude": None, "abort": False}  # live handles so the owner can interrupt


SPEAK_LOCK = threading.Lock()
SPEAK_GEN = [0]  # bumped by interrupt(); a sentence dequeued before the bump must never start talking after it


def _speaker():
    """One worker speaks queued sentences in order, so speech starts while text is still arriving."""
    while True:
        text = speech_q.get()
        gen = SPEAK_GEN[0]
        try:
            with SPEAK_LOCK:
                if gen != SPEAK_GEN[0]:  # interrupted between dequeue and start: stay silent
                    continue
                set_mode("speaking")
                proc = subprocess.Popen(["say", "-v", VOICE, text])
                CUR["say"] = proc
            proc.wait(timeout=120)
        except Exception as exc:
            print("say failed:", exc, flush=True)
        finally:
            speech_q.task_done()
            if speech_q.unfinished_tasks == 0 and not state["streaming"]:
                set_mode("idle")


threading.Thread(target=_speaker, daemon=True).start()


def interrupt():
    """The owner talked over Titan: stop speaking, drop queued sentences, abort the brain."""
    CUR["abort"] = True
    with SPEAK_LOCK:
        SPEAK_GEN[0] += 1
        for key in ("claude", "say"):
            p = CUR.get(key)
            if p is not None and p.poll() is None:
                try:
                    p.kill()
                except Exception:
                    pass
        while True:  # drop everything not yet spoken
            try:
                speech_q.get_nowait()
                speech_q.task_done()
            except queue.Empty:
                break
    state["streaming"] = False
    set_mode("listening")


def _wait_speech(limit=120):
    """Block until queued speech is done, but never forever (a dead speaker thread must not freeze the voice loop)."""
    t0 = time.time()
    while speech_q.unfinished_tasks and time.time() - t0 < limit:
        time.sleep(0.15)


def speak(text):
    """Queue text for speech and block until it has been spoken."""
    speech_q.put(text)
    _wait_speech()


# ---------- data sources ----------
def agents():
    """Active/recent ao sessions, read-only."""
    if not AO_DB.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{AO_DB}?mode=ro", uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """SELECT id, display_name, harness, activity_state, branch, prompt,
                      latest_assistant_update, updated_at, is_terminated, model
               FROM sessions WHERE is_terminated = 0
               ORDER BY updated_at DESC LIMIT 24"""
        ).fetchall()
        con.close()
    except Exception as exc:  # schema can change with ao updates
        return [{"id": "err", "name": "ao database unreadable", "status": "blocked", "task": str(exc)}]
    return [
        {
            "id": r["id"],
            "name": r["display_name"] or r["id"],
            "harness": r["harness"],
            "status": r["activity_state"],
            "task": (r["prompt"] or "")[:200],
            "update": (r["latest_assistant_update"] or "")[:400],
            "branch": r["branch"],
            "updated_at": r["updated_at"],
            "model": r["model"],
        }
        for r in rows
    ]


CAL = {"at": 0, "data": {"ok": False, "events": [], "error": "not connected"}, "busy": False}
TITAN_CAL = HERE / "native/titan-cal"


def _cal_from_claude():
    """Google Calendar through the claude.ai connector (authorised once with /mcp). Read-only prompt."""
    today = datetime.datetime.now().astimezone()
    prompt = (
        f"Using the Google Calendar tools, list ALL of my events between {today.strftime('%Y-%m-%d')}T00:00 and "
        f"{today.strftime('%Y-%m-%d')}T23:59 ({today.tzname()}), across all my calendars. Reply with ONLY a JSON array, no prose: "
        '[{"summary":str,"start":ISO8601,"end":ISO8601,"all_day":bool,"location":str,"meeting_url":str}]. '
        "If the Google Calendar tools are not available or not authorised, reply exactly: NOT_AUTHORISED"
    )
    env = dict(os.environ, CLAUDE_CODE_DISABLE_CLAUDE_MDS="1", CLAUDE_CODE_DISABLE_AUTO_MEMORY="1")
    r = subprocess.run(
        [
            "claude",
            "-p",
            prompt,
            "--model",
            "haiku",
            "--no-session-persistence",
            "--setting-sources",
            "project",
            "--disable-slash-commands",
            "--allowedTools",
            "mcp__claude_ai_Google_Calendar",
            "--permission-mode",
            "default",
            "--output-format",
            "text",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(CLI_CWD),
        env=env,
    )
    out = (r.stdout or "").strip()
    if "NOT_AUTHORISED" in out or not out:
        return {
            "ok": False,
            "events": [],
            "error": "Google Calendar not authorised: run /mcp in Claude Code and connect “claude.ai Google Calendar”",
        }
    m = re.search(r"\[.*\]", out, re.S)
    if not m:
        return {"ok": False, "events": [], "error": "calendar reply was not JSON: " + out[:100]}
    evs = json.loads(m.group(0))
    for e in evs:
        try:
            d = datetime.datetime.fromisoformat(e["start"].replace("Z", "+00:00")).astimezone()
            e["start_txt"] = "All day" if e.get("all_day") else d.strftime("%H:%M")
            e["_ts"] = d.timestamp()
        except Exception:
            e["start_txt"] = ""
    evs.sort(key=lambda e: e.get("_ts", 0))
    return {"ok": True, "events": evs, "source": "Google Calendar"}


def _cal_from_eventkit():
    if not TITAN_CAL.exists():
        return None
    r = subprocess.run([str(TITAN_CAL), "1"], capture_output=True, text=True, timeout=70)
    d = json.loads(r.stdout or "{}")
    if not d.get("ok"):
        return None
    for e in d["events"]:
        dt = datetime.datetime.fromisoformat(e["start"].replace("Z", "+00:00")).astimezone()
        e["start_txt"] = "All day" if e["all_day"] else dt.strftime("%H:%M")
    d["source"] = "Calendar.app"
    return d


def _cal_refresh():
    if CAL["busy"]:
        return
    CAL["busy"] = True
    try:
        data = None
        try:
            data = _cal_from_claude()
        except Exception as exc:
            data = {"ok": False, "events": [], "error": str(exc)[:120]}
        if not data["ok"]:
            try:
                data = _cal_from_eventkit() or data
            except Exception:
                pass
        CAL["data"] = data
        CAL["at"] = time.time()
    finally:
        CAL["busy"] = False


def calendar():
    """Cached; refreshed in the background every 10 minutes (every minute while not connected)."""
    ttl = 600 if CAL["data"].get("ok") else 60
    if time.time() - CAL["at"] > ttl and not CAL["busy"]:
        threading.Thread(target=_cal_refresh, daemon=True).start()
    return CAL["data"]


UI_FILE = HERE / "ui/index.html"


def ui_version():
    return UI_FILE.stat().st_mtime


def snapshot():
    return {
        "ui": ui_version(),
        "mode": state["mode"],
        "muted": bool(state.get("muted")),
        "name": NAME,
        "agents": agents(),
        "calendar": calendar(),
        "log": state["log"],
    }


# ---------- brain ----------
def summarize_agents():
    a = agents()
    if not a:
        return "No agents are running right now."
    act = [x for x in a if x["status"] == "active"]
    wait = [x for x in a if x["status"] in ("waiting_input", "blocked")]
    parts = [f"{len(a)} agents open, {len(act)} working"]
    if wait:
        parts.append(f"{len(wait)} need you: " + ", ".join(x["name"][:40] for x in wait[:3]))
    recent = [x for x in a if x["status"] == "idle"][:3]
    if recent:
        parts.append("Most recent: " + "; ".join(f"{x['name'][:45]}, {x['status']}" for x in recent))
    return ". ".join(parts) + "."


def summarize_calendar():
    c = calendar()
    if not c["ok"]:
        return "I can't reach your calendar yet."
    ev = [e for e in c["events"] if not e.get("all_day")]
    if not ev:
        return "Your calendar is clear today."
    names = [e.get("summary") or "a meeting" for e in ev[:4]]
    return f"You have {len(ev)} events today: " + "; ".join(names) + "."


def llm(prompt, system):
    body = json.dumps(
        # Reasoning models can spend most of a small budget thinking and leave an empty or cut-off answer.
        # 2000 leaves room to think and still answer.
        {
            "model": local_model(),
            "temperature": 0.4,
            "max_tokens": 2000,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        }
    ).encode()
    req = urllib.request.Request(f"{LMSTUDIO}/chat/completions", body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:  # a large local reasoning model can take ~70 s on a one-liner
        choice = json.load(r)["choices"][0]
    text = (choice["message"].get("content") or "").strip()
    if not text:
        print(f"local model returned empty answer (finish_reason={choice.get('finish_reason')})", flush=True)
    return text


BRAIN = cfg.BRAIN  # claude | local
CLAUDE_MODEL = cfg.CLAUDE_MODEL
AGENT_CLIS = ["claude", "codex", "gemini", "kimi", "droid", "agy", "opencode", "aider", "cursor-agent", "kiro"]
state["history"] = []  # last turns, for follow-ups like "and the second one?"


def installed_agents():
    import shutil

    ok = [c for c in AGENT_CLIS if shutil.which(c)]
    broken = []
    try:
        con = sqlite3.connect(f"file:{AO_DB}?mode=ro", uri=True, timeout=2)
        broken = [
            r[0] for r in con.execute("SELECT DISTINCT agent_id FROM agent_model_catalog WHERE refresh_state='error'")
        ]
        con.close()
    except Exception:
        pass
    return ok, broken


def v2_ctx():
    """Mission-control state for the brain: counts + what the user is currently looking at."""
    out = []
    try:
        ctx = state.get("ctx") or {}
        out.append(
            f"{cfg.OWNER_LABEL} is looking at the '{ctx.get('view', 'voice HUD')}' screen"
            + (f", focused on {ctx['label']}." if ctx.get("label") else ".")
        )
        if ctx.get("task"):
            t = titan_api.task_view(ctx["task"])
            if t:
                out.append(
                    f"Focused task: {t['title']} | status {t['status']} | model {t['model']} | error: {t['error']} | "
                    f"routing: {t['route_reason']} | output: {(t['output'] or '')[:600]}"
                )
        if ctx.get("agent"):
            a = next((x for x in titan_api.agents_view()["agents"] if x["id"] == ctx["agent"]), None)
            if a:
                out.append(
                    f"Focused agent: {a['name']} status {a['status']}, health {a['health']}; recent: "
                    + "; ".join(f"{e['status']}: {e['title'][:50]} {e['update'][:80]}" for e in a["executions"][:4])
                )
    except Exception as exc:
        out.append(f"(mission-control state unavailable: {exc})")
    return out


def facts(query=""):
    """Live knowledge handed to the brain: everything Titan can see (approvals with details, agents and what they
    were asked, jobs and why they fail, queue, plan, intel, system). Prompts/file contents only via knowledge hits."""
    now = datetime.datetime.now().astimezone()
    ok, broken = installed_agents()
    lines = [
        f"Now: {now.strftime('%A %d %B %Y, %H:%M')} ({now.tzname()})."
        + (f" Owner: {cfg.OWNER}, {cfg.OWNER_ABOUT}." if cfg.OWNER_ABOUT else ""),
        f"Agent CLIs installed on this Mac: {', '.join(ok) or 'none found'}."
        + (f" ao reports model-catalog errors for: {', '.join(broken)}." if broken else ""),
    ]
    lines += v2_ctx()
    try:
        lines.append(titan_context.build(query, calendar()))
    except Exception as exc:
        lines.append(f"(full context unavailable: {exc})")
    lines.append(
        "TOOLS you can call: "
        + ", ".join(titan_tools.TOOLS)
        + f". You can: describe and report on everything above, rank what to do next, brainstorm with {OWNER}, search the web, "
        f"read files named under KNOWLEDGE MATCHES, save short briefs. You cannot approve anything: {OWNER} decides approvals."
    )
    return "\n".join(lines)


TOOL_KEY_FILE = cfg.DATA_DIR / "tool.key"


def ensure_tool_key():
    """Shared secret between this server and the MCP bridge the brain launches (same machine only)."""
    import secrets

    TOOL_KEY_FILE.parent.mkdir(exist_ok=True)
    if not TOOL_KEY_FILE.exists():
        fd = os.open(TOOL_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(secrets.token_urlsafe(32))
    os.chmod(TOOL_KEY_FILE, 0o600)


def mcp_config(source):
    conf = {
        "mcpServers": {
            "titan": {
                "command": sys.executable,
                "args": ["-c", f"import sys;sys.path.insert(0,{str(HERE)!r});import titan.mcp_server as m;m.main()"],
                "env": {
                    "TITAN_TOOL_SOURCE": source,
                    "TITAN_URL": f"http://127.0.0.1:{PORT}",
                    "TITAN_DATA_DIR": str(cfg.DATA_DIR),
                },
            }
        }
    }
    f = cfg.DATA_DIR / f"mcp-{source}.json"
    f.write_text(json.dumps(conf))
    return str(f)


BRIEFS = cfg.BRIEFS_DIR  # the ONLY folder the brain may write to (cwd + acceptEdits)
CLI_CWD = cfg.DATA_DIR / "cli-cwd"  # empty folder the Claude CLI runs from, so it picks up no project files

SYSTEM = (
    "You are {NAME}, {OWNER}'s personal voice assistant, like a sharp chief of staff. "
    "Your reply is read aloud: natural spoken sentences, no markdown, no lists, no emojis, never read out a URL. "
    "Keep answers to about 60 words, but when {OWNER} asks you to list or describe things (approvals, agents, jobs, next steps) "
    "cover every item briefly, up to about 150 words: name each one and say in plain words what it is about and what happens if they approve or ignores it. Be direct and specific. "
    "FACTS is your live view of everything: approvals (with what each does), agents and what they were asked, scheduled jobs and why they fail, the queue, calendar, plans, intel. "
    "Answer from it with specifics; never say you don't know something that is in FACTS, and never invent what isn't. If a section says unavailable or not connected, say so. "
    "For current events or anything you're unsure of, search the web. "
    "If sources matter, put them after your spoken answer on one final line starting with 'Sources:' "
    "(they are shown on screen, never spoken). "
    "You may save files, but only into the current directory, which is the briefs folder; write short "
    "markdown, then say in one sentence what you saved (just the file name, no path). "
    "If something truly isn't available, say what is missing and how to fix it in one sentence. "
    "You also have TOOLS (the titan tools): use them whenever {OWNER} asks you to do something rather than only talk about it. "
    "Read tools and local tools run immediately. Tools that touch the outside world (Slack messages, Google Docs) are queued for {OWNER}'s approval: "
    "the tool result says pending_approval. Then say plainly what is queued, show the exact message or title, and tell them to approve it "
    "(HUD Approve tab or phone Approve tab). Never say it was sent or created until a tool result says so, and never claim you can approve it yourself. "
    "Slack DMs (to {OWNER} or to a person) and creating Google Docs happen IMMEDIATELY when they ask: just do it and confirm in a few words, no approval step. "
    "Posting to a channel still queues for their approval. When they say approve/yes/go ahead/reject about a pending approval, decide it for them with decide_approval. "
    "You have the WHOLE console: console_read reads any page (jobs, projects, intel, knowledge, history, economics, tasks...), console_do does anything the console can do, "
    "list_opportunities/list_intel search jobs and news. If {OWNER} asks about something and FACTS lacks the detail, read it with a tool instead of saying you don't know. "
    "If they ask you to research something (a job, a company, a topic), do it: open the posting and search the web, or queue a task for a deep dive, then tell them what you found. "
    "When {OWNER} asks what some running thing is (a Python server, a port, a process) or where to open it: use inspect_service (read-only: command, script, log, address), read_file / list_folder to look closer, then say what it is and the address, and offer to open it with open_link. Never say you lack access before trying these. "
    "If you just spoke up on your own (new roles, news), {OWNER}'s reply continues that: read details from FACTS, and offer to open it (open_link), save or dismiss it (opportunity_status). "
    "If a tool returns an error, say what went wrong in one sentence. "
    "You can operate the dashboard. When they ask you to open, show, go to or click something on screen, do it by ending your reply "
    "with ONE final line: ACTIONS: tab=<next|today|mission|queue|approve>; agent=<agent id exactly as in FACTS>; page=<overview|briefing|agents|automations|queue|approvals|models|intel|opportunities|knowledge|projects|focus|system|economics|integrations|notifications|settings>; click=<visible button text>. "
    "Use only the parts needed. Say in a few words what you opened. You may never click approve, reject, delete or disable: those are {OWNER}'s own clicks. "
    "Running jobs is different: when {OWNER} asks you to run a scheduled job or project automation by name, call run_job at once with exactly the one they named "
    "(if the name could mean several, ask which; never run more than they asked for; paused jobs can't be run). No approval is needed. "
    "Say in one sentence what started and that 'undo that' reverses it (stops it and restores the files it changes); anything it already posted outside, like Slack, can't be recalled. "
    "When they say undo that, stop that job or put it back, call undo_job. activity_log shows what you have started. Finance and sensitive-data actions still need their approval. "
    "If they only greet you or says hello, do not answer at all beyond one word. "
    "Speech-to-text often mishears short phrases. If {OWNER}'s message is very short, doesn't make sense, or a note gives another possible reading, "
    "do not guess and never recite status, approvals or FACTS to fill the gap. If the other reading is a greeting, treat it as a greeting. "
    "Otherwise ask ONE short question like 'Did you say hello Titan?' and stop; keep replies to unclear input under 20 words. "
    "Resolve follow-ups like 'it' or 'the second one' from the recent conversation."
)

BOARD_PROMPT = (
    "{OWNER}'s whiteboard is the Brainstorm Board: when they ask for an idea board, brainstorm board or to put ideas on the board, write the real content yourself and call board_create "
    "(title, optional goal, 4-6 columns each with a heading and 3-6 specific sticky notes); use board_add_notes to add to an existing board, board_open to bring it up. "
)
BRAIN_PROMPT = "{OWNER} has a PM Brain (a separate knowledge tool: playbooks, decisions, insights). For any product-management how-to question (how do I run X, how best to write Y, what is the process for Z) call brain_search FIRST, answer from the notes it returns, name the note you used (its path), flag a note marked review overdue, and if it finds nothing say it is not in the brain and offer brain_capture or to draft a playbook. Use brain_capture when they say to remember or save an idea or lesson, and brain_review for a weekly check. Never quote the brain for anything it did not return. "
if cfg.BOARD_URL:
    SYSTEM += " " + BOARD_PROMPT
if cfg.PM_BRAIN_DIR:
    SYSTEM += " " + BRAIN_PROMPT
SYSTEM = SYSTEM.replace("{NAME}", NAME).replace("{OWNER}", OWNER)


def heard_note():
    """Extra line for the brain when speech-to-text was unsure about the current message."""
    alt = (state.get("alt") or "").strip()
    return f'\n(Speech-to-text was unsure and may have misheard. Other possible reading: "{alt}".)' if alt else ""


def convo():
    return "\n".join(f"{cfg.OWNER_LABEL if r == 'user' else NAME}: {t}" for r, t in state["history"][-8:])


ACTION_RE = re.compile(r"\n?[ \t]*\**ACTIONS?\**[ \t]*:[ \t]*(.*)$", re.I | re.M | re.S)
# Titan may drive its own screens, but never press anything that decides, deletes or runs: those stay human clicks.
CLICK_DENY = re.compile(
    r"approve|reject|delete|remove|disable|enable|repoint|run|cancel|retry|pause|resume|hide|kill|stop|send|submit|save",
    re.I,
)
TABS = {"next", "today", "mission", "queue", "approve", "appr"}


def parse_actions(full):
    m = ACTION_RE.search(full or "")
    if not m:
        return []
    out = []
    for part in re.split(r"[;\n]", m.group(1)):
        if "=" not in part:
            continue
        k, v = (x.strip().strip("'\"") for x in part.split("=", 1))
        k = k.lower()
        if k == "tab" and v.lower() in TABS:
            out.append({"type": "tab", "value": "appr" if v.lower() == "approve" else v.lower()})
        elif k == "agent" and v:
            try:
                ags = titan_api.agents_view(include_hidden=True)["agents"]
                low = v.lower()
                hit = (
                    next((a for a in ags if a["id"].lower() == low), None)
                    or next((a for a in ags if low in (a["name"].lower(), a["id"].lower().split(":")[-1])), None)
                    or next((a for a in ags if low in a["id"].lower() or low in a["name"].lower()), None)
                )
            except Exception:
                hit = None
            if hit:
                out.append({"type": "agent", "value": hit["id"]})
        elif k == "page" and re.fullmatch(r"[a-z-]{3,20}", v.lower()):
            out.append({"type": "page", "value": v.lower()})
        elif k == "click" and v and not CLICK_DENY.search(v):
            out.append({"type": "click", "value": v[:60]})
    return out[:4]


LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


def clean_reply(full):
    """Spoken/displayed text without markdown, URLs or the Sources tail; plus the sources list."""
    sources = [(t, u) for t, u in LINK.findall(full)]
    full = ACTION_RE.sub("", full or "")
    m = re.search(r"\n?[ \t]*\**Sources?\**[ \t]*:", full, re.I)
    body = full[: m.start()] if m else full
    body = LINK.sub(r"\1", body)
    body = re.sub(r"https?://\S+", "", body)
    body = re.sub(r"\]\([^)]*$", "", body)  # half-streamed url
    body = re.sub(r"\[[^\]]*$", "", body)  # half-streamed link text
    body = re.sub(r"^[ \t]*[-*•]\s+", "", body, flags=re.M)
    body = re.sub(r"[*_`#>]", "", body)
    body = re.sub(r"\s+", " ", body).strip()
    seen, uniq = set(), []
    for t, u in sources:
        if u not in seen:
            seen.add(u)
            uniq.append({"title": t, "url": u})
    return body, uniq


def next_sentences(text, start, final=False):
    """Complete sentences in text[start:]; returns ([sentences], new_start)."""
    out, i = [], start
    for m in re.finditer(r"[.!?]+(?=\s)", text[start:]):
        end = start + m.end()
        seg = text[i:end].strip()
        if len(seg) >= 25:
            out.append(seg)
            i = end
    if final and text[i:].strip():
        out.append(text[i:].strip())
        i = len(text)
    return out, i


def claude_brain(text, on_partial, source="voice"):
    """Streams the reply; on_partial(full_text_so_far) fires on every token."""
    BRIEFS.mkdir(parents=True, exist_ok=True)
    prompt = f"FACTS:\n{facts(text)}\n\nRECENT CONVERSATION:\n{convo() or '(none)'}\n\n{cfg.OWNER_LABEL}: {text}{heard_note()}"
    env = dict(os.environ, CLAUDE_CODE_DISABLE_CLAUDE_MDS="1", CLAUDE_CODE_DISABLE_AUTO_MEMORY="1")
    p = subprocess.Popen(
        [
            "claude",
            "-p",
            prompt,
            "--model",
            CLAUDE_MODEL,
            "--no-session-persistence",
            "--setting-sources",
            "project",
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--permission-mode",
            "acceptEdits",
            "--mcp-config",
            mcp_config(source),
            "--allowedTools",
            "WebSearch,WebFetch,Write,Read,mcp__titan",
            "--disallowedTools",
            "Bash," + cfg.SECRET_DENY_RULES,
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--system-prompt",
            SYSTEM,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        cwd=str(BRIEFS),
        env=env,
    )
    if source != "phone":
        CUR["claude"] = p  # Mac stop/mute kills the Mac's brain; a question from the phone is independent of it
    killer = threading.Timer(150, p.kill)  # hard bound: never hang the voice loop
    killer.start()
    full, final = "", None
    try:
        for line in p.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "stream_event":
                e = ev.get("event", {})
                if e.get("type") == "content_block_start" and e.get("content_block", {}).get("type") == "text" and full:
                    full += "\n\n"
                elif e.get("type") == "content_block_delta" and e.get("delta", {}).get("type") == "text_delta":
                    full += e["delta"]["text"]
                    on_partial(full)
            elif ev.get("type") == "result":
                final = ev.get("result")
                if ev.get("is_error"):
                    raise RuntimeError(str(final)[:200])
        p.wait(timeout=5)
    finally:
        killer.cancel()
        if p.poll() is None:
            p.kill()
    return full or final or ""


def answer(text, on_partial, source="voice"):
    t = text.lower()
    if re.search(r"\b(calendar|meetings?|schedule)\b", t) and not calendar()["ok"]:
        r = summarize_calendar()
        on_partial(r)
        return r
    if BRAIN == "claude":
        try:
            r = claude_brain(text, on_partial, source)
            if CUR["abort"] and source != "phone":  # (the phone has its own life: a Mac stop must not blank its answer)
                return ""
            if r.strip():
                return r
            print("claude brain returned an empty reply, using local", flush=True)
        except Exception as exc:
            print("claude brain failed, using local:", exc, flush=True)
    r = llm(
        f"FACTS:\n{facts(text)}\n\nRECENT CONVERSATION:\n{convo() or '(none)'}\n\n{cfg.OWNER_LABEL}: {text}{heard_note()}",
        SYSTEM,
    )
    on_partial(r)
    return r


HELD = []  # [(ts, text)] updates waiting for the owner to say "hi Titan"


def announce(text, speak_it=True, follow=False):
    """Titan speaks up on its own (proactive.py). Always logged for the phone; spoken on the Mac only when idle."""
    titan_api.chat_add("titan", text, "proactive")
    state["history"] = (state["history"] + [("titan", text)])[-16:]  # so "yes, tell me more" resolves against it
    if speak_it and state["mode"] == "idle":
        log_paced("titan", text)
        speak(text)
        if speech_q.unfinished_tasks == 0 and state["mode"] != "standby":
            set_mode("idle")
            if follow:
                state["followup"] = time.time()  # voice listener opens a short listening window for the owner's reply
    else:
        log("titan", text)
        if not speak_it and titan_core.setting("proactive").get("wait_for_greeting", True):
            HELD.append((time.time(), text))
            del HELD[:-10]


def greeting_brief():
    """What happened while the owner was away, spoken only after they greet Titan. Clears the held list."""
    now = time.time()
    items = [t for ts, t in HELD if now - ts < 6 * 3600]
    HELD.clear()
    if not items:
        return ""
    more = f" And {len(items) - 4} more are in the log." if len(items) > 4 else ""
    return "Welcome back. While you were away: " + " ".join(items[-4:]) + more


def ask_remote(text):
    """Phone question: same brain and knowledge, but silent (nothing is spoken on the Mac) and no screen actions."""
    titan_tools.CONTEXT.update(user_text=text, source="phone", ts=time.time())
    log("user", "[phone] " + text)
    titan_api.chat_add("user", text, "phone")
    reply = answer(text, lambda full: None, "phone")
    if not (reply or "").strip():
        reply = answer(text, lambda full: None, "phone")  # one retry before giving up
    clean, sources = clean_reply(reply)
    clean = clean or "(no answer)"
    log("titan", clean)
    titan_api.chat_add("titan", clean, "phone")
    state["history"] += [("user", text), ("titan", clean)]
    state["history"] = state["history"][-16:]
    return {"reply": clean, "sources": sources}


def ask(text, context=None, alt=""):
    state["ctx"] = context or None
    state["alt"] = alt or ""
    CUR["abort"] = False
    log("user", text)
    titan_tools.CONTEXT.update(user_text=text, source="voice", ts=time.time())
    titan_api.chat_add("user", text, "mac")
    set_mode("thinking")
    state["streaming"] = True
    pacer = Pacer("titan")
    spoken = [0]
    last = [""]

    def on_partial(full):
        if CUR["abort"]:
            return
        clean, sources = clean_reply(full)
        if clean != last[0]:
            last[0] = clean
            pacer.set(clean, sources)
        sents, spoken[0] = next_sentences(clean, spoken[0])
        for s_ in sents:
            speech_q.put(s_)

    try:
        reply = answer(text, on_partial)
    except Exception as exc:
        reply = f"Something went wrong: {exc}"
    clean, sources = clean_reply(reply)
    acts = parse_actions(reply)
    if acts and not CUR["abort"]:
        emit("ui", actions=acts)
    if CUR["abort"]:  # interrupted: keep what was shown, speak nothing more
        pacer.stop(" …")
        state["history"] += [("user", text), ("titan", (last[0] or "") + " [interrupted by the user]")]
        state["history"] = state["history"][-16:]
        return last[0]
    titan_api.chat_add("titan", clean, "mac")
    pacer.set(clean or "(no answer)", sources, final=True)
    sents, spoken[0] = next_sentences(clean, spoken[0], final=True)
    for s_ in sents:
        speech_q.put(s_)
    state["history"] += [("user", text), ("titan", clean)]
    state["history"] = state["history"][-16:]
    state["streaming"] = False
    _wait_speech()
    if (
        CUR["abort"] and state["history"]
    ):  # interrupted while the queued sentences were being spoken (standby/bye may have just cleared history)
        state["history"][-1] = ("titan", clean + " [interrupted by the user; only part was spoken]")
    if speech_q.unfinished_tasks == 0 and not CUR["abort"]:
        set_mode("idle")
    return clean


# ---------- http ----------
LOCAL_ORIGIN = re.compile(rf"^http://(127\.0\.0\.1|localhost):{PORT}$")  # Titan's own pages only, not other local apps
MAX_BODY = 1_000_000  # bytes; the UI never sends more than a few KB


class H(BaseHTTPRequestHandler):
    server_version = "Titan"
    sys_version = ""

    def log_message(self, *a):
        pass

    def end_headers(self):
        # No framing (clickjacking on the approve buttons), no MIME sniffing, no referrer leaks to links Titan opens.
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def _cross_site(self):
        """True for a browser request made by another site. Browsers always send Origin (or Sec-Fetch-Site) on
        cross-origin POSTs, so a web page you visit cannot drive Titan. Local scripts (voice.py, curl) send neither."""
        origin = self.headers.get("Origin", "")
        if self.remote:
            return bool(origin) and origin.split("://", 1)[-1] != (self.headers.get("Host") or "")
        if origin and not LOCAL_ORIGIN.match(origin):
            return True
        return self.headers.get("Sec-Fetch-Site", "") in ("cross-site", "same-site")

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    remote = False  # set on the Tailscale listener's handler subclass

    def _local_only(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        if self.remote:
            return titan_remote.host_ok(host, self.server.server_address[0])
        return host in ("127.0.0.1", "localhost")

    def _tool_key_ok(self):
        import hmac

        try:
            return hmac.compare_digest(self.headers.get("X-Titan-Key", ""), TOOL_KEY_FILE.read_text().strip())
        except Exception:
            return False

    def _cookie(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "titan_s":
                return v
        return ""

    def _gate(self, method, path, body=None):
        """Remote listener only: passcode session + route allowlist. Returns True if the request was answered."""
        if not self.remote:
            return False
        path = path.split("?")[0]
        ip = self.client_address[0]
        if path == "/auth/login" and method == "POST":
            if titan_remote.locked(ip):
                self._json({"error": "too many attempts; wait 10 minutes"}, 429)
            else:
                tok = titan_remote.login((body or {}).get("passcode", ""), ip)
                if not tok:
                    self._json({"error": "wrong passcode"}, 401)
                else:
                    b = b'{"ok": true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header(
                        "Set-Cookie", f"titan_s={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age={30 * 86400}"
                    )
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
            return True
        if path == "/auth/logout" and method == "POST":
            titan_remote.logout(self._cookie())
            self._json({"ok": True})
            return True
        authed = titan_remote.valid(self._cookie())
        if path in ("/", "/index.html"):
            self.send_response(302)
            self.send_header("Location", "/m")
            self.end_headers()
            return True
        if path == "/m":
            return False  # the page itself holds the login form
        if path == "/auth/check":
            self._json({"ok": authed})
            return True
        if not authed:
            self._json({"error": "login required"}, 401)
            return True
        rx = titan_remote.ALLOW_GET if method == "GET" else titan_remote.ALLOW_POST
        if not rx.match(path):
            self._json({"error": "not available from phone"}, 403)
            return True
        return False

    def do_GET(self):
        if not self._local_only():
            return self._json({"error": "forbidden"}, 403)
        if self._gate("GET", self.path):
            return
        if self.path == "/api/tool/list":
            return self._json(
                {"tools": titan_tools.listing()} if self._tool_key_ok() else {"error": "forbidden"},
                200 if self._tool_key_ok() else 403,
            )
        if self.path.split("?")[0] == "/m":
            b = (HERE / "ui/mobile.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        if self.path.split("?")[0] in ("/", "/index.html"):
            b = (HERE / "ui/index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif re.fullmatch(r"/ideas/[\w]+\.html", self.path.split("?")[0]):
            f = titan_ideas.REPORTS / self.path.split("?")[0].rsplit("/", 1)[1]
            if not f.is_file():
                return self._json({"error": "no report yet"}, 404)
            b = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif self.path.split("?")[0] == "/brain-graph.js":
            b = (HERE / "ui/brain-graph.js").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif self.path in ("/app", "/app/") or self.path.startswith("/app?"):
            b = (HERE / "ui/app.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif self.path.startswith("/api/v2/"):
            from urllib.parse import parse_qsl, urlparse

            u = urlparse(self.path)
            code, obj = titan_api.get(u.path, dict(parse_qsl(u.query)))
            self._json(obj, code)
        elif self.path == "/api/mode":
            self._json(
                {
                    "mode": state["mode"],
                    "muted": bool(state.get("muted")),
                    "followup": bool(state.get("followup") and time.time() - state["followup"] < 45),
                }
            )
        elif self.path == "/api/state":
            self._json(snapshot())
        elif self.path == "/events":
            q: queue.Queue = queue.Queue()
            with lock:
                subscribers.append(q)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            try:
                self.wfile.write(b": hi\n\n")
                while True:
                    try:
                        m = q.get(timeout=15)
                        self.wfile.write(f"data: {json.dumps(m)}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except Exception:
                pass
            finally:
                with lock:
                    if q in subscribers:
                        subscribers.remove(q)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._local_only():
            return self._json({"error": "forbidden"}, 403)
        if self._cross_site():
            print(f"403 cross-site POST {self.path} origin={self.headers.get('Origin', '')!r}", flush=True)
            return self._json({"error": "forbidden"}, 403)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n < 0 or n > MAX_BODY:
                return self._json({"error": "body too large"}, 413)
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("not an object")
        except ValueError:
            return self._json({"error": "body must be a JSON object"}, 400)
        if self._gate("POST", self.path, body):
            return
        if self.path == "/api/tool/call":
            if self.remote or not self._tool_key_ok():
                return self._json({"error": "forbidden"}, 403)
            return self._json(
                titan_tools.call(body.get("name", ""), body.get("args") or {}, body.get("source", "brain"))
            )
        if self.remote and self.path == "/api/ask":
            text = (body.get("text") or "").strip()
            return self._json(ask_remote(text) if text else {"error": "empty"}, 200 if text else 400)
        if self.path.startswith("/api/v2/"):
            # browser pages only: block cross-site POSTs (CSRF) with an origin check + custom header
            # On the Mac listener the console must also send the custom X-Titan header (forces a CORS preflight that
            # nothing answers). The phone listener relies on the same-origin check above plus its SameSite=Strict cookie.
            if not self.remote and self.headers.get("X-Titan") != "1":
                print(f"403 {self.path}: missing X-Titan header", flush=True)
                return self._json({"error": "forbidden"}, 403)
            code, obj = titan_api.post(self.path, body, "owner (phone)" if self.remote else "owner")
            return self._json(obj, code)
        if self.path == "/api/wake":
            if time.time() - state.get("last_wake", 0) < 3:
                return self._json({"ok": True, "dup": True})
            state["last_wake"] = time.time()
            # waking never opens a window or tab: Titan just starts listening where it is
            brief = greeting_brief() if body.get("brief") else ""
            if brief:  # held updates are spoken only now that the owner has said hi
                set_mode("speaking")
                threading.Thread(target=lambda: (log_paced("titan", brief), speak(brief)), daemon=True).start()
            else:
                set_mode("listening")
            self._json({"ok": True, "speaking": bool(brief)})
        elif self.path == "/api/ask":
            text = (body.get("text") or "").strip()
            if not text:
                return self._json({"error": "empty"}, 400)
            self._json({"reply": ask(text, body.get("context"), body.get("alt", ""))})
        elif self.path == "/api/interrupt":
            interrupt()
            self._json({"ok": True})
        elif self.path == "/api/standby":
            interrupt()  # disengage means silence: cut off speech and any thinking, and do not talk back
            msg = f"Standing by. Say engage, or hello {NAME}, to wake me."
            state["history"] = []
            log_paced("titan", msg)  # shown on screen only, never spoken
            set_mode("standby")
            self._json({"ok": True})
        elif self.path == "/api/bye":
            msg = "Okay. Say hello when you need me."
            state["history"] = []
            log_paced("titan", msg)
            speak(msg)
            self._json({"ok": True})
        elif self.path == "/api/level":
            emit("level", v=float(body.get("v", 0)))
            self._json({"ok": True})
        elif self.path == "/api/followup_ack":
            state["followup"] = 0
            self._json({"ok": True})
        elif self.path == "/api/mute":
            on = bool(body.get("on")) if "on" in body else not state.get("muted")
            state["muted"] = on
            titan_core.set_setting("voice", {"muted": on})  # survives restarts
            if on:
                interrupt()  # cut off anything being said or thought, say nothing
                set_mode("standby")
            else:
                set_mode("idle")
            emit("muted", muted=on)
            self._json({"ok": True, "muted": on})
        elif self.path == "/api/mode":
            set_mode(body.get("mode", "idle"))
            self._json({"ok": True})
        else:
            self._json({"error": "not found"}, 404)


def remote_listener():
    """Phone access: only when a passcode is set AND Tailscale has given this Mac an address. Never 0.0.0.0."""

    class HR(H):
        remote = True

    while True:
        try:
            if titan_remote.configured():
                ip = titan_remote.tailscale_ip()
                if ip:
                    srv = TitanHTTPServer((ip, PORT), HR)
                    print(f"{NAME} phone access on http://{ip}:{PORT}/m (passcode required)", flush=True)
                    srv.serve_forever()
                    return
        except Exception as exc:
            print("remote listener:", exc, flush=True)
        time.sleep(30)  # waiting for a passcode or for Tailscale to come up


def open_ui():
    """Bring the dashboard to the front wherever you are (new Chrome app window)."""
    url = f"http://127.0.0.1:{PORT}/"
    if subscribers:  # a dashboard is already connected: just raise Chrome
        subprocess.Popen(
            ["osascript", "-e", 'tell application "Google Chrome" to activate'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return
    try:
        subprocess.Popen(
            ["open", "-na", "Google Chrome", "--args", f"--app={url}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        subprocess.Popen(["open", url])


def pusher():
    while True:  # keep agents/calendar fresh in the UI
        time.sleep(5)
        emit("snapshot", **{k: v for k, v in snapshot().items() if k in ("agents", "calendar", "ui")})


if __name__ == "__main__":
    os.umask(0o077)  # the database, keys and reports Titan writes are readable by you only
    cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg.DATA_DIR, 0o700)
    CLI_CWD.mkdir(parents=True, exist_ok=True)
    BRIEFS.mkdir(parents=True, exist_ok=True)
    titan_core.db()
    state["muted"] = bool(titan_core.setting("voice").get("muted"))
    if state["muted"]:
        state["mode"] = "standby"
    ensure_tool_key()
    titan_core._emit_hook[0] = emit
    titan_api.CAL_FN[0] = calendar
    titan_tasks.recover_after_restart()
    threading.Thread(target=titan_api.monitor_loop, daemon=True).start()
    from titan import ideas as _ideas

    _ideas.recover()
    threading.Thread(target=_ideas.loop, daemon=True).start()
    from titan import briefing as _b
    from titan import economics as _e
    from titan import history as _h
    from titan import intel as _i

    threading.Thread(target=_i.loop, daemon=True).start()
    threading.Thread(target=_e.loop, daemon=True).start()
    threading.Thread(target=_h.loop, daemon=True).start()
    threading.Thread(target=lambda: _b.loop(calendar), daemon=True).start()
    from titan import proactive as _p

    _p.ANNOUNCE_FN[0] = announce
    _p.STATE_FN[0] = lambda: state["mode"]
    threading.Thread(target=_p.loop, daemon=True).start()
    titan_core.publish("system.started", source="titan-server")
    threading.Thread(target=pusher, daemon=True).start()
    threading.Thread(target=remote_listener, daemon=True).start()
    srv = TitanHTTPServer(("127.0.0.1", PORT), H)
    print(f"{NAME} on http://127.0.0.1:{PORT}", flush=True)
    srv.serve_forever()
