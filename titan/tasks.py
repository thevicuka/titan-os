"""Work queue, approvals (enforced here, server-side) and the capability-aware model router."""

import json
import os
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from . import adapters, config
from .core import new_id, one, publish, rows, run, setting

HERE = Path(__file__).resolve().parent.parent
BRIEFS = config.BRIEFS_DIR
# Folders workers may read (and write, when the task allows it) besides briefs/. Default: ./workspace. TITAN_WORKER_DIRS=/a:/b
WORKER_DIRS = config.WORKER_DIRS
RUNNING: dict[str, dict] = {}  # task_id -> {"proc": Popen|None, "cancel": bool}  (only processes Titan itself started)
CLAUDE_MODEL = config.CLAUDE_MODEL
OPENAI_MODEL = os.environ.get("TITAN_OPENAI_MODEL", "")  # run through the Codex CLI; empty = the CLI's default model
OPENAI_EFFORT = os.environ.get("TITAN_OPENAI_EFFORT", "medium")
COMPLEX_WORDS = (
    "analyze",
    "analyse",
    "research",
    "compare",
    "strategy",
    "plan",
    "architecture",
    "write a report",
    "investigate",
    "review",
    "design",
    "code",
    "implement",
    "search the web",
    "latest",
)


# ---------------------------------------------------------------- router
def classify(text):
    words = len(text.split())
    hard = any(w in text.lower() for w in COMPLEX_WORDS)
    return {
        "words": words,
        "complexity": "high" if (hard or words > 80) else "low",
        "needs_web": any(w in text.lower() for w in ("latest", "search the web", "news", "current", "today")),
    }


def route(text, needs_write=False):
    """Pick a provider. Not a blind sequence: complexity, availability, web need and policy all count."""
    cfg = setting("router")
    c = classify(text)
    lm = adapters.lmstudio_models()
    loaded = [m for m in lm.get("models", []) if m["state"] == "loaded" and m["type"] in ("llm", "vlm")]
    providers = adapters.cloud_providers()
    claude_ok, openai_ok = providers[0]["configured"], providers[1]["configured"]
    notes = []
    for prov in cfg["order"]:
        if prov in cfg.get("restricted", []):
            notes.append(f"{prov}: restricted by your settings")
            continue
        if prov == "local":
            if not loaded:
                notes.append("local: no model loaded" if lm["ok"] else "local: LM Studio unreachable")
                continue
            if c["needs_web"] or needs_write:
                notes.append("local: task needs web access or file writes, which local models here cannot do")
                continue
            if c["complexity"] == "high" and cfg["cost_preference"] != "highest_cost":
                notes.append(f"local: task looks complex ({c['words']} words / hard keywords)")
                continue
            pref = cfg.get("local_model") or ""
            pick = next((m for m in loaded if m["id"] == pref), None)
            if pref and not pick:
                notes.append(f"local: preferred model {pref} is not loaded, using {loaded[0]['id']}")
            pick = pick or loaded[0]
            return {
                "provider": "local",
                "model": pick["id"],
                "reason": "; ".join(
                    notes + [f"simple task ({c['words']} words), local model {pick['id']} is loaded; no cloud cost"]
                ),
            }
        if prov == "claude":
            if not cfg["allow_cloud"]:
                notes.append("claude: cloud disabled in settings")
                continue
            if not claude_ok:
                notes.append("claude: CLI not installed")
                continue
            return {
                "provider": "claude",
                "model": CLAUDE_MODEL,
                "reason": "; ".join(
                    notes
                    + [
                        "Claude chosen: "
                        + (
                            "complex or web-dependent task"
                            if c["complexity"] == "high" or c["needs_web"]
                            else "local unavailable"
                        )
                    ]
                ),
            }
        if prov == "openai":
            if not cfg["allow_cloud"]:
                notes.append("openai: cloud disabled in settings")
                continue
            if not openai_ok:
                notes.append("openai: Codex CLI not installed")
                continue
            return {
                "provider": "openai",
                "model": OPENAI_MODEL,
                "reason": "; ".join(notes + ["OpenAI (Codex) chosen: earlier providers unavailable"]),
            }
    return {"provider": None, "model": None, "reason": "; ".join(notes) or "no provider available"}


def _log_route(task_id, text, sel, reason, fallback, result, latency, tokens=None):
    run(
        "INSERT INTO routing_log(ts,task_id,task,selected,reason,fallback,result,latency,tokens) VALUES(?,?,?,?,?,?,?,?,?)",
        (time.time(), task_id, text[:200], sel, reason, fallback, result, latency, tokens),
    )


# ---------------------------------------------------------------- approvals
def level_for(category):
    return setting("permissions").get(category, 3)  # unknown categories need approval


def request_approval(
    task_id, requester, action, category, reason, context="", outcome="", consequences="", payload=None
):
    aid = new_id("apr")
    run(
        """INSERT INTO approvals(id,task_id,requester,action,category,reason,context,outcome,consequences,payload,status,created)
           VALUES(?,?,?,?,?,?,?,?,?,?,'pending',?)""",
        (
            aid,
            task_id,
            requester,
            action,
            category,
            reason,
            context,
            outcome,
            consequences,
            json.dumps(payload or {}),
            time.time(),
        ),
    )
    publish(
        "approval.requested",
        source=requester,
        severity="warn",
        approval=aid,
        task=task_id,
        action=action,
        category=category,
    )
    return aid


def decide(aid, approve, decided_by="owner"):
    a = one("SELECT * FROM approvals WHERE id=?", (aid,))
    if not a:
        return {"ok": False, "error": "unknown approval"}
    if a["status"] != "pending":
        return {"ok": False, "error": f"already {a['status']}"}
    # an agent can never approve its own sensitive action; only the human principal (UI/voice) may decide
    if decided_by not in ("owner", "owner (phone)", "owner (via titan)") or decided_by == a["requester"]:
        publish("approval.denied_self_approval", severity="error", approval=aid, by=decided_by)
        return {"ok": False, "error": "agents cannot approve actions"}
    run(
        "UPDATE approvals SET status=?, decided_at=?, decided_by=? WHERE id=?",
        ("approved" if approve else "rejected", time.time(), decided_by, aid),
    )
    publish("approval.granted" if approve else "approval.rejected", approval=aid, task=a["task_id"])
    payload = json.loads(a["payload"] or "{}")
    if a["task_id"]:
        if approve:
            run("UPDATE tasks SET status='queued' WHERE id=? AND status='awaiting_approval'", (a["task_id"],))
            threading.Thread(target=execute, args=(a["task_id"],), daemon=True).start()
        else:
            run(
                "UPDATE tasks SET status='failed', error='rejected by the owner', completed=? WHERE id=?",
                (time.time(), a["task_id"]),
            )
            publish("task.failed", task=a["task_id"], error="approval rejected")
    elif approve and payload.get("op") in ("workflow_disable", "workflow_enable", "workflow_repoint"):
        op = payload["op"]
        r = (
            adapters.workflow_repoint(payload["label"], payload["old"], payload["new"])
            if op == "workflow_repoint"
            else adapters.workflow_disable(payload["label"], enable=(op == "workflow_enable"))
        )
        publish(
            f"workflow.{op.split('_')[1]}d" if r["ok"] else "workflow.change_failed",
            source=payload["label"],
            severity="info" if r["ok"] else "error",
            error=r.get("error"),
        )
    elif approve and payload.get("op") == "tool_exec":
        from . import tools

        r = tools.execute_approved(payload, aid)
        from . import api as _api

        _api.chat_add("titan", ("Done: " + str(r["result"])) if r["ok"] else ("That failed: " + r["error"]), "tool")

        publish(
            "tool.result",
            source=payload.get("tool"),
            severity="info" if r["ok"] else "error",
            approval=aid,
            summary=(str(r.get("result") or r.get("error")))[:200],
        )
    elif approve and payload.get("op") == "workflow_run":
        r = adapters.workflow_run(payload["label"])
        publish("workflow.started" if r["ok"] else "workflow.failed", source=payload["label"], error=r.get("error"))
    return {"ok": True}


# ---------------------------------------------------------------- tasks
AGENTS_DISPATCHABLE = {
    "titan-worker": {
        "id": "titan-worker",
        "name": "Titan worker",
        "description": "Titan-managed worker: routes each task to a local model or Claude, with timeouts and an approval gate.",
        "category": "managed worker",
        "environment": "titan (subprocess / LM Studio API)",
        "capabilities": ["research", "summarize", "write briefs", "web search (Claude route)"],
        "controls": ["start", "stop", "assign"],
        "source": "titan",
    },
}


def create_task(title, description="", origin="user", category="research", priority="normal", workflow=None):
    tid = new_id("tsk")
    level = level_for(category)
    status = "queued"
    if level >= 4:
        status = "failed"
    elif level == 3:
        status = "awaiting_approval"
    run(
        """INSERT INTO tasks(id,title,description,origin,agent,priority,status,created,workflow,category,error)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            tid,
            title,
            description,
            origin,
            "titan-worker",
            priority,
            status,
            time.time(),
            workflow,
            category,
            "restricted operation: Titan may not execute this category" if level >= 4 else None,
        ),
    )
    publish("task.created", task=tid, title=title, origin=origin)
    if level >= 4:
        publish("task.failed", severity="warn", task=tid, error="restricted category", category=category)
    elif level == 3:
        request_approval(
            tid,
            "titan-worker",
            f"Run task: {title}",
            category,
            f"Category '{category}' requires approval under your permission settings.",
            context=description[:500],
            outcome="Titan worker will execute the task and store the output.",
            consequences=(
                "Gets a shell on this Mac: it can run commands as you and edit files in your worker folders. "
                "Read the task before you approve."
                if category == "automation"
                else "May modify files or contact external services depending on the task."
            ),
        )
    else:
        threading.Thread(target=execute, args=(tid,), daemon=True).start()
    return tid


def _finish(tid, status, output=None, error=None, model=None, reason=None):
    run(
        "UPDATE tasks SET status=?, completed=?, output=?, error=?, model=COALESCE(?,model), route_reason=COALESCE(?,route_reason) WHERE id=?",
        (status, time.time(), output, error, model, reason, tid),
    )
    publish("task.completed" if status == "completed" else f"task.{status}", task=tid, error=error)


def _local_generate(model, prompt, timeout):
    body = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": "You are a concise, accurate assistant. Plain text or short markdown."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.3,
            "max_tokens": 3000,
        }
    ).encode()
    req = urllib.request.Request(adapters.LMSTUDIO + "/v1/chat/completions", body, {"Content-Type": "application/json"})
    d = json.load(urllib.request.urlopen(req, timeout=timeout))
    text = (d["choices"][0]["message"].get("content") or "").strip()
    if not text:  # reasoning models can spend the whole budget thinking; treat as a failure so the router falls back
        raise RuntimeError("local model returned no answer (token budget spent on reasoning)")
    return text, d.get("usage", {}).get("total_tokens")


AUTOMATION_RULES = (
    "You are Titan's operator, working on the owner's Mac inside the folders you were given. You may run shell commands, edit and create files, "
    "edit crontab and launchd jobs, read logs and restart services to solve what was asked, and you should verify the fix actually works "
    "(run it, read the log again) before you say it is done. Do not post to Slack, ClickUp, email or any external channel, and do not "
    "delete data you did not create. Finish with: what was wrong, what you changed (file paths), and how you verified it.\n\n"
)
# Bash patterns an operator task may never run, even though it has a shell
AUTOMATION_DENY = (
    "Bash(sudo:*),Bash(rm -rf /:*),Bash(rm -rf ~:*),Bash(git push:*),Bash(git reset --hard:*),Bash(security:*)"
)
SECRET_ENV = ("SLACK", "CLICKUP", "TOKEN", "SECRET", "PASSWORD", "API_KEY")
# ...except the worker's own model credentials: without them a CLI signed in with an API key could not run at all.
MODEL_ENV = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")


def worker_env():
    """Environment for a worker CLI: chat/ticket tokens removed, so an operator can fix things but cannot post as you."""
    env = dict(os.environ, CLAUDE_CODE_DISABLE_CLAUDE_MDS="1", CLAUDE_CODE_DISABLE_AUTO_MEMORY="1")
    return {k: v for k, v in env.items() if k in MODEL_ENV or not any(x in k.upper() for x in SECRET_ENV)}


def _claude_generate(tid, prompt, can_write, timeout, full=False):
    BRIEFS.mkdir(parents=True, exist_ok=True)
    for d in WORKER_DIRS:
        Path(d).mkdir(parents=True, exist_ok=True)
    if full:
        prompt = AUTOMATION_RULES + prompt
        allowed, denied = "WebSearch,WebFetch,Read,Write,Edit,Bash,Glob,Grep", AUTOMATION_DENY
    else:
        allowed = "WebSearch,WebFetch,Read" + (",Write" if can_write else "")
        denied = "Bash,Edit" + ("" if can_write else ",Write")
    cmd = [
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
        "--output-format",
        "text",
        "--allowedTools",
        allowed,
        "--disallowedTools",
        denied + "," + config.SECRET_DENY_RULES,
        "--permission-mode",
        "acceptEdits" if can_write else "default",
    ]
    for d in WORKER_DIRS:
        cmd += ["--add-dir", d]
    env = worker_env()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=str(BRIEFS), env=env)
    RUNNING[tid]["proc"] = p
    timer = threading.Timer(timeout, p.kill)
    timer.start()
    try:
        out, err = p.communicate()
    finally:
        timer.cancel()
    if RUNNING[tid]["cancel"]:
        raise RuntimeError("cancelled")
    if p.returncode != 0:
        raise RuntimeError((err or out or f"exit {p.returncode}").strip()[:300])
    return out.strip()


def _openai_generate(tid, prompt, can_write, timeout):
    """OpenAI via the Codex CLI, using the logged-in ChatGPT plan. Sandboxed to briefs/; read-only unless the task may write."""
    BRIEFS.mkdir(exist_ok=True)
    out_file = BRIEFS / f".codex-{tid}.out"
    cmd = [
        "codex",
        "exec",
        "--skip-git-repo-check",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
        "-s",
        "workspace-write" if can_write else "read-only",
        *(["-m", OPENAI_MODEL] if OPENAI_MODEL else []),
        "-c",
        f"model_reasoning_effort={OPENAI_EFFORT}",
        "-c",
        "web_search=live",
        "-o",
        str(out_file),
    ]
    for d in WORKER_DIRS:
        cmd += ["--add-dir", d]
    cmd.append(prompt)
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, cwd=str(BRIEFS))
    RUNNING[tid]["proc"] = p
    timer = threading.Timer(timeout, p.kill)
    timer.start()
    try:
        _, err = p.communicate()
    finally:
        timer.cancel()
    try:
        out = out_file.read_text().strip() if out_file.exists() else ""
    finally:
        out_file.unlink(missing_ok=True)
    if RUNNING[tid]["cancel"]:
        raise RuntimeError("cancelled")
    if p.returncode != 0 or not out:
        raise RuntimeError((err or f"exit {p.returncode}").strip()[-300:])
    return out


def execute(tid):
    t = one("SELECT * FROM tasks WHERE id=?", (tid,))
    if not t or t["status"] not in ("queued", "failed"):
        return
    limits = setting("limits")
    if limits.get("paused"):  # worker paused: leave the task queued; resume() starts it
        return
    if t["attempts"] >= limits["max_attempts"]:
        return _finish(tid, "failed", error=f"retry limit reached ({limits['max_attempts']} attempts)")
    RUNNING[tid] = {"proc": None, "cancel": False}
    run("UPDATE tasks SET status='running', started=?, attempts=attempts+1, error=NULL WHERE id=?", (time.time(), tid))
    publish("task.started", task=tid, agent=t["agent"])
    prompt = t["title"] + ("\n\n" + t["description"] if t["description"] else "")
    full = t["category"] == "automation"
    can_write = full or t["category"] in ("file_write_briefs",) or (t["category"] == "file_modification")
    timeout = max(limits["task_timeout_s"], 900) if full else limits["task_timeout_s"]
    try:
        r = route(prompt, needs_write=can_write)
        if not r["provider"]:
            return _finish(tid, "failed", error="no model available: " + r["reason"], reason=r["reason"])
        run("UPDATE tasks SET model=?, route_reason=? WHERE id=?", (f"{r['provider']}:{r['model']}", r["reason"], tid))
        t0, fallback = time.time(), None
        try:
            if r["provider"] == "local":
                out, tokens = _local_generate(r["model"], prompt, timeout)
            elif r["provider"] == "openai":
                out, tokens = _openai_generate(tid, prompt, can_write, timeout), None
            else:
                out, tokens = _claude_generate(tid, prompt, can_write, timeout, full), None
            _log_route(tid, prompt, f"{r['provider']}:{r['model']}", r["reason"], None, "ok", time.time() - t0, tokens)
        except Exception as exc:
            if RUNNING[tid]["cancel"]:
                raise
            if r["provider"] == "local" and setting("router")["allow_cloud"]:  # one fallback, never a loop
                fallback = f"local failed ({str(exc)[:120]}); fell back to claude"
                publish("model.fallback", task=tid, reason=fallback, severity="warn")
                out, tokens = _claude_generate(tid, prompt, can_write, timeout, full), None
                _log_route(tid, prompt, f"claude:{CLAUDE_MODEL}", r["reason"], fallback, "ok", time.time() - t0)
                run("UPDATE tasks SET model=? WHERE id=?", (f"claude:{CLAUDE_MODEL}", tid))
            else:
                _log_route(
                    tid,
                    prompt,
                    f"{r['provider']}:{r['model']}",
                    r["reason"],
                    None,
                    f"error: {str(exc)[:100]}",
                    time.time() - t0,
                )
                raise
        _finish(tid, "completed", output=out)
    except Exception as exc:
        cancelled = RUNNING.get(tid, {}).get("cancel")
        _finish(tid, "cancelled" if cancelled else "failed", error=None if cancelled else str(exc)[:400])
    finally:
        RUNNING.pop(tid, None)


def cancel_task(tid):
    t = one("SELECT * FROM tasks WHERE id=?", (tid,))
    if not t:
        return {"ok": False, "error": "unknown task"}
    if t["status"] in ("queued", "awaiting_approval"):
        run("UPDATE tasks SET status='cancelled', completed=? WHERE id=?", (time.time(), tid))
        run(
            "UPDATE approvals SET status='rejected', decided_at=?, decided_by='system' WHERE task_id=? AND status='pending'",
            (time.time(), tid),
        )
        publish("task.cancelled", task=tid)
        return {"ok": True}
    r = RUNNING.get(tid)  # only processes Titan itself started can be stopped
    if t["status"] == "running" and r:
        r["cancel"] = True
        if r.get("proc") and r["proc"].poll() is None:
            r["proc"].kill()
        return {"ok": True, "note": "stop requested"}
    return {"ok": False, "error": f"cannot cancel a {t['status']} task"}


def retry_task(tid):
    t = one("SELECT * FROM tasks WHERE id=?", (tid,))
    if not t or t["status"] not in ("failed", "cancelled"):
        return {"ok": False, "error": "only failed or cancelled tasks can be retried"}
    if t["attempts"] >= setting("limits")["max_attempts"]:
        return {"ok": False, "error": "retry limit reached"}
    run("UPDATE tasks SET status='queued' WHERE id=?", (tid,))
    threading.Thread(target=execute, args=(tid,), daemon=True).start()
    return {"ok": True}


def recover_after_restart():
    """Tasks that were running when the server died did not finish: say so, never pretend."""
    n = run(
        "UPDATE tasks SET status='failed', error='interrupted by a server restart', completed=? WHERE status='running'",
        (time.time(),),
    ).rowcount
    if n:
        publish("system.warning", severity="warn", message=f"{n} task(s) interrupted by a restart")


def pause_worker(paused):
    from .core import set_setting

    set_setting("limits", {"paused": bool(paused)})
    publish("agent.paused" if paused else "agent.resumed", source="titan-worker")
    if not paused:
        for t in rows("SELECT id FROM tasks WHERE status='queued' ORDER BY created"):
            threading.Thread(target=execute, args=(t["id"],), daemon=True).start()


def delete_task(tid):
    t = one("SELECT status FROM tasks WHERE id=?", (tid,))
    if not t:
        return {"ok": False, "error": "unknown task"}
    if t["status"] == "running":
        return {"ok": False, "error": "stop the task first"}
    run("DELETE FROM tasks WHERE id=?", (tid,))
    run("DELETE FROM approvals WHERE task_id=? AND status='pending'", (tid,))
    publish("task.deleted", task=tid)
    return {"ok": True}


ACTION_WORDS = (
    "fix",
    "solve",
    "edit",
    "change",
    "update",
    "schedule",
    "cron",
    "crontab",
    "launchd",
    "restart",
    "debug",
    "why is",
    "why isn",
    "not running",
    "crash",
    "broken",
    "install",
    "run the",
    "repair",
    "set up",
    "configure",
)


def infer_category(text):
    """Requests that ask Titan to *do* something on this Mac become operator tasks; the rest stay read-only research."""
    t = text.lower()
    return "automation" if any(w in t for w in ACTION_WORDS) else "research"
