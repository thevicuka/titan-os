"""Adapters: a common shape over each source. Unsupported ops report capabilities, never pretend."""

import json
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import time
import urllib.request
from pathlib import Path

AO_DB = Path.home() / ".ao/data/ao.db"
LAUNCH_DIR = Path.home() / "Library/LaunchAgents"
from titan import config as _cfg

LMSTUDIO = _cfg.LMSTUDIO_URL
LMS = shutil.which("lms") or str(Path.home() / ".lmstudio/bin/lms")
SKIP_LABELS = ("com.apple", "com.google", "us.zoom", "com.adobe", "com.figma", "com.docker")


def _sh(cmd, timeout=8):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def _get(url, timeout=3):
    return json.load(urllib.request.urlopen(url, timeout=timeout))


# ---------------------------------------------------------------- agents
STATUS_MAP = {
    "active": "running",
    "idle": "idle",
    "waiting_input": "awaiting_input",
    "blocked": "failed",
    "exited": "completed",
}


def _ao():
    con = sqlite3.connect(f"file:{AO_DB}?mode=ro", uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    return con


def _age_h(ts):
    import datetime

    try:
        d = datetime.datetime.fromisoformat(
            str(ts).replace(" UTC", "").replace(" +0000", "+00:00").replace("Z", "+00:00")
        )
        if d.tzinfo is None:
            d = d.replace(tzinfo=datetime.timezone.utc)
        return (datetime.datetime.now(datetime.timezone.utc) - d).total_seconds() / 3600
    except Exception:
        try:
            return (time.time() - float(ts) / (1000 if float(ts) > 1e11 else 1)) / 3600
        except Exception:
            return 0


def ao_agents():
    """One agent per harness (claude-code, codex, ...); sessions are its executions. Observe-only."""
    if not AO_DB.exists():
        return {"ok": False, "error": "ao database not found", "agents": []}
    try:
        con = _ao()
        sess = con.execute("""SELECT id, display_name, harness, activity_state, branch, prompt, latest_assistant_update,
                updated_at, is_terminated, model FROM sessions ORDER BY updated_at DESC LIMIT 400""").fetchall()
        cat = {
            r["agent_id"]: r["refresh_state"]
            for r in con.execute("SELECT agent_id, refresh_state FROM agent_model_catalog")
        }
        con.close()
    except Exception as exc:
        return {"ok": False, "error": f"ao database unreadable: {exc}", "agents": []}
    by = {}
    for s in sess:
        by.setdefault(s["harness"] or "unknown", []).append(s)
    for h in cat:
        by.setdefault(h, [])
    out = []
    for h, ss in by.items():
        live = [s for s in ss if not s["is_terminated"]]
        # an "active" session nobody has touched for a day is a stale record, not running work
        fresh = [s for s in live if _age_h(s["updated_at"]) < 24]
        states = [STATUS_MAP.get(s["activity_state"], s["activity_state"]) for s in fresh]
        if cat.get(h) == "error" and not live:
            status = "offline"
        elif "running" in states:
            status = "running"
        elif "awaiting_input" in states:
            status = "awaiting_input"
        elif "failed" in states:
            status = "failed"
        else:
            status = "idle"
        out.append(
            {
                "id": f"ao:{h}",
                "name": h,
                "description": f"{h} sessions managed by Agent Orchestrator (ao)",
                "category": "coding agent",
                "environment": "ao session",
                "source": "ao",
                "model": next((s["model"] for s in ss if s["model"]), None),
                "capabilities": ["observe"],
                "status": status,
                "health": "error: model catalog failed to refresh" if cat.get(h) == "error" else "ok",
                "last_execution": ss[0]["updated_at"] if ss else None,
                "stats": {
                    "open": len(live),
                    "stale_open": len(live) - len(fresh),
                    "total": len(ss),
                    "completed": sum(1 for s in ss if s["is_terminated"]),
                },
                "controls": [],
                "executions": [
                    {
                        "id": s["id"],
                        "title": s["display_name"] or s["id"],
                        "status": STATUS_MAP.get(s["activity_state"], s["activity_state"]),
                        "terminated": bool(s["is_terminated"]),
                        "branch": s["branch"],
                        "model": s["model"],
                        "updated_at": s["updated_at"],
                        "task": (s["prompt"] or "")[:300],
                        "update": (s["latest_assistant_update"] or "")[:600],
                    }
                    for s in ss[:40]
                ],
            }
        )
    return {"ok": True, "agents": sorted(out, key=lambda a: (a["status"] != "running", -a["stats"]["open"]))}


def _launchctl_table():
    t = {}
    for line in _sh(["launchctl", "list"]).splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) == 3:
            t[parts[2]] = (None if parts[0] == "-" else int(parts[0]), int(parts[1]))
    return t


def _schedule(d):
    sci = d.get("StartCalendarInterval")
    if sci:
        items = sci if isinstance(sci, list) else [sci]

        def fmt(x):
            return " ".join(f"{k}={v}" for k, v in x.items())

        return "calendar: " + "; ".join(fmt(x) for x in items[:3]) + (" …" if len(items) > 3 else "")
    if d.get("StartInterval"):
        return f"every {d['StartInterval']}s"
    if d.get("KeepAlive"):
        return "always on (KeepAlive)"
    if d.get("RunAtLoad"):
        return "at login"
    return "manual / on demand"


PROTECTED = ("Documents", "Desktop", "Downloads")


def diagnose(d, label, status, code):
    """Why is this job failing, who can fix it, and how. Evidence comes from the plist, the filesystem and the job's own log."""
    if status != "failed":
        return None
    args = [a for a in (d.get("ProgramArguments") or []) if isinstance(a, str)]
    paths = [a for a in args if a.startswith("/")]
    wd = d.get("WorkingDirectory")
    log = ""
    for k in ("StandardErrorPath", "StandardOutPath"):
        lp = d.get(k)
        if lp and Path(lp).exists():
            try:
                log += Path(lp).read_text(errors="replace")[-3000:]
            except Exception:
                pass
    missing = [
        a
        for a in paths
        if not Path(a).exists()
        and (Path(a).suffix or "/bin/" not in a)
        and not a.startswith(("/usr/bin", "/bin", "/opt/homebrew/bin"))
    ]
    if missing:
        base = Path(missing[0]).name
        alt = None
        # optional: look for the moved script under TITAN_SCRIPTS_ROOT (the folder your automation scripts live in)
        root = _cfg.path_env("TITAN_SCRIPTS_ROOT")
        if root and root.exists():
            old_parts = (
                set(Path(missing[0]).parts[:-1])
                - set(Path.home().parts)
                - {"Documents", "stack", "skills", "scripts", "/"}
            )
            best = 0
            for hit in root.rglob(
                base
            ):  # a same-named file elsewhere is NOT enough: it must share the skill/project folder name
                shared = len(old_parts & set(hit.parts[:-1]))
                if shared > best:
                    best, alt = shared, str(hit)
        return {
            "cause": "script_missing",
            "title": "Script not found",
            "owner": "you",
            "detail": f"{missing[0]} does not exist"
            + (f". A file with that name exists at {alt}: the job probably points at an old location." if alt else "."),
            "fix": "Point the job at the new path (Titan can do this with your approval)"
            if alt
            else "Restore the file or retire the job",
            "alt_path": alt,
            "old_path": missing[0],
        }
    if (
        "Operation not permitted" in log
        or code == 78
        and any(f"/{x}/" in " ".join(paths + [wd or ""]) for x in PROTECTED)
    ):
        return {
            "cause": "macos_privacy",
            "title": "Blocked by macOS privacy (TCC)",
            "owner": "you",
            "detail": "launchd cannot read files under ~/Documents, ~/Desktop or ~/Downloads unless the interpreter has Full Disk Access.",
            "fix": "System Settings → Privacy & Security → Full Disk Access: add /bin/bash and python3 (or move the scripts out of Documents). Only you can change this setting.",
        }
    if "ClickUp" in log and ("401" in log or "404" in log or "not authorized" in log.lower()):
        return {
            "cause": "clickup_auth",
            "title": "ClickUp credentials rejected",
            "owner": "you",
            "detail": "The job's ClickUp API calls return 401/404 (workspace not authorized or token expired).",
            "fix": "Refresh the ClickUp token in the job's .env, then run it once",
        }
    if code == 127:
        return {
            "cause": "command_not_found",
            "title": "Command not found",
            "owner": "you",
            "detail": (log.strip().splitlines() or ["exit 127"])[-1][:200],
            "fix": "Fix the path or PATH in the plist",
        }
    if "Required gap" in log or "could not be resolved" in log:
        return {
            "cause": "check_failed",
            "title": "The check itself reports gaps",
            "owner": "you",
            "detail": (log.strip().splitlines() or [""])[-1][:200],
            "fix": "Open the report it prints and resolve the listed gaps",
        }
    return {
        "cause": "unknown",
        "title": f"Exited with status {code}",
        "owner": "you",
        "detail": (log.strip().splitlines() or ["no log output"])[-1][:200],
        "fix": "Read the log; Titan can summarize it for you",
    }


def _when(t):
    return time.strftime("%a %d %b %H:%M", time.localtime(t)) if t else None


def _tail(path, n=3):
    try:
        return [ln for ln in Path(path).read_text(errors="replace").splitlines() if ln.strip()][-n:]
    except Exception:
        return []


CRON_LINE = re.compile(r"^(#\s*)?((?:[\d*/,\-]+\s+){4}[\d*/,\-]+)\s+(\S.*)$")


def _cron_jobs():
    """Entries from the user's crontab. Active lines run on schedule. Commented-out lines that still look like cron entries are
    listed as paused, because Titan should know they exist (and that they are off). The nearest '# ── Title' comment names a job."""
    text = _sh(["crontab", "-l"], timeout=5)
    out, title, n = [], "", 0
    for raw in text.splitlines():
        line = raw.strip()
        m = re.match(r"^#\s*──\s*(.+)$", line)
        if m:
            title = m.group(1).strip()
            continue
        m = CRON_LINE.match(line)
        if not m:
            continue
        n += 1
        paused, expr, cmd = bool(m.group(1)), m.group(2).strip(), m.group(3).strip()
        script = re.search(r"([\w.\-]+\.(?:py|sh|js))\b", cmd)
        sname = script.group(1) if script else cmd.split()[0]
        cwd = re.search(r"cd\s+\"?([^\"&;]+?)\"?\s*&&", cmd)
        base = Path(cwd.group(1)).expanduser() if cwd else None
        logm = re.search(r">>\s*(\S+)", cmd)
        log = None
        if logm:
            lp = Path(logm.group(1)).expanduser()
            log = str(lp if lp.is_absolute() or not base else base / lp)
        last = Path(log).stat().st_mtime if log and Path(log).exists() else None
        short, _, when = title.partition(" — ")  # "Weekly digest — every Monday at 09:00" -> name / schedule text
        name = f"{short} ({sname})" if short else sname
        out.append(
            {
                "id": f"cron:{n}:{sname}",
                "name": name,
                "source": "cron",
                "command": cmd,
                "cwd": str(base) if base else None,
                "description": cmd[:200],
                "trigger": "schedule",
                "schedule": (when + "; " if when else "")
                + f"cron '{expr}'"
                + (" (PAUSED: commented out in crontab)" if paused else ""),
                "status": "paused" if paused else "scheduled",
                "pid": None,
                "last_exit": None,
                "error": None,
                "diagnosis": None,
                "last_run": last,
                "last_run_txt": _when(last),
                "last_output": _tail(log) if log else [],
                "plist": None,
                "stdout": log,
                "stderr": log,
                "controls": [] if paused else ["run"],
            }
        )
    return out


def _project_jobs(registered_text):
    """Automations that live inside a project (see the jobs setting). They may or may not be registered with launchd or
    cron, so Titan reports what is true: where the job is, when it last ran, and whether anything schedules it right now."""
    from titan.core import setting

    out = []
    for proj in setting("jobs").get("projects", []):
        root = Path(proj.get("dir", "")).expanduser()
        if not root.exists():
            continue
        for j in proj.get("jobs", []):
            script = (j.get("command") or "").split()[0] if j.get("command") else ""
            logs = sorted(
                root.glob(j.get("logs", "automation/logs/*.log")), key=lambda p: p.stat().st_mtime, reverse=True
            )
            latest = logs[0] if logs else None
            last = latest.stat().st_mtime if latest else None
            registered = bool(script) and (Path(script).name in registered_text)
            note = (
                ""
                if registered
                else "Not registered with launchd or cron right now, so nothing runs it on a schedule; it only runs when started by hand."
                + (f" Intended schedule: {j.get('schedule')}." if j.get("schedule") else "")
            )
            out.append(
                {
                    "id": f"proj:{j['id']}",
                    "name": f"{proj.get('name', root.name)} · {j.get('name', j['id'])}",
                    "source": "project",
                    "command": j.get("command"),
                    "cwd": str(root),
                    "description": f"{root}/{j.get('command', '')}"[:200],
                    "trigger": "schedule" if registered else "manual",
                    "schedule": j.get("schedule") or "unknown",
                    "status": "scheduled" if registered else "manual",
                    "pid": None,
                    "last_exit": None,
                    "error": None,
                    "diagnosis": None,
                    "last_run": last,
                    "last_run_txt": _when(last),
                    "last_output": _tail(latest) if latest else [],
                    "note": note,
                    "plist": None,
                    "stdout": str(latest) if latest else None,
                    "stderr": str(latest) if latest else None,
                    "controls": ["run"] if script else [],
                    "undo_files": j.get("undo_files", []),
                }
            )
    return out


def workflows():
    """Everything that runs on a schedule or is meant to: launchd agents, crontab entries (active and paused), and the
    automations inside configured projects (the jobs setting)."""
    base = _launchd_workflows()
    cron = _cron_jobs()
    seen = " ".join(w["description"] for w in base + cron)
    return base + cron + _project_jobs(seen)


def _launchd_workflows():
    """launchd agents in ~/Library/LaunchAgents (excluding vendor updaters)."""
    table = _launchctl_table()
    out = []
    for f in sorted(LAUNCH_DIR.glob("*.plist")):
        try:
            d = plistlib.loads(f.read_bytes())
        except Exception:
            continue
        label = d.get("Label", f.stem)
        if label.startswith(SKIP_LABELS):
            continue
        loaded = label in table
        pid, code = table.get(label, (None, None))
        if not loaded:
            status = "offline"
        elif pid:
            status = "running"
        elif code not in (0, None):
            status = "failed"
        else:
            status = "idle"
        prog = d.get("ProgramArguments") or [d.get("Program", "")]
        out.append(
            {
                "id": label,
                "name": label,
                "description": " ".join(prog)[:200],
                "trigger": "schedule"
                if (d.get("StartCalendarInterval") or d.get("StartInterval"))
                else ("service" if d.get("KeepAlive") else "login/manual"),
                "schedule": _schedule(d),
                "status": status,
                "pid": pid,
                "last_exit": code if loaded else None,
                "error": (
                    f"last exit status {code}"
                    + (" (config error: often a blocked log path or missing PATH)" if code == 78 else "")
                )
                if status == "failed"
                else None,
                "diagnosis": diagnose(d, label, status, code),
                "plist": str(f),
                "stdout": d.get("StandardOutPath"),
                "stderr": d.get("StandardErrorPath"),
                "controls": ["run", "disable"],
            }
        )
    return out


def workflow_logs(label, n=60):
    for w in workflows():
        if w["id"] == label:
            for key in ("stderr", "stdout"):
                p = w.get(key)
                if p and Path(p).exists():
                    try:
                        return {"path": p, "lines": Path(p).read_text(errors="replace").splitlines()[-n:]}
                    except Exception as exc:
                        return {"path": p, "lines": [], "error": str(exc)}
            return {"lines": [], "error": "no readable log file configured for this job"}
    return {"lines": [], "error": "unknown workflow"}


def _snapshot(w, run_id):
    """Copy the files this job is known to change, so undo can put them back exactly as they were."""
    files = w.get("undo_files") or []
    if not files or not w.get("cwd"):
        return None
    dest = _cfg.DATA_DIR / "undo" / run_id
    saved = {}
    for rel in files:
        src = Path(w["cwd"]) / rel
        saved[rel] = src.exists()
        if src.exists():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest / rel)
    return json.dumps({"dir": str(dest), "root": w["cwd"], "files": saved})


def workflow_run(label, actor="approval", asked=""):
    """Start a job NOW and write it to the activity log (job_runs + tool_calls). Whoever calls this has already checked that
    the owner asked for it (or approved it). Files the job is known to change are snapshotted first so job_undo can restore them."""
    from titan import core

    w = next((x for x in workflows() if x["id"] == label), None)
    if not w:
        return {"ok": False, "error": "unknown job"}
    run_id, pid, log, err = core.new_id("run"), None, None, None
    snap = _snapshot(w, run_id)
    if label.startswith(("cron:", "proj:")):  # not launchd: start the command itself
        if not w.get("command"):
            return {"ok": False, "error": "no command to run"}
        cwd = w.get("cwd") or str(Path.home())
        logdir = Path(cwd) / "automation" / "logs" if label.startswith("proj:") else _cfg.LOG_DIR
        logdir.mkdir(parents=True, exist_ok=True)
        log = str(logdir / f"titan-run-{label.split(':', 1)[1].split(':')[0]}-{time.strftime('%Y%m%d-%H%M')}.log")
        try:
            with open(log, "ab") as fh:
                pid = subprocess.Popen(
                    ["/bin/zsh", "-lc", w["command"]],
                    cwd=cwd,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                ).pid  # own process group, so undo can stop all of it
        except Exception as exc:
            err = str(exc)[:300]
    else:
        r = subprocess.run(
            ["launchctl", "kickstart", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True, timeout=10
        )
        err = None if r.returncode == 0 else ((r.stderr or r.stdout).strip()[:300] or "launchctl failed")
        log = w.get("stdout")
    status = "failed_to_start" if err else "started"
    core.run(
        "INSERT INTO job_runs(id,ts,job,name,actor,asked,pid,log,snapshot,status,note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            run_id,
            time.time(),
            label,
            w.get("name") or label,
            actor,
            (asked or "")[:300],
            pid,
            log,
            snap,
            status,
            w.get("command") or "",
        ),
    )
    core.run(
        "INSERT INTO tool_calls(ts,tool,args,source,status,result) VALUES(?,?,?,?,?,?)",
        (
            time.time(),
            "run_job",
            json.dumps({"job": label, "run": run_id}),
            actor,
            status,
            (err or f"log: {log}")[:500],
        ),
    )
    core.publish(
        "job.started" if not err else "job.start_failed",
        source=actor,
        severity="info" if not err else "warn",
        job=label,
        run=run_id,
    )
    return {
        "ok": not err,
        "error": err,
        "run_id": run_id,
        "log": log,
        "name": w.get("name") or label,
        "undo": "say 'undo that'"
        + (
            " (stops it and restores " + ", ".join(w["undo_files"]) + ")"
            if w.get("undo_files")
            else " (stops it if it is still running)"
        ),
    }


def job_runs_recent(n=10):
    from titan import core

    return core.rows(
        "SELECT id, ts, job, name, actor, asked, status, log, undone FROM job_runs ORDER BY ts DESC LIMIT ?", (n,)
    )


def job_undo(run_id=None):
    """Undo a job run: stop it if it is still running and put back the files it was known to change.
    What it already sent outside (a Slack post, an email) cannot be recalled, and the answer says so."""
    import signal

    from titan import core

    r = (
        core.one("SELECT * FROM job_runs WHERE id=?", (run_id,))
        if run_id
        else core.one("SELECT * FROM job_runs WHERE undone IS NULL AND status='started' ORDER BY ts DESC LIMIT 1")
    )
    if not r:
        return {"ok": False, "error": "nothing to undo" if not run_id else f"no job run {run_id}"}
    if r["undone"]:
        return {"ok": False, "error": "that run was already undone"}
    did = []
    pid = r["pid"]
    if pid and time.time() - r["ts"] < 6 * 3600:
        started = _sh(["ps", "-o", "lstart=", "-p", str(pid)]).strip()
        try:  # same process, not a recycled pid: it must have started when we started the job
            same = bool(started) and abs(time.mktime(time.strptime(started, "%a %b %d %H:%M:%S %Y")) - r["ts"]) < 15
        except ValueError:
            same = False
        if same:
            try:
                os.killpg(pid, signal.SIGTERM)
                did.append("stopped the running job")
            except Exception as exc:
                did.append(f"could not stop it: {exc}")
        else:
            did.append("the job had already finished")
    elif r["job"] and not r["job"].startswith(("cron:", "proj:")):
        _sh(["launchctl", "kill", "SIGTERM", f"gui/{os.getuid()}/{r['job']}"])
        did.append("asked launchd to stop it")
    snap = json.loads(r["snapshot"] or "null")
    if snap:
        for rel, existed in snap["files"].items():
            tgt, src = Path(snap["root"]) / rel, Path(snap["dir"]) / rel
            try:
                if existed and src.exists():
                    shutil.copy2(src, tgt)
                    did.append(f"restored {rel}")
                elif not existed and tgt.exists():
                    tgt.unlink()
                    did.append(f"removed {rel} (it did not exist before the run)")
            except Exception as exc:
                did.append(f"could not restore {rel}: {exc}")
    core.run("UPDATE job_runs SET undone=?, status='undone' WHERE id=?", (time.time(), r["id"]))
    core.run(
        "INSERT INTO tool_calls(ts,tool,args,source,status,result) VALUES(?,?,?,?,?,?)",
        (time.time(), "undo_job", json.dumps({"run": r["id"]}), "owner", "ok", "; ".join(did)[:500]),
    )
    core.publish("job.undone", source="owner", severity="info", job=r["job"], run=r["id"])
    return {
        "ok": True,
        "run_id": r["id"],
        "name": r["name"],
        "did": did or ["nothing needed undoing"],
        "cannot_undo": "Anything the job already sent outside, like a Slack post or an email, cannot be recalled.",
    }


# ---------------------------------------------------------------- models
def lmstudio_models():
    try:
        d = _get(f"{LMSTUDIO}/api/v0/models")["data"]
    except Exception as exc:
        return {"ok": False, "error": f"LM Studio not reachable at {LMSTUDIO}: {exc}", "models": []}
    ms = [
        {
            "id": m["id"],
            "provider": "lmstudio",
            "family": m.get("arch"),
            "type": m.get("type"),
            "quantization": m.get("quantization"),
            "state": m.get("state"),
            "context_max": m.get("max_context_length"),
            "context_loaded": m.get("loaded_context_length"),
            "publisher": m.get("publisher"),
        }
        for m in d
    ]
    return {"ok": True, "models": ms}


def lmstudio_ps():
    """Loaded-model memory/size if the lms CLI reports it."""
    out = _sh([LMS, "ps", "--json"], timeout=8)
    try:
        return json.loads(out)
    except Exception:
        return []


def lmstudio_control(action, model):
    if action not in ("load", "unload"):
        return {"ok": False, "error": "unsupported"}
    if model not in {m["id"] for m in lmstudio_models().get("models", [])}:
        return {"ok": False, "error": "unknown model"}
    cmd = [LMS, action, model, "-y"] if action == "load" else [LMS, "unload", model]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    return {"ok": r.returncode == 0, "error": (r.stderr or "").strip()[-300:] or None}


def codex_models():
    """User-selectable models from Codex's own catalog (written by the CLI itself)."""
    try:
        d = json.loads((Path.home() / ".codex/models_cache.json").read_text())
        return [m["slug"] for m in d.get("models", []) if m.get("visibility") == "list"]
    except Exception:
        return []


def cloud_providers():
    claude = shutil.which("claude")
    codex = shutil.which("codex")
    out = [
        {
            "id": "claude",
            "name": "Anthropic Claude",
            "configured": bool(claude),
            "connection": "Claude Code CLI (logged-in subscription)" if claude else "claude CLI not installed",
            "api_key": "ANTHROPIC_API_KEY set"
            if os.environ.get("ANTHROPIC_API_KEY")
            else "no API key (CLI login in use)",
            "models": ["claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"] if claude else [],
            "usage": "not reported: subscription usage has no per-request billing API",
        },
        {
            "id": "openai",
            "name": "OpenAI (Codex)",
            "configured": bool(codex),
            "connection": "Codex CLI (logged-in ChatGPT plan)" if codex else "codex CLI not installed",
            "api_key": "OPENAI_API_KEY set" if os.environ.get("OPENAI_API_KEY") else "no API key (CLI login in use)",
            "models": codex_models() if codex else [],
            "usage": "not reported: ChatGPT plan usage has no per-request billing API",
        },
    ]
    return out


def test_provider(pid):
    t = time.time()
    if pid == "lmstudio":
        r = lmstudio_models()
        return {"ok": r["ok"], "latency": round(time.time() - t, 3), "error": r.get("error")}
    if pid == "claude":
        v = _sh(["claude", "--version"], 10).strip()
        return {
            "ok": bool(v),
            "latency": round(time.time() - t, 3),
            "detail": v or None,
            "error": None if v else "claude CLI not responding",
        }
    if pid == "openai":
        try:
            r = subprocess.run(["codex", "login", "status"], capture_output=True, text=True, timeout=10)
            v = (r.stdout + r.stderr).strip()
        except Exception:
            v = ""
        return {
            "ok": "logged in" in v.lower(),
            "latency": round(time.time() - t, 3),
            "detail": v or None,
            "error": None if "logged in" in v.lower() else (v or "codex CLI not responding / not logged in"),
        }
    return {"ok": False, "error": "provider not configured"}


# ---------------------------------------------------------------- system
def system_metrics():
    out = {}
    try:
        out["load"] = [round(x, 2) for x in os.getloadavg()]
        out["cpus"] = os.cpu_count()
    except Exception:
        pass
    vm = _sh(["vm_stat"])
    page = int(re.search(r"page size of (\d+)", vm).group(1)) if re.search(r"page size of (\d+)", vm) else 16384

    def pages(name):
        m = re.search(rf"{name}:\s+(\d+)", vm)
        return int(m.group(1)) * page if m else 0

    try:
        total = int(_sh(["sysctl", "-n", "hw.memsize"]).strip())
        used = total - pages("Pages free") - pages("Pages inactive") - pages("Pages speculative")
        out["mem"] = {
            "total_gb": round(total / 2**30, 1),
            "used_gb": round(used / 2**30, 1),
            "used_pct": round(100 * used / total),
        }
    except Exception:
        pass
    du = shutil.disk_usage("/")
    out["disk"] = {"total_gb": round(du.total / 2**30), "used_pct": round(100 * du.used / du.total)}
    b = _sh(["pmset", "-g", "batt"])
    m = re.search(r"(\d+)%;\s*([\w ]+);", b)
    if m:
        out["battery"] = {
            "pct": int(m.group(1)),
            "state": m.group(2).strip(),
            "power": "AC" if "AC Power" in b else "battery",
        }
    up = _sh(["sysctl", "-n", "kern.boottime"])
    m = re.search(r"sec = (\d+)", up)
    if m:
        out["uptime_h"] = round((time.time() - int(m.group(1))) / 3600, 1)
    return out


SERVICES = (
    [  # configured local services Titan should watch
        ("Titan server", f"http://127.0.0.1:{_cfg.PORT}/api/mode"),
        ("LM Studio", f"{LMSTUDIO}/api/v0/models"),
    ]
    + ([("Whiteboard", _cfg.BOARD_URL + "/")] if _cfg.BOARD_URL else [])
    + [
        # more local services to watch: TITAN_WATCH="Name=http://127.0.0.1:8765/,Other=http://..."
        tuple(x.split("=", 1))
        for x in _cfg.env("TITAN_WATCH").split(",")
        if "=" in x
    ]
)


def services():
    out = []
    for name, url in SERVICES:
        t = time.time()
        try:
            urllib.request.urlopen(url, timeout=1.5).read(64)
            out.append({"name": name, "url": url, "up": True, "ms": round((time.time() - t) * 1000)})
        except urllib.error.HTTPError:
            out.append({"name": name, "url": url, "up": True, "ms": round((time.time() - t) * 1000)})
        except Exception as exc:
            out.append({"name": name, "url": url, "up": False, "error": str(exc)[:80]})
    return out


def _label_target(label):
    return f"gui/{os.getuid()}/{label}"


def workflow_disable(label, enable=False):
    """Reversible: launchctl disable/enable + unload/load. The plist is left untouched."""
    uid = os.getuid()
    plist = LAUNCH_DIR / f"{label}.plist"
    if enable:
        r1 = subprocess.run(["launchctl", "enable", _label_target(label)], capture_output=True, text=True)
        r2 = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], capture_output=True, text=True)
        return {
            "ok": r1.returncode == 0
            and (r2.returncode == 0 or "already" in r2.stderr.lower() or "Input/output" in r2.stderr),
            "error": (r2.stderr or "").strip()[:200] or None,
        }
    r1 = subprocess.run(["launchctl", "disable", _label_target(label)], capture_output=True, text=True)
    subprocess.run(["launchctl", "bootout", _label_target(label)], capture_output=True, text=True)
    return {"ok": r1.returncode == 0, "error": r1.stderr.strip()[:200] or None}


def workflow_repoint(label, old, new):
    """Rewrite a stale script path in the plist (backup kept), then reload the job."""
    import shutil as _sh

    plist = LAUNCH_DIR / f"{label}.plist"
    if not plist.exists() or not Path(new).exists():
        return {"ok": False, "error": "plist or new path missing"}
    bak = _cfg.DATA_DIR / "plist-backups"
    bak.mkdir(parents=True, exist_ok=True)
    _sh.copy2(plist, bak / f"{label}.{int(time.time())}.plist")
    d = plistlib.loads(plist.read_bytes())
    old_dir, new_dir = str(Path(old).parent.parent), str(Path(new).parent.parent)
    d["ProgramArguments"] = [new if a == old else a for a in d.get("ProgramArguments", [])]
    if d.get("WorkingDirectory") and d["WorkingDirectory"].startswith(old_dir):
        d["WorkingDirectory"] = d["WorkingDirectory"].replace(old_dir, new_dir, 1)
    plist.write_bytes(plistlib.dumps(d))
    subprocess.run(["launchctl", "bootout", _label_target(label)], capture_output=True, text=True)
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist)], capture_output=True, text=True)
    return {"ok": r.returncode == 0, "error": r.stderr.strip()[:200] or None, "backup": str(bak)}
