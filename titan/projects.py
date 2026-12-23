"""Projects, milestones/tasks (human vs agent), daily tasks, focus sessions, goals."""

import datetime
import time

from . import tasks as tk
from .core import new_id, one, rows, run


def _today():
    return datetime.date.today().isoformat()


# ---- projects
def projects():
    out = rows(
        "SELECT * FROM projects ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'blocked' THEN 1 ELSE 2 END, created DESC"
    )
    for p in out:
        ts = rows("SELECT * FROM ptasks WHERE project_id=? ORDER BY created", (p["id"],))
        for t in ts:
            if t["titan_task"]:  # agent-executed work reflects the real queue state
                q = one("SELECT status FROM tasks WHERE id=?", (t["titan_task"],))
                if q:
                    t["agent_status"] = q["status"]
                    if q["status"] == "completed" and t["status"] != "done":
                        run("UPDATE ptasks SET status='done', done=? WHERE id=?", (time.time(), t["id"]))
                        t["status"] = "done"
        p["tasks"] = ts
        tasks_only = [t for t in ts if t["kind"] != "milestone"]
        p["progress"] = (
            round(100 * sum(1 for t in tasks_only if t["status"] == "done") / len(tasks_only)) if tasks_only else 0
        )
        p["blockers"] = [t["title"] for t in ts if t["blocked"] and t["status"] != "done"]
        p["by_agent"] = sum(1 for t in ts if t["agent"])
        p["by_human"] = sum(1 for t in ts if not t["agent"])
    return out


def project_new(d):
    pid = new_id("prj")
    run(
        "INSERT INTO projects VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            pid,
            d.get("name", "Untitled"),
            d.get("description", ""),
            "active",
            d.get("priority", "normal"),
            d.get("objectives", ""),
            d.get("deadline", ""),
            d.get("agent", ""),
            d.get("docs", ""),
            time.time(),
        ),
    )
    return {"id": pid}


def project_update(pid, d):
    for k in ("name", "description", "status", "priority", "objectives", "deadline", "agent", "docs"):
        if k in d:
            run(f"UPDATE projects SET {k}=? WHERE id=?", (d[k], pid))
    return {"ok": True}


def project_delete(pid):
    run("DELETE FROM ptasks WHERE project_id=?", (pid,))
    run("DELETE FROM projects WHERE id=?", (pid,))
    return {"ok": True}


def ptask_new(pid, d):
    tid = new_id("pt")
    run(
        "INSERT INTO ptasks(id,project_id,title,kind,status,due,agent,created) VALUES(?,?,?,?,?,?,?,?)",
        (tid, pid, d.get("title", ""), d.get("kind", "task"), "todo", d.get("due", ""), "", time.time()),
    )
    return {"id": tid}


def ptask_update(tid, d):
    for k in ("title", "status", "due", "blocked", "kind"):
        if k in d:
            run(f"UPDATE ptasks SET {k}=? WHERE id=?", (d[k], tid))
    if d.get("status") == "done":
        run("UPDATE ptasks SET done=? WHERE id=?", (time.time(), tid))
    return {"ok": True}


def ptask_assign(tid):
    """Hand a project task to the Titan worker (goes through the normal queue, routing and approval rules)."""
    t = one("SELECT * FROM ptasks WHERE id=?", (tid,))
    if not t:
        return {"ok": False, "error": "unknown task"}
    p = one("SELECT name, description FROM projects WHERE id=?", (t["project_id"],))
    task_id = tk.create_task(
        t["title"],
        f"Project: {p['name']}. {p['description']}",
        origin=f"project:{t['project_id']}",
        category="research",
    )
    run("UPDATE ptasks SET agent='titan-worker', titan_task=?, status='doing' WHERE id=?", (task_id, tid))
    return {"ok": True, "task": task_id}


def ptask_delete(tid):
    run("DELETE FROM ptasks WHERE id=?", (tid,))
    return {"ok": True}


# ---- focus / daily
def daily(day=None):
    day = day or _today()
    ts = rows(
        "SELECT * FROM daily_tasks WHERE day=? OR (done=0 AND day<?) ORDER BY done, importance DESC, due", (day, day)
    )
    today = datetime.date.fromisoformat(day)
    for t in ts:  # recommendation: deadline pressure + importance, explained
        score, why = t["importance"] * 10, []
        if t["due"]:
            try:
                dd = (datetime.date.fromisoformat(t["due"]) - today).days
                score += 30 if dd <= 0 else 15 if dd <= 2 else 0
                why.append("overdue" if dd < 0 else "due today" if dd == 0 else f"due in {dd}d" if dd <= 3 else "")
            except ValueError:
                pass
        if t["day"] < day and not t["done"]:
            score += 10
            why.append("carried over")
        t["score"], t["why"] = score, ", ".join(w for w in why if w)
    ts.sort(key=lambda t: (t["done"], -t["score"]))
    return ts


def daily_new(d):
    run(
        "INSERT INTO daily_tasks VALUES(?,?,?,?,?,?,?,?)",
        (
            new_id("dt"),
            _today(),
            d["title"],
            0,
            int(d.get("importance", 2)),
            d.get("due", ""),
            d.get("minutes"),
            time.time(),
        ),
    )
    return {"ok": True}


def daily_set(tid, d):
    if "done" in d:
        run("UPDATE daily_tasks SET done=? WHERE id=?", (1 if d["done"] else 0, tid))
    if d.get("delete"):
        run("DELETE FROM daily_tasks WHERE id=?", (tid,))
    return {"ok": True}


def focus_start(label="", task_id=None):
    cur = one("SELECT * FROM focus WHERE ended IS NULL")
    if cur:
        return {"ok": False, "error": "a focus session is already running"}
    fid = new_id("fs")
    run("INSERT INTO focus(id,started,label,task_id) VALUES(?,?,?,?)", (fid, time.time(), label, task_id))
    return {"ok": True, "id": fid}


def focus_stop():
    cur = one("SELECT * FROM focus WHERE ended IS NULL")
    if not cur:
        return {"ok": False, "error": "no session running"}
    mins = max(1, round((time.time() - cur["started"]) / 60))
    run("UPDATE focus SET ended=?, minutes=? WHERE id=?", (time.time(), mins, cur["id"]))
    return {"ok": True, "minutes": mins}


def focus_state():
    week = time.time() - 7 * 86400
    days = rows(
        """SELECT date(started,'unixepoch','localtime') day, SUM(minutes) minutes, COUNT(*) sessions FROM focus
                   WHERE ended IS NOT NULL AND started>? GROUP BY day ORDER BY day""",
        (week,),
    )
    return {
        "current": one("SELECT * FROM focus WHERE ended IS NULL"),
        "week": days,
        "week_minutes": sum(d["minutes"] or 0 for d in days),
        "recent": rows("SELECT * FROM focus WHERE ended IS NOT NULL ORDER BY started DESC LIMIT 8"),
        "tasks_done_week": one("SELECT COUNT(*) n FROM daily_tasks WHERE done=1 AND created>?", (week,))["n"],
        "goals": rows("SELECT * FROM goals ORDER BY created"),
    }


def goal_new(title, target=""):
    run("INSERT INTO goals VALUES(?,?,?,0,?)", (new_id("gl"), title, target, time.time()))
    return {"ok": True}


def goal_progress(gid, pct):
    run("UPDATE goals SET progress=? WHERE id=?", (max(0, min(100, int(pct))), gid))
    return {"ok": True}


def goal_delete(gid):
    run("DELETE FROM goals WHERE id=?", (gid,))
    return {"ok": True}
