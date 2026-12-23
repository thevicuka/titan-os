"""/api/v2 routes. Every section degrades independently: a dead source returns {ok:false,error} for that
section only, never a 500 for the page."""

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import (
    adapters,
    brain,
    briefing,
    config,
    economics,
    history,
    ideas,
    intel,
    knowledge,
    notify,
    projects,
    tasks,
)
from . import (
    next as nxt,
)
from .core import one, publish, recent_events, rows, run, set_setting, setting

CAL_FN = [lambda: {"ok": False, "events": []}]  # server.py plugs in its cached calendar
_pool = ThreadPoolExecutor(8)
_cache: dict = {}
_cache_lock = threading.Lock()


def cached(key, ttl, fn):
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    try:
        val = fn()
    except Exception as exc:
        val = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    with _cache_lock:
        _cache[key] = (time.time(), val)
    return val


def _cache_drop(key):
    with _cache_lock:
        _cache.pop(key, None)


# ---------------------------------------------------------------- composed views
SCHED_AGENT = re.compile(r"agent|leadgen|bot\b", re.I)


def agents_view(include_hidden=False):
    reg = [dict(tasks.AGENTS_DISPATCHABLE["titan-worker"])]
    tk = rows("SELECT * FROM tasks WHERE agent='titan-worker' ORDER BY created DESC LIMIT 40")
    run_n = sum(1 for t in tk if t["status"] == "running")
    reg[0].update(
        {
            "status": "running" if run_n else ("paused" if setting("limits").get("paused") else "idle"),
            "health": "paused: queued tasks wait" if setting("limits").get("paused") else "ok",
            "paused": bool(setting("limits").get("paused")),
            "model": "routed (local / claude)",
            "last_execution": max((t["completed"] or t["started"] or t["created"] for t in tk), default=None),
            "stats": {"running": run_n, "total": len(tk), "failed": sum(1 for t in tk if t["status"] == "failed")},
            "executions": [
                {
                    "id": t["id"],
                    "title": t["title"],
                    "status": t["status"],
                    "model": t["model"],
                    "updated_at": t["completed"] or t["started"] or t["created"],
                    "task": t["description"] or "",
                    "update": (t["output"] or t["error"] or "")[:600],
                }
                for t in tk
            ],
        }
    )
    ao = cached("ao", 4, adapters.ao_agents)
    wf = cached("wf", 6, adapters.workflows)
    sched = []
    if isinstance(wf, list):
        for w in wf:
            if SCHED_AGENT.search(w["id"]):
                sched.append(
                    {
                        "id": f"launchd:{w['id']}",
                        "name": w["id"].replace("com.", ""),
                        "description": w["description"],
                        "category": "scheduled agent",
                        "environment": "launchd",
                        "source": "launchd",
                        "capabilities": ["run on demand (approval required)", "schedule: " + w["schedule"]],
                        "status": w["status"],
                        "health": w["error"] or "ok",
                        "model": None,
                        "last_execution": None,
                        "stats": {},
                        "controls": ["run"],
                        "executions": [],
                        "workflow": w["id"],
                    }
                )
    allv = reg + ao.get("agents", []) + sched
    hidden = set(setting("ui").get("hidden_agents", []))
    for a in allv:
        a["hidden"] = a["id"] in hidden
    return {
        "ok": ao.get("ok", False),
        "error": ao.get("error"),
        "hidden_count": sum(1 for a in allv if a["hidden"]),
        "agents": allv if include_hidden else [a for a in allv if not a["hidden"]],
    }


def models_view():
    lm = cached("lm", 4, adapters.lmstudio_models)
    ps = {
        p.get("modelKey") or p.get("identifier"): p
        for p in cached("lmps", 6, adapters.lmstudio_ps) or []
        if isinstance(p, dict)
    }
    for m in lm.get("models", []):
        p = ps.get(m["id"])
        if p:
            m["size_gb"] = round(p.get("sizeBytes", 0) / 2**30, 1)
            m["last_used"] = p.get("lastUsedTime")
            m["runtime_status"] = p.get("status")
    return {
        "local": lm,
        "cloud": adapters.cloud_providers(),
        "router": setting("router"),
        "default": next((m["id"] for m in lm.get("models", []) if m["state"] == "loaded"), None),
    }


def approvals_view():
    return {
        "pending": rows("SELECT * FROM approvals WHERE status='pending' ORDER BY created DESC"),
        "history": rows(
            "SELECT * FROM approvals WHERE status!='pending' AND COALESCE(decided_at,0)>? ORDER BY decided_at DESC LIMIT 40",
            (setting("dismissed").get("appr_before", 0),),
        ),
    }


def overview():
    fut = {
        k: _pool.submit(f)
        for k, f in {
            "agents": agents_view,
            "models": models_view,
            "wf": lambda: cached("wf", 6, adapters.workflows),
            "system": lambda: cached("sys", 5, adapters.system_metrics),
            "svc": lambda: cached("svc", 8, adapters.services),
        }.items()
    }
    res = {}
    for k, f in fut.items():
        try:
            res[k] = f.result(timeout=12)
        except Exception as exc:
            res[k] = {"ok": False, "error": str(exc)}
    ag = res["agents"].get("agents", []) if isinstance(res["agents"], dict) else []
    wf = res["wf"] if isinstance(res["wf"], list) else []

    def cnt(lst, s):
        return sum(1 for x in lst if x["status"] == s)

    tk = rows("SELECT status, COUNT(*) n FROM tasks GROUP BY status")
    tc = {r["status"]: r["n"] for r in tk}
    day = time.time() - 86400
    svc = res["svc"] if isinstance(res["svc"], list) else []
    errs = [e for e in recent_events(80) if e["severity"] in ("error", "warn")][:6]
    lm = res["models"]["local"]
    return {
        "ts": time.time(),
        "health": {
            "services": svc,
            "titan": True,
            "local_ai": lm.get("ok", False),
            "local_error": lm.get("error"),
            "cloud": [
                {"id": c["id"], "name": c["name"], "configured": c["configured"], "detail": c["connection"]}
                for c in res["models"]["cloud"]
            ],
            "pending_approvals": one("SELECT COUNT(*) n FROM approvals WHERE status='pending'")["n"],
            "recent_errors": errs,
            "failed_workflows": cnt(wf, "failed"),
        },
        "agents": {
            "ok": res["agents"].get("ok"),
            "error": res["agents"].get("error"),
            "total": len(ag),
            **{s: cnt(ag, s) for s in ("running", "idle", "failed", "awaiting_input", "offline")},
        },
        "models": {
            "loaded": [m for m in lm.get("models", []) if m["state"] == "loaded"],
            "local_total": len(lm.get("models", [])),
            "default": res["models"]["default"],
            "router_order": res["models"]["router"]["order"],
        },
        "work": {
            "running": tc.get("running", 0),
            "queued": tc.get("queued", 0),
            "awaiting_approval": tc.get("awaiting_approval", 0),
            "failed": tc.get("failed", 0),
            "completed_today": one("SELECT COUNT(*) n FROM tasks WHERE status='completed' AND completed>?", (day,))[
                "n"
            ],
        },
        "workflows": {
            "total": len(wf),
            "running": cnt(wf, "running"),
            "failed": cnt(wf, "failed"),
            "idle": cnt(wf, "idle"),
        },
        "system": res["system"],
        "events": recent_events(25),
    }


def integrations_view():
    """What is connected on THIS install, read from the user's own config. Never returns a credential."""
    from pathlib import Path

    from . import tools

    def path_row(name, path, env_name, what):
        if not path:
            return {"name": name, "status": "not configured", "detail": f"Set {env_name} to connect {what}."}
        ok = Path(os.path.expanduser(str(path))).exists()
        return {
            "name": name,
            "status": "connected" if ok else "down",
            "detail": str(path) + ("" if ok else " (not found)"),
        }

    out = [{"name": "Local file system", "status": "connected", "detail": f"Briefs folder: {config.BRIEFS_DIR}"}]
    try:
        wf = cached("wf", 6, adapters.workflows)
        n_cron = sum(1 for w in wf if str(w.get("id", "")).startswith("cron:"))
        n_proj = sum(1 for w in wf if str(w.get("id", "")).startswith("proj:"))
        n_ld = len(wf) - n_cron - n_proj
        out.append(
            {
                "name": "launchd + cron",
                "status": "connected",
                "detail": f"{n_ld} launchd jobs, {n_cron} cron entries, {n_proj} project jobs observed (read-only)",
            }
        )
    except Exception as exc:
        out.append({"name": "launchd + cron", "status": "down", "detail": str(exc)[:120]})
    cal = CAL_FN[0]() or {}
    out.append(
        {
            "name": "Calendar",
            "status": "connected" if cal.get("ok") else "not configured",
            "detail": (f"via {cal.get('source') or 'Claude Code'}")
            if cal.get("ok")
            else "Connect Google Calendar in Claude Code (/mcp), or add the account to macOS Calendar.",
        }
    )
    try:
        tools._slack_env()
        out.append({"name": "Slack", "status": "connected", "detail": "Token found (not shown)"})
    except Exception:
        out.append(
            {"name": "Slack", "status": "not configured", "detail": "Set SLACK_USER_TOKEN or TITAN_SLACK_ENV_FILE."}
        )
    out += [
        path_row("PM Brain", config.PM_BRAIN_DIR, "TITAN_PM_BRAIN_DIR", "a PM Brain checkout"),
        {
            "name": "Whiteboard",
            "status": "connected" if config.BOARD_URL else "not configured",
            "detail": config.BOARD_URL or "Set TITAN_BOARD_URL to connect a whiteboard server.",
        },
        path_row("Job feed", config.JOBS_FILE, "TITAN_JOBS_FILE", "a job-search feed"),
        path_row("Ideas repo", config.IDEAS_REPO, "TITAN_IDEAS_REPO", "a project to scope ideas against"),
    ]
    return {"integrations": out}


def task_view(tid):
    t = one("SELECT * FROM tasks WHERE id=?", (tid,))
    if not t:
        return None
    t["events"] = [e for e in recent_events(300) if e["data"].get("task") == tid]
    t["routing"] = rows("SELECT * FROM routing_log WHERE task_id=? ORDER BY id", (tid,))
    t["approvals"] = rows("SELECT * FROM approvals WHERE task_id=?", (tid,))
    return t


# ---------------------------------------------------------------- dispatcher
def get(path, q):
    from urllib.parse import unquote

    p = unquote(path.split("?")[0]).rstrip("/")
    if p.startswith("/api/v2/brain/"):
        try:
            what = p.split("/api/v2/brain/")[1]
            if what == "search":
                return 200, {
                    "results": brain.search(q.get("q", ""), int(q.get("k", 6))) if q.get("q", "").strip() else []
                }
            if what == "note":
                return 200, brain.note(q.get("path", ""))
            if what == "status":
                return 200, brain.status()
            if what == "review":
                return 200, brain.review()
            if what == "explain":
                return 200, brain.explain(q.get("path", ""))
            if what == "graph":
                return 200, brain.graph()
            if what == "sources":
                return 200, {"sources": brain.sources()}
        except Exception as exc:
            return 200, {"error": str(exc), "results": []}
        return 404, {"error": "unknown"}
    if p == "/api/v2/ideas":
        return 200, ideas.listing()
    if p.startswith("/api/v2/ideas/"):
        item = ideas.get(p.split("/api/v2/ideas/")[1])
        return (200, item) if item else (404, {"error": "unknown idea"})
    if p == "/api/v2/overview":
        return 200, overview()
    if p == "/api/v2/integrations":
        return 200, integrations_view()
    if p == "/api/v2/agents":
        return 200, agents_view(q.get("hidden") == "1")
    if p.startswith("/api/v2/agents/"):
        aid = p.split("/api/v2/agents/")[1]
        a = next((x for x in agents_view(True)["agents"] if x["id"] == aid), None)
        if not a:
            return 404, {"error": "unknown agent"}
        a["tasks"] = (
            rows("SELECT id,title,status FROM tasks WHERE agent=? ORDER BY created DESC LIMIT 10", (aid,))
            if aid == "titan-worker"
            else []
        )
        if a.get("workflow"):
            a["logs"] = adapters.workflow_logs(a["workflow"])
        return 200, a
    if p == "/api/v2/workflows":
        return 200, cached("wf", 6, adapters.workflows)
    if p == "/api/v2/actions":
        return 200, {"runs": adapters.job_runs_recent(int(q.get("n", 15) or 15))}
    if p.startswith("/api/v2/workflows/") and p.endswith("/logs"):
        return 200, adapters.workflow_logs(p.split("/")[4])
    if p == "/api/v2/tasks":
        qb = setting("dismissed").get(
            "queue_before", 0
        )  # completed tasks the owner cleared stay in the database, just out of the list
        return 200, {
            "tasks": rows(
                "SELECT * FROM tasks WHERE NOT (status='completed' AND COALESCE(completed,created)<=?) ORDER BY created DESC LIMIT 100",
                (qb,),
            )
        }
    if p.startswith("/api/v2/tasks/"):
        t = task_view(p.split("/")[4])
        return (200, t) if t else (404, {"error": "unknown task"})
    if p == "/api/v2/models":
        return 200, models_view()
    if p == "/api/v2/router":
        return 200, {
            "config": setting("router"),
            "history": rows("SELECT * FROM routing_log ORDER BY id DESC LIMIT 50"),
        }
    if p == "/api/v2/approvals":
        return 200, approvals_view()
    if p == "/api/v2/events":
        return 200, {"events": recent_events(int(q.get("limit", 80)), q.get("kind"))}
    if p == "/api/v2/system":
        return 200, {
            "metrics": cached("sys", 5, adapters.system_metrics),
            "services": cached("svc", 8, adapters.services),
        }
    if p == "/api/v2/chat":  # full conversation log (Mac voice/typed + phone), oldest first
        n = max(1, min(int(q.get("limit", 60) or 60), 200))
        return 200, {
            "messages": list(
                reversed(rows("SELECT id, ts, role, text, source FROM chat ORDER BY id DESC LIMIT ?", (n,)))
            )
        }
    if p == "/api/v2/notifications":
        return 200, notify.list_()
    if p == "/api/v2/next":
        return 200, {"actions": nxt.compute(CAL_FN[0](), int(q.get("limit", 12)))}
    m = re.match(r"/api/v2/intel/(\w+)/detail$", p)
    if m:
        return 200, intel.detail(m.group(1))
    if p == "/api/v2/intel":
        return 200, intel.feed(q)
    if p == "/api/v2/opportunities":
        return 200, intel.opps(q)
    if p == "/api/v2/knowledge":
        return 200, knowledge.status()
    if p == "/api/v2/knowledge/search":
        return 200, {"results": knowledge.search(q.get("q", ""))}
    if p == "/api/v2/knowledge/browse":
        return 200, knowledge.browse(q.get("path") or knowledge.setting("knowledge")["dirs"][0])
    if p == "/api/v2/knowledge/read":
        return 200, knowledge.read_file(q.get("path", ""))
    if p == "/api/v2/briefings":
        return 200, {"items": briefing.list_(), "settings": setting("briefing")}
    if p.startswith("/api/v2/briefings/"):
        b = briefing.get(p.split("/")[4])
        return (200, b) if b else (404, {"error": "unknown briefing"})
    if p == "/api/v2/history":
        h = int(q.get("hours", 24))
        return 200, {
            "series": history.series(h),
            "workflows": history.workflow_stats(),
            "alerts": setting("alerts"),
            "events": recent_events(40, "system.") + recent_events(40, "service."),
        }
    if p == "/api/v2/economics":
        return 200, economics.report(int(q.get("days", 30)))
    if p == "/api/v2/projects":
        return 200, {"projects": projects.projects()}
    if p == "/api/v2/daily":
        return 200, {"tasks": projects.daily(), "focus": projects.focus_state()}
    if p == "/api/v2/settings":
        return 200, {
            k: setting(k)
            for k in (
                "permissions",
                "router",
                "limits",
                "ui",
                "intel",
                "briefing",
                "notify",
                "alerts",
                "prices",
                "knowledge",
            )
        }
    return 404, {"error": "not found"}


def post(path, body, actor="owner"):
    from urllib.parse import unquote

    p = unquote(path.split("?")[0]).rstrip("/")
    if p == "/api/v2/tasks":
        title = (body.get("title") or "").strip()
        if not title:
            return 400, {"error": "title required"}
        cat = body.get("category") or tasks.infer_category(title + " " + body.get("description", ""))
        tid = tasks.create_task(
            title, body.get("description", ""), body.get("origin", "user"), cat, body.get("priority", "normal")
        )
        return 200, {"id": tid}
    m = re.match(r"/api/v2/agents/(.+)/(hide|unhide|pause|resume)$", p)
    if m:
        aid, act = m.group(1), m.group(2)
        if act in ("hide", "unhide"):
            h = set(setting("ui").get("hidden_agents", []))
            (h.add if act == "hide" else h.discard)(aid)
            set_setting("ui", {"hidden_agents": sorted(h)})
            return 200, {"ok": True}
        if aid != "titan-worker":
            return 200, {
                "ok": False,
                "error": "this agent is observed, not run, by Titan, so it cannot be paused from here",
            }
        tasks.pause_worker(act == "pause")
        return 200, {"ok": True}
    if p == "/api/v2/ideas/resync":
        try:
            return 200, {"ok": True, "added": ideas.reconcile()}
        except Exception as exc:
            return 200, {"ok": False, "error": f"board unreachable: {exc}"}
    m = re.match(r"/api/v2/ideas/([\w]+)/(approve|reject|reopen|scope)$", p)
    if m:
        return 200, (ideas.scope(m.group(1)) if m.group(2) == "scope" else ideas.decide(m.group(1), m.group(2)))
    m = re.match(r"/api/v2/tasks/([\w]+)/delete$", p)
    if m:
        return 200, tasks.delete_task(m.group(1))
    m = re.match(r"/api/v2/tasks/([\w]+)/(cancel|retry)$", p)
    if m:
        return 200, (tasks.cancel_task if m.group(2) == "cancel" else tasks.retry_task)(m.group(1))
    m = re.match(r"/api/v2/approvals/([\w]+)/(approve|reject)$", p)
    if m:
        # only the UI/voice (principal 'owner') reaches this route; agents have no way to call it with another identity
        return 200, tasks.decide(m.group(1), m.group(2) == "approve", actor)
    m = re.match(r"/api/v2/workflows/(.+)/(disable|enable|repoint)$", p)
    if m:
        label, act = m.group(1), m.group(2)
        w = next((x for x in cached("wf", 6, adapters.workflows) if x["id"] == label), None)
        if not w:
            return 404, {"error": "unknown workflow"}
        if act == "repoint":
            dg = w.get("diagnosis") or {}
            if dg.get("cause") != "script_missing" or not dg.get("alt_path"):
                return 400, {"error": "nothing to repoint: no stale path with a known replacement"}
            payload = {"op": "workflow_repoint", "label": label, "old": dg["old_path"], "new": dg["alt_path"]}
            action, outcome = f"Repoint {label} to its new script location", f"{dg['old_path']} → {dg['alt_path']}"
            cons = "The job config is edited (backup kept in data/plist-backups) and reloaded. If it posts reports externally, it will resume doing so on its schedule."
        else:
            payload = {"op": f"workflow_{act}", "label": label}
            action = f"{act.title()} scheduled job {label}"
            outcome = "launchd stops running it" if act == "disable" else "launchd loads it again"
            cons = "Reversible. The job's files are not touched."
        if one("SELECT id FROM approvals WHERE status='pending' AND payload LIKE ?", (f'%"{label}"%',)):
            return 409, {"error": "a request for this job is already awaiting approval"}
        aid = tasks.request_approval(
            None,
            "titan",
            action,
            "sensitive_system",
            "You asked Titan to fix a failing job.",
            context=(w.get("diagnosis") or {}).get("detail", ""),
            outcome=outcome,
            consequences=cons,
            payload=payload,
        )
        return 200, {"approval": aid}
    m = re.match(r"/api/v2/actions/(run_\w+|last)/undo$", p)
    if m:
        r = adapters.job_undo(None if m.group(1) == "last" else m.group(1))
        _cache_drop("wf")
        return (200, r) if r["ok"] else (400, r)
    m = re.match(r"/api/v2/workflows/(.+)/run$", p)
    if m:
        label = m.group(1)
        w = next((x for x in cached("wf", 6, adapters.workflows) if x["id"] == label), None)
        if not w:
            return 404, {"error": "unknown workflow"}
        if w["status"] == "running":
            return 409, {"error": "already running; duplicate start blocked"}
        if "run" not in (w.get("controls") or []):
            return 400, {"error": f"{w.get('name') or label} can't be run right now (it is {w['status']})"}
        # Default rule: a job the owner asks for runs at once. It is logged, and "undo" can stop it and restore the files it changes.
        # Only jobs in a category they have marked "needs approval" (permissions.external_services >= 3) still go through the approval step.
        if tasks.level_for("external_services") <= 2 and str(actor).startswith("owner"):
            r = adapters.workflow_run(label, actor, str(body.get("asked", "")))
            _cache_drop("wf")
            return (200, {"started": True, **r}) if r["ok"] else (500, r)
        if one("SELECT id FROM approvals WHERE status='pending' AND payload LIKE ?", (f'%"{label}"%',)):
            return 409, {"error": "a start request for this job is already awaiting approval"}
        aid = tasks.request_approval(
            None,
            "titan",
            f"Run scheduled job now: {label}",
            "external_services",
            "You asked to start this job manually.",
            context=w["description"],
            outcome="launchd starts the job immediately.",
            consequences="The job may post to Slack/ClickUp or call external services as it normally does.",
            payload={"op": "workflow_run", "label": label},
        )
        return 200, {"approval": aid, "note": "awaiting your approval"}
    m = re.match(r"/api/v2/models/(\w+)/test$", p)
    if m:
        return 200, adapters.test_provider(m.group(1))
    m = re.match(r"/api/v2/models/(load|unload)$", p)
    if m:
        r = adapters.lmstudio_control(m.group(1), body.get("model", ""))
        publish(
            f"model.{m.group(1)}ed" if r["ok"] else "model.unavailable", model=body.get("model"), error=r.get("error")
        )
        _cache.pop("lm", None)
        _cache.pop("lmps", None)
        return 200, r
    # ---- phase 2-4 writes
    m = re.match(r"/api/v2/notifications/(read|read_all)$", p)
    if m:
        notify.mark(body.get("id") if m.group(1) == "read" else None)
        return 200, {"ok": True}
    if p == "/api/v2/brain/capture":
        try:
            return 200, {
                "ok": True,
                **brain.capture_and_file(
                    (body.get("title") or "").strip() or "Untitled", body.get("text") or "", body.get("type") or "inbox"
                ),
            }
        except Exception as exc:
            return 200, {"error": str(exc)}
    if p in ("/api/v2/brain/connect", "/api/v2/brain/disconnect", "/api/v2/brain/sync"):
        try:
            if p.endswith("connect") and not p.endswith("disconnect"):
                red = [w for w in re.split(r"[,\n]", body.get("redact") or "") if w.strip()]
                return 200, {
                    "ok": True,
                    **brain.connect((body.get("path") or "").strip(), (body.get("label") or "").strip(), red),
                }
            if p.endswith("disconnect"):
                return 200, {"ok": True, **brain.disconnect(body.get("id", ""), bool(body.get("delete_notes")))}
            return 200, {"ok": True, **brain.sync(body.get("id") or None)}
        except Exception as exc:
            return 200, {"error": str(exc)}
    if p in (
        "/api/v2/next/dismiss",
        "/api/v2/next/restore",
        "/api/v2/approvals/clear_history",
        "/api/v2/tasks/clear_completed",
    ):
        d = setting("dismissed")
        if p.endswith("/dismiss"):
            k = f"{body.get('tag', '')}|{body.get('title', '')}"
            n = {a: t for a, t in (d.get("next") or {}).items() if time.time() - t < 14 * 86400}
            n[k] = time.time()
            set_setting("dismissed", {"next": n})
        elif p.endswith("/restore"):
            set_setting("dismissed", {"next": {}})
        elif "approvals" in p:
            set_setting("dismissed", {"appr_before": time.time()})
        else:
            set_setting("dismissed", {"queue_before": time.time()})
        return 200, {"ok": True}
    if (
        p == "/api/v2/next/do"
    ):  # execute a Titan-owned action; anything sensitive still goes through task categories/approvals
        a = body.get("action") or {}
        if "task" in a:
            return 200, {
                "task": tasks.create_task(
                    a["task"]["title"], a["task"].get("description", ""), "next-action", "research"
                )
            }
        if "retry" in a:
            return 200, tasks.retry_task(a["retry"])
        if "assign" in a:
            return 200, projects.ptask_assign(a["assign"])
        if "report" in a:
            it = one("SELECT * FROM intel_items WHERE id=?", (a["report"],))
            return 200, {
                "task": tasks.create_task(
                    f"Research report: {it['headline'][:80]}",
                    f"Source: {it['url']}\n{it['summary']}",
                    "next-action",
                    "research",
                )
            } if it else (404, {"error": "unknown item"})
        if "briefing" in a:
            return 200, {"briefing": briefing.generate("next-action", CAL_FN[0]())["id"]}
        return 400, {"error": "not an action Titan can perform"}
    if p == "/api/v2/intel/refresh":
        threading.Thread(target=intel.fetch_all, daemon=True).start()
        return 200, {"ok": True}
    if p == "/api/v2/intel/source":
        return 200, intel.add_source(body.get("name"), body.get("url", ""), body.get("category"))
    m = re.match(r"/api/v2/intel/(\w+)/(read|unread|bookmark|unbookmark|save)$", p)
    if m:
        return 200, intel.item_action(m.group(1), m.group(2))
    if (
        p == "/api/v2/intel/report"
    ):  # "generate a detailed research report" / "ask Titan": goes through the normal task queue
        it = one("SELECT * FROM intel_items WHERE id=?", (body.get("id"),))
        if not it:
            return 404, {"error": "unknown item"}
        tid = tasks.create_task(
            f"Research report: {it['headline'][:80]}",
            "Write a concise, sourced report on this development and why it matters for "
            + config.OWNER
            + (f" ({config.OWNER_ABOUT})" if config.OWNER_ABOUT else "")
            + f". Source: {it['url']}\n\nSummary: {it['summary']}",
            "intel",
            "research",
        )
        return 200, {"task": tid}
    if p == "/api/v2/opportunities/state":
        return 200, intel.opp_set(body.get("url"), body.get("status"), body.get("notes"))
    if p == "/api/v2/opportunities/add":
        return 200, intel.opp_add(body)
    if p == "/api/v2/opportunities/research":
        tid = tasks.create_task(
            f"Research: {body.get('title', 'opportunity')}",
            "Find more about this opportunity and whether it fits "
            + config.OWNER
            + (f" ({config.OWNER_PROFILE})" if config.OWNER_PROFILE else "")
            + f": {body.get('url')}",
            "opportunities",
            "research",
        )
        return 200, {"task": tid}
    if p == "/api/v2/knowledge/index":
        threading.Thread(target=knowledge.index_all, daemon=True).start()
        return 200, {"ok": True}
    if p == "/api/v2/knowledge/dirs":
        return 200, (
            knowledge.add_dir(body.get("path", ""))
            if body.get("op") == "add"
            else knowledge.remove_dir(body.get("path", ""))
        )
    if p == "/api/v2/knowledge/summarize":
        if not knowledge.allowed(body.get("path", "")):
            return 403, {"error": "outside approved directories"}
        tid = tasks.create_task(
            f"Summarize file: {os.path.basename(body['path'])}",
            knowledge.read_text(body["path"])[:6000],
            "knowledge",
            "research",
        )
        return 200, {"task": tid}
    if p == "/api/v2/briefings/generate":
        return 200, briefing.generate("manual", CAL_FN[0]())
    m = re.match(r"/api/v2/briefings/(\w+)/export$", p)
    if m:
        path = briefing.export_md(m.group(1))
        return (200, {"path": path}) if path else (404, {"error": "unknown"})
    if p == "/api/v2/economics/rescan":
        threading.Thread(target=economics.rebuild, daemon=True).start()
        return 200, {"ok": True}
    if p == "/api/v2/projects":
        return 200, projects.project_new(body)
    m = re.match(r"/api/v2/projects/(\w+)$", p)
    if m:
        return 200, projects.project_update(m.group(1), body)
    m = re.match(r"/api/v2/projects/(\w+)/delete$", p)
    if m:
        return 200, projects.project_delete(m.group(1))
    m = re.match(r"/api/v2/projects/(\w+)/tasks$", p)
    if m:
        return 200, projects.ptask_new(m.group(1), body)
    m = re.match(r"/api/v2/ptasks/(\w+)/(update|assign|delete)$", p)
    if m:
        return 200, {
            "update": lambda: projects.ptask_update(m.group(1), body),
            "assign": lambda: projects.ptask_assign(m.group(1)),
            "delete": lambda: projects.ptask_delete(m.group(1)),
        }[m.group(2)]()
    if p == "/api/v2/daily":
        return 200, projects.daily_new(body)
    m = re.match(r"/api/v2/daily/(\w+)$", p)
    if m:
        return 200, projects.daily_set(m.group(1), body)
    if p == "/api/v2/focus/start":
        return 200, projects.focus_start(body.get("label", ""), body.get("task"))
    if p == "/api/v2/focus/stop":
        return 200, projects.focus_stop()
    if p == "/api/v2/goals":
        return 200, projects.goal_new(body.get("title", ""), body.get("target", ""))
    m = re.match(r"/api/v2/goals/(\w+)/(progress|delete)$", p)
    if m:
        return 200, (
            projects.goal_progress(m.group(1), body.get("pct", 0))
            if m.group(2) == "progress"
            else projects.goal_delete(m.group(1))
        )
    if p == "/api/v2/settings":
        out = {}
        for k in ("permissions", "router", "limits", "ui", "intel", "briefing", "notify", "alerts", "prices"):
            if k in body:
                if k == "permissions":  # level must be 1-4
                    body[k] = {c: max(1, min(4, int(v))) for c, v in body[k].items()}
                out[k] = set_setting(k, body[k])
        return 200, out
    return 404, {"error": "not found"}


# ---------------------------------------------------------------- monitor (events from real transitions)
def chat_add(role, text, source):
    if text and text.strip():
        run(
            "INSERT INTO chat(ts, role, text, source) VALUES(?,?,?,?)", (time.time(), role, text.strip()[:6000], source)
        )


def monitor_loop():
    prev = {}
    first = True
    while True:
        try:
            cur = {}
            for s in adapters.services():
                cur[f"svc:{s['name']}"] = "up" if s["up"] else "down"
            for w in adapters.workflows():
                cur[f"wf:{w['id']}"] = w["status"]
            ao = adapters.ao_agents()
            for a in ao.get("agents", []):
                cur[f"agent:{a['name']}"] = a["status"]
            mem = adapters.system_metrics().get("mem", {}).get("used_pct", 0)
            cur["mem"] = "high" if mem >= 92 else "ok"
            if not first:
                for k, v in cur.items():
                    o = prev.get(k)
                    if o == v:
                        continue
                    kind, name = k.split(":", 1) if ":" in k else (k, "memory")
                    if kind == "svc":
                        publish(
                            "service.down" if v == "down" else "service.up",
                            source=name,
                            severity="error" if v == "down" else "info",
                            service=name,
                        )
                    elif kind == "wf":
                        publish(
                            {"failed": "workflow.failed", "running": "workflow.started"}.get(v, "workflow.state"),
                            source=name,
                            severity="warn" if v == "failed" else "info",
                            state=v,
                            was=o,
                        )
                    elif kind == "agent":
                        publish(
                            {"running": "agent.started", "failed": "agent.failed", "idle": "agent.idle"}.get(
                                v, "agent.state"
                            ),
                            source=name,
                            severity="warn" if v == "failed" else "info",
                            state=v,
                            was=o,
                        )
                    elif kind == "mem" and v == "high":
                        publish("system.warning", severity="warn", message=f"memory use {mem}%")
            prev, first = cur, False
        except Exception as exc:
            print("monitor error:", exc, flush=True)
        time.sleep(20)
