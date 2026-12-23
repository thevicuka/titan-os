"""Recommended next actions. Deterministic ranking over real signals, every item says WHY and who can do it.
owner 'you' = needs your hands (credentials, macOS settings); owner 'titan' = Titan/agents can do it once you press the button."""

import datetime
import time

from . import adapters, projects
from .core import one, rows, setting


def compute(cal=None, limit=12):
    A = []

    def add(score, title, why, owner="you", act=None, tag=""):
        return A.append({"score": score, "title": title, "why": why, "owner": owner, "action": act or {}, "tag": tag})

    n = one("SELECT COUNT(*) n FROM approvals WHERE status='pending'")["n"]
    if n:
        add(
            95,
            f"Review {n} pending approval{'s' if n > 1 else ''}",
            "Agents are waiting on you; nothing proceeds until you decide.",
            "you",
            {"go": "approve"},
            "approvals",
        )

    # calendar
    now = time.time()
    if cal and cal.get("ok"):
        for e in cal.get("events", []):
            ts = e.get("_ts")
            if ts and 0 < ts - now < 3600 and not e.get("all_day"):
                add(
                    92,
                    f"Prep for “{e.get('summary', 'meeting')}” at {e.get('start_txt', '')}",
                    "Starts within the hour.",
                    "titan",
                    {
                        "task": {
                            "title": f"Prep brief for meeting: {e.get('summary', '')}",
                            "description": f"Meeting at {e.get('start_txt')}. Location/link: {e.get('location') or e.get('meeting_url') or 'n/a'}. Prepare a short brief: likely agenda, questions to ask, open items from my notes if relevant.",
                        }
                    },
                    "calendar",
                )
                break
    elif cal is not None:
        add(
            40,
            "Connect Google Calendar",
            "Without it Titan can't prep meetings or plan your day. Run /mcp → claude.ai Google Calendar in Claude Code.",
            "you",
            {"go": "integrations"},
            "setup",
        )

    # failing jobs, grouped by cause: one action per root cause is worth more than 18 separate alerts
    wf = [w for w in adapters.workflows() if w["status"] == "failed" and w.get("diagnosis")]
    by = {}
    for w in wf:
        by.setdefault(w["diagnosis"]["cause"], []).append(w)
    META = {
        "macos_privacy": ("Grant Full Disk Access to bash and python3", "you", {"go": "automations"}),
        "script_missing": ("Repoint jobs whose script moved", "titan", {"go": "automations"}),
        "clickup_auth": ("Refresh the ClickUp token used by background jobs", "you", {"go": "automations"}),
        "check_failed": ("Resolve gaps reported by the onboarding check", "you", {"go": "automations"}),
        "command_not_found": ("Fix missing commands in job configs", "you", {"go": "automations"}),
        "unknown": ("Look at jobs failing for unclear reasons", "titan", {"go": "automations"}),
    }
    for cause, ws in by.items():
        t, owner, act = META.get(cause, ("Fix failing jobs", "you", {"go": "automations"}))
        add(
            70 + min(len(ws), 15),
            f"{t} ({len(ws)} job{'s' if len(ws) > 1 else ''})",
            ws[0]["diagnosis"]["detail"][:140],
            owner,
            act,
            "jobs",
        )

    # Titan's own failed tasks
    ft = rows(
        "SELECT id,title,error FROM tasks WHERE status='failed' AND attempts<? ORDER BY created DESC LIMIT 2",
        (setting("limits")["max_attempts"],),
    )
    for t in ft:
        if t["error"] and "restricted" not in t["error"] and "rejected" not in t["error"]:
            add(
                66,
                f"Retry failed task: {t['title'][:50]}",
                (t["error"] or "")[:100],
                "titan",
                {"retry": t["id"]},
                "queue",
            )

    # your daily tasks
    for t in [t for t in projects.daily() if not t["done"]][:3]:
        add(60 + t["score"] // 4, t["title"], t["why"] or "On today's list", "you", {"go": "focus"}, "today")

    # projects: work an agent can start
    for p in projects.projects():
        if p["status"] != "active":
            continue
        for t in p["tasks"]:
            if t["status"] == "todo" and not t["agent"] and not t["blocked"] and t["kind"] != "milestone":
                add(
                    55,
                    f"Let Titan start: {t['title'][:60]}",
                    f"Project “{p['name']}” is {p['progress']}% done; this is the next open task.",
                    "titan",
                    {"assign": t["id"]},
                    "projects",
                )
                break
        for b in p["blockers"][:1]:
            add(68, f"Unblock: {b[:60]}", f"Blocking “{p['name']}”.", "you", {"go": "projects"}, "projects")

    # intelligence & opportunities
    for i in rows("SELECT id,headline FROM intel_items WHERE read=0 AND relevance>=0.75 ORDER BY fetched DESC LIMIT 2"):
        add(52, f"Read: {i['headline'][:70]}", "High match with your topics.", "titan", {"report": i["id"]}, "intel")
    o = rows(
        "SELECT o.title,o.org FROM opportunities o LEFT JOIN opp_state s ON s.url=o.url WHERE COALESCE(s.status,'new')='new' ORDER BY o.discovered DESC LIMIT 1"
    )
    if o:
        add(
            45,
            f"Review new role: {o[0]['title'][:50]} at {o[0]['org']}",
            "Latest from your job digest, not yet triaged.",
            "you",
            {"go": "opportunities"},
            "opps",
        )

    # briefing
    today0 = datetime.datetime.combine(datetime.date.today(), datetime.time()).timestamp()
    if not one("SELECT id FROM briefings WHERE ts>=?", (today0,)):
        add(
            50,
            "Generate today's briefing",
            "None yet today; it pulls priorities, agent activity and system health together.",
            "titan",
            {"briefing": True},
            "briefing",
        )

    m = adapters.system_metrics().get("mem", {})
    if m.get("used_pct", 0) >= 88:
        add(
            58,
            f"Free up memory ({m['used_pct']}% used)",
            "Local models and agents compete for RAM.",
            "you",
            {"go": "system"},
            "system",
        )

    gone = setting("dismissed").get("next", {})
    A[:] = [
        a for a in A if f"{a['tag']}|{a['title']}" not in gone
    ]  # the owner dismissed these; they come back only if the situation changes
    if not A:
        add(
            10,
            "Nothing urgent",
            "No approvals, failures or deadlines need you right now. Good moment for deep work or brainstorming.",
            "you",
            {"brainstorm": True},
            "calm",
        )
    A.sort(key=lambda a: -a["score"])
    for i, a in enumerate(A):
        a["id"] = f"na{i}"
    return A[:limit]
