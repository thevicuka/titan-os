"""Health history: samples every minute (metrics) and every monitor tick (job state), so charts and analytics are real."""

import time

from . import adapters, notify
from .core import rows, run, setting


def sample():
    m = adapters.system_metrics()
    svc = adapters.services()
    wf = adapters.workflows()
    run(
        "INSERT INTO metrics VALUES(?,?,?,?,?,?,?,?)",
        (
            time.time(),
            m.get("mem", {}).get("used_pct"),
            (m.get("load") or [None])[0],
            m.get("disk", {}).get("used_pct"),
            m.get("battery", {}).get("pct"),
            sum(1 for s in svc if s["up"]),
            len(svc),
            sum(1 for w in wf if w["status"] == "failed"),
        ),
    )
    last = {
        r["label"]: r["status"]
        for r in rows("SELECT label, status FROM (SELECT label,status,MAX(ts) FROM wf_history GROUP BY label)")
    }
    for w in wf:
        if last.get(w["id"]) != w["status"]:
            run("INSERT INTO wf_history VALUES(?,?,?,?)", (time.time(), w["id"], w["status"], w["last_exit"]))
    run("DELETE FROM metrics WHERE ts<?", (time.time() - 14 * 86400,))
    a = setting("alerts")
    mem, dsk, bat = m.get("mem", {}).get("used_pct", 0), m.get("disk", {}).get("used_pct", 0), m.get("battery", {})
    if mem >= a["mem_pct"]:
        notify.notify("alert:mem", f"Memory at {mem}%", f"threshold {a['mem_pct']}%", "warn", "system")
    if dsk >= a["disk_pct"]:
        notify.notify("alert:disk", f"Disk at {dsk}%", "", "warn", "system")
    if bat and bat.get("power") == "battery" and bat.get("pct", 100) <= a["battery_pct"]:
        notify.notify("alert:battery", f"Battery at {bat['pct']}%", "on battery power", "warn", "system")
    streak = a["agent_fail_streak"]
    recent = [
        r["status"]
        for r in rows("SELECT status FROM tasks WHERE agent='titan-worker' ORDER BY created DESC LIMIT ?", (streak,))
    ]
    if len(recent) == streak and all(s == "failed" for s in recent):
        notify.notify("alert:worker-streak", f"Titan worker failed {streak} tasks in a row", "", "error", "queue")


def series(hours=24):
    since = time.time() - hours * 3600
    return rows("SELECT * FROM metrics WHERE ts>? ORDER BY ts", (since,))


def workflow_stats(days=14):
    since = time.time() - days * 86400
    out = {}
    for r in rows("SELECT label, status, exit_code, ts FROM wf_history WHERE ts>? ORDER BY ts", (since,)):
        o = out.setdefault(r["label"], {"transitions": 0, "failures": 0, "last_status": None, "last_change": None})
        o["transitions"] += 1
        o["failures"] += 1 if r["status"] == "failed" else 0
        o["last_status"], o["last_change"] = r["status"], r["ts"]
    return out


def loop():
    time.sleep(10)
    while True:
        try:
            sample()
        except Exception as exc:
            print("history error", exc, flush=True)
        time.sleep(60)
