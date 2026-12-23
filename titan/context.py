"""Everything Titan knows, flattened into one text block for the voice brain / any model.
Real data only, every section says when its source is unavailable. Read-only. Sizes are capped per section
so the prompt stays bounded; query-aware parts (knowledge search, task detail) expand when the question asks."""

import json
import re
import time

from . import adapters, projects
from .core import one, rows

STOP = set(
    "the a an and or of to for in on is are was what which who how do does did i me my you it this that with about "
    "from be can could should would any all some tell show give list me them these those there their have has "
    "titan please now today".split()
)


def _cut(s, n):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _age(ts):
    try:
        d = time.time() - float(ts)
    except Exception:
        return "?"
    return f"{int(d / 60)}m ago" if d < 3600 else (f"{int(d / 3600)}h ago" if d < 172800 else f"{int(d / 86400)}d ago")


def _payload(p):
    try:
        return json.loads(p) if p else {}
    except Exception:
        return {}


def approvals_text():
    pend = rows("SELECT * FROM approvals WHERE status='pending' ORDER BY created DESC")
    if not pend:
        return "APPROVALS WAITING ON THE OWNER: none."
    L = [
        f"APPROVALS WAITING ON THE OWNER ({len(pend)}). Only the owner can approve or reject them (HUD Approve tab or /app Approvals); an agent never can."
    ]
    for a in pend:
        op = _payload(a["payload"]).get("op", "")
        L.append(
            f"- [{a['id']}] {a['action']} (requested by {a['requester']} {_age(a['created'])}, category {a['category']}"
            + (f", operation {op}" if op else "")
            + f"). Why: {_cut(a['reason'], 160)} Details: {_cut(a['context'], 300)} "
            f"If approved: {_cut(a['outcome'], 260)} Consequences: {_cut(a['consequences'], 220)}"
        )
    rec = rows(
        "SELECT action,status,decided_by FROM approvals WHERE status!='pending' ORDER BY decided_at DESC LIMIT 4"
    )
    if rec:
        L.append("Recently decided: " + "; ".join(f"{r['action'][:70]} → {r['status']}" for r in rec))
    return "\n".join(L)


def running_text(agents, wf):
    L = []
    for a in agents:
        if a["status"] == "running":
            ex = [e for e in (a.get("executions") or []) if e["status"] == "running"][:3]
            L.append(
                f"- {a['name']} ({a.get('category', 'agent')}, id {a['id']})"
                + (f": {_cut(adapters_about(a), 140)}" if adapters_about(a) else "")
                + ("; sessions: " + "; ".join(_cut(e["title"], 50) for e in ex) if ex else "")
            )
    if isinstance(wf, list):
        seen = " ".join(L)
        for w in wf:
            if w["status"] == "running" and w["id"].replace("com.", "") not in seen:
                L.append(f"- scheduled job {w['id']} (pid {w.get('pid')}): {job_about(w) or 'unknown purpose'}")
    return "RUNNING RIGHT NOW (everything currently active; you know about all of these):\n" + (
        "\n".join(L) if L else "- nothing is running."
    )


def adapters_about(a):
    return job_about({"description": a.get("description")}) if a.get("workflow") else (a.get("description") or "")


def agents_text(agents):
    L = [
        f"AGENTS ({len(agents)} visible). Titan can observe all; it can dispatch work only to titan-worker, and pause/hide agents. "
        "Coding-agent sessions run in ao (Agent Orchestrator)."
    ]
    for a in agents:
        head = f"- {a['name']} [{a.get('category', 'agent')}, {a['status']}, health: {_cut(a.get('health'), 60)}]"
        if a.get("workflow"):
            head += f" about: {job_about({'description': a.get('description')}) or 'unknown'}"
        elif a.get("description"):
            head += f" {_cut(a['description'], 120)}"
        st = a.get("stats") or {}
        if st:
            head += " stats: " + ", ".join(f"{k}={v}" for k, v in st.items())
        L.append(head)
        for e in (a.get("executions") or [])[:5]:
            L.append(
                f"    · {_cut(e['title'], 60)} [{e['status']}{', ended' if e.get('terminated') else ''}] {_age_iso(e.get('updated_at'))}"
                + (f" branch {e['branch']}" if e.get("branch") else "")
                + (f" | asked: {_cut(e.get('task'), 150)}" if e.get("task") else "")
                + (f" | latest: {_cut(e.get('update'), 140)}" if e.get("update") else "")
            )
    return "\n".join(L)


def _age_iso(ts):
    h = adapters._age_h(ts) if ts else None
    if h is None:
        return ""
    return f"{int(h * 60)}m ago" if h < 1 else (f"{int(h)}h ago" if h < 48 else f"{int(h / 24)}d ago")


_ABOUT = {}


def job_about(w):
    """What a scheduled job is for: first comment/docstring line of its script, else its folder name. Cached."""
    from pathlib import Path

    desc = w.get("description") or ""
    m = re.search(r"(/\S+\.(?:sh|py|js|ts))", desc)
    if not m:
        # `python -m pkg`: describe it from the project's README (the folder holding the venv)
        d = re.search(r"(/\S+?)/\.venv/", desc)
        if d:
            for name in ("README.md", "SCOPE.md"):
                f = Path(d.group(1)) / name
                try:
                    for line in f.read_text(errors="ignore").splitlines()[:40]:
                        t = line.strip().lstrip("#>* ").strip()
                        if len(t) > 20:
                            return _cut(f"{Path(d.group(1)).name}: {t}", 160)
                except Exception:
                    continue
        return ""
    path = m.group(1)
    if path in _ABOUT:
        return _ABOUT[path]
    about = ""
    try:
        for line in Path(path).read_text(errors="ignore").splitlines()[:25]:
            t = line.strip().lstrip("#/ *\"'").strip().rstrip("\"' ")
            if len(t) > 15 and not t.startswith(("!", "-*-", "set ", "import ", "from ", "usr/bin", "bin/")):
                about = t
                break
    except Exception:
        pass
    if not about:
        about = "script " + "/".join(Path(path).parts[-3:])
    _ABOUT[path] = _cut(about, 140)
    return _ABOUT[path]


def jobs_text(wf):
    if not isinstance(wf, list):
        return "SCHEDULED JOBS: unavailable."
    bad = [w for w in wf if w["status"] == "failed"]
    paused = sum(1 for w in wf if w["status"] == "paused")
    manual = sum(1 for w in wf if w["status"] == "manual")
    L = [
        f"SCHEDULED JOBS (launchd agents, crontab entries and project automations): {len(wf)} total, "
        f"{len(bad)} failing, {sum(1 for w in wf if w['status'] == 'running')} running, {paused} paused, {manual} not scheduled (manual only). "
        "You know about every one of these; never say you can't find a job that is listed here."
    ]
    for w in bad:
        d = w.get("diagnosis") or {}
        L.append(
            f"- FAILING {w['id']} (about: {job_about(w) or 'unknown'}; runs {_cut(w.get('schedule'), 60)}): {d.get('title', 'unknown cause')}. "
            f"Fix: {_cut(d.get('fix') or w.get('error'), 200)}"
        )
    for w in wf:
        if w["status"] == "failed":
            continue
        if w.get("source") in (
            "cron",
            "project",
        ):  # not launchd: say what it is, when it should run, when it last ran, and the truth about scheduling
            last = "; ".join(_cut(x, 90) for x in (w.get("last_output") or [])[-2:])
            L.append(
                f"- {w['name']} (id {w['id']}) [{w['status']}] schedule: {_cut(w.get('schedule'), 70)}; last ran {w.get('last_run_txt') or 'never (no log found)'}"
                + (f"; last log lines: {last}" if last else "")
                + (f". {w['note']}" if w.get("note") else "")
            )
        else:
            L.append(f"- {w['id'].replace('com.', '')} [{w['status']}] about: {job_about(w) or 'unknown'}")
    return "\n".join(L)


def work_text():
    tk = rows(
        "SELECT id,title,status,model,error,category,created FROM tasks WHERE status IN ('running','queued','awaiting_approval','failed') "
        "ORDER BY created DESC LIMIT 10"
    )
    done = rows("SELECT title,model FROM tasks WHERE status='completed' ORDER BY completed DESC LIMIT 4")
    if not tk and not done:
        return "TITAN WORK QUEUE: empty."
    L = ["TITAN WORK QUEUE:"]
    for t in tk:
        L.append(
            f"- [{t['id']}] {_cut(t['title'], 80)} — {t['status']}"
            + (f" via {t['model']}" if t["model"] else "")
            + (f", error: {_cut(t['error'], 100)}" if t["error"] else "")
        )
    if done:
        L.append("Recently completed: " + "; ".join(_cut(t["title"], 60) for t in done))
    return "\n".join(L)


def plan_text(cal):
    L = []
    try:
        d = [t for t in projects.daily() if not t["done"]][:6]
        L.append(
            "TODAY'S TASKS: "
            + ("; ".join(f"{t['title']}" + (f" (due {t['due']})" if t["due"] else "") for t in d) if d else "none.")
        )
        ps = [p for p in projects.projects() if p["status"] != "done"][:6]
        L.append(
            "PROJECTS: "
            + (
                "; ".join(
                    f"{p['name']} {p['progress']}%" + (f" blocked: {', '.join(p['blockers'])}" if p["blockers"] else "")
                    for p in ps
                )
                if ps
                else "none."
            )
        )
        g = rows("SELECT title,pct,target FROM goals LIMIT 6")
        if g:
            L.append("GOALS: " + "; ".join(f"{x['title']} {x['pct']}%" for x in g))
        f = projects.focus_state()
        if f and f.get("active"):
            L.append(f"FOCUS SESSION active: {f['active'].get('label') or 'unlabeled'}.")
    except Exception as exc:
        L.append(f"(plan data unavailable: {exc})")
    if cal and cal.get("ok"):
        ev = cal.get("events", [])
        L.append(
            "CALENDAR TODAY: "
            + ("; ".join(f"{e.get('start_txt', '')} {e.get('summary', '')}" for e in ev[:8]) if ev else "no events.")
        )
    else:
        L.append(
            "CALENDAR: not connected (the owner must authorize claude.ai Google Calendar via /mcp in Claude Code, or add the account in macOS Calendar)."
        )
    return "\n".join(L)


def next_text(cal):
    try:
        from . import next as nx

        items = nx.compute(cal, limit=8)
    except Exception as exc:
        return f"RECOMMENDED NEXT: unavailable ({exc})"
    return (
        "RECOMMENDED NEXT (ranked; 'you' needs the owner, 'titan' can be done by Titan once they press the button):\n"
        + "\n".join(f"{i + 1}. [{x['owner']}] {x['title']} — {_cut(x['why'], 120)}" for i, x in enumerate(items))
    )


def jobs_overview(query=""):
    tot = rows(
        "SELECT COALESCE(s.status,'new') st, COUNT(*) n FROM opportunities o LEFT JOIN opp_state s ON s.url=o.url GROUP BY st"
    )
    if not tot:
        return "JOB OPPORTUNITIES: none found yet."
    n_all = sum(t["n"] for t in tot)
    cats = rows("SELECT category, COUNT(*) n FROM opportunities GROUP BY category ORDER BY n DESC LIMIT 6")
    want = bool(
        re.search(
            r"\b(job|jobs|role|roles|opportunit|position|hiring|apply|applied|saved|dismiss|reset)", query.lower()
        )
    )
    lim = 25 if want else 10
    from . import tools as _t

    items = _t._opp_rows("", "", "", "", lim)
    L = [
        f"JOB OPPORTUNITIES (Opportunities page; fed by the job feed, TITAN_JOBS_FILE): {n_all} total — "
        + ", ".join(f"{t['n']} {t['st']}" for t in tot)
        + ". By category: "
        + ", ".join(f"{c['category']} {c['n']}" for c in cats)
        + f". Newest {len(items)} active:"
    ]
    L += [
        f"  - {o['title']} at {o['org']} ({o['location'] or 'n/a'}; {o['status']}; found {o['discovered']}) <{o['url']}>"
        for o in items
    ]
    L.append(
        "Use list_opportunities to filter/search all of them, opportunity_status to save/apply/dismiss one, reset_opportunities to put them back to new."
    )
    return "\n".join(L)


def boards_text():
    from . import config

    if not config.BOARD_URL:
        return ""
    try:
        import urllib.request

        bs = json.load(urllib.request.urlopen(config.BOARD_URL + "/api/boards", timeout=1))["boards"]
        return (
            "BRAINSTORM BOARDS (whiteboard app; tools board_list/board_read/board_create/board_add_notes/board_open): "
            + "; ".join(f"{b['title']} [{b['id']}, {b['count']} items]" for b in bs[:10])
        )
    except Exception:
        return (
            "BRAINSTORM BOARDS: the whiteboard app is not running right now (the board tools start it automatically)."
        )


def world_text(query=""):
    L = []
    L.append(jobs_overview(query))
    it = rows(
        "SELECT i.headline, i.url, i.summary, s.name src FROM intel_items i LEFT JOIN intel_sources s ON s.id=i.source_id "
        "WHERE i.read=0 ORDER BY i.relevance DESC, i.fetched DESC LIMIT 6"
    )
    L.append(
        "TOP UNREAD INTELLIGENCE: "
        + (
            "; ".join(f"{_cut(i['headline'], 90)} ({i['src']}) — {_cut(i['summary'], 120)} <{i['url']}>" for i in it)
            if it
            else "none."
        )
    )
    n = rows("SELECT title,severity FROM notifications WHERE read=0 ORDER BY ts DESC LIMIT 5")
    if n:
        L.append("UNREAD NOTIFICATIONS: " + "; ".join(f"{x['title'][:80]} [{x['severity']}]" for x in n))
    b = one("SELECT ts, recs FROM briefings ORDER BY ts DESC LIMIT 1")
    if b:
        L.append(f"LATEST BRIEFING ({_age(b['ts'])}): {_cut(b['recs'], 500)}")
    return "\n".join(L)


def system_text(models, sysm):
    L = []
    lm = models["local"]
    L.append(
        "LOCAL AI (LM Studio): "
        + (
            f"up; loaded: {', '.join(m['id'] for m in lm.get('models', []) if m['state'] == 'loaded') or 'none'}; "
            f"{len(lm.get('models', []))} installed."
            if lm.get("ok")
            else f"DOWN ({lm.get('error')})."
        )
    )
    L.append(
        "CLOUD: "
        + "; ".join(f"{c['name']}: {'configured' if c['configured'] else 'not configured'}" for c in models["cloud"])
    )
    L.append(
        "ROUTER: local first for simple tasks, Claude for complex/web, one fallback. Approval levels per category are in Settings."
    )
    if isinstance(sysm, dict) and sysm.get("mem"):
        L.append(
            f"MACHINE: memory {sysm['mem'].get('used_pct', '?')}% used, disk {sysm.get('disk', {}).get('used_pct', '?')}% used."
        )
    return "\n".join(L)


def economics_text():
    try:
        from . import economics

        r = economics.report(7)
        return f"AI USAGE (last 7 days, exact tokens from Claude Code transcripts): {r.get('total_tokens')} tokens; prices set: {r.get('prices_set')}; dollar figures only appear if the owner entered prices."
    except Exception:
        return ""


def knowledge_text(query):
    try:
        from . import knowledge

        words = [w for w in re.findall(r"[a-zA-Z0-9]{4,}", query.lower()) if w not in STOP][:6]
        if not words:
            return ""
        hits = knowledge.search(" OR ".join(words), 4)
        if not hits:
            return ""
        return "KNOWLEDGE MATCHES (approved folders, you may Read these files for detail):\n" + "\n".join(
            f"- {h['path']} — {_cut(h['title'], 80)} … {_cut(h['snippet'], 160)}" for h in hits
        )
    except Exception:
        return ""


CONSOLE_MAP = """CONSOLE MAP (everything the owner can see/do in the full console; you can read all of it with console_read and act with console_do):
Overview /overview · Briefing /briefings · Agents /agents (+/<id>) · Automations /workflows · Work Queue /tasks (+/<id>) · Approvals /approvals (decide with decide_approval)
Models /models /router · Intelligence /intel · Opportunities /opportunities · Knowledge /knowledge /knowledge/search?q= /knowledge/read?path= · Projects /projects
Focus /focus · Daily /daily · Goals /goals · System /system · AI Economics /economics · Notifications /notifications · History /history · Next /next · Settings (his only).
Research: for a quick answer research it yourself with web search/fetch (open the job link, search the company) and answer; for a long one use research_opportunity or create_task, then task_result."""


def build(query="", cal=None):
    """The full knowledge block. `query` makes retrieval relevant (knowledge search)."""
    from . import api

    parts = []
    try:
        ag = api.agents_view()["agents"]
    except Exception as exc:
        ag = []
        parts.append(f"AGENTS: unavailable ({exc})")
    wf = api.cached("wf", 6, adapters.workflows)
    for f in (
        lambda: running_text(ag, wf),
        lambda: approvals_text(),
        lambda: agents_text(ag) if ag else "",
        lambda: jobs_text(wf),
        work_text,
        lambda: next_text(cal),
        lambda: plan_text(cal),
        lambda: world_text(query),
        boards_text,
        lambda: system_text(api.models_view(), api.cached("sys", 5, adapters.system_metrics)),
        economics_text,
        lambda: knowledge_text(query),
        lambda: CONSOLE_MAP,
    ):
        try:
            t = f()
            if t:
                parts.append(t)
        except Exception as exc:
            parts.append(f"(a section failed: {type(exc).__name__}: {exc})")
    return "\n\n".join(parts)
