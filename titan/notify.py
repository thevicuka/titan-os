"""Notifications: severity, dedupe (same key within the window bumps a counter instead of re-alerting), read state, OS toast."""

import subprocess
import time

from .core import one, rows, run, setting

SEV = {"info": 0, "warn": 1, "error": 2}
DEDUPE_S = 6 * 3600


def notify(key, title, body="", severity="warn", source="titan"):
    """Returns True if a new notification was created (False = duplicate suppressed)."""
    prev = one("SELECT id FROM notifications WHERE key=? AND ts>? ORDER BY id DESC", (key, time.time() - DEDUPE_S))
    if prev:
        run("UPDATE notifications SET count=count+1 WHERE id=?", (prev["id"],))
        return False
    run(
        "INSERT INTO notifications(ts,key,severity,title,body,source) VALUES(?,?,?,?,?,?)",
        (time.time(), key, severity, title, body, source),
    )
    cfg = setting("notify")
    if cfg.get("os") and SEV.get(severity, 0) >= SEV.get(cfg.get("min_severity", "warn"), 1):
        try:
            t = title.replace('"', "'")[:80]
            subprocess.Popen(
                [
                    "osascript",
                    "-e",
                    f'display notification "{body.replace(chr(34), chr(39))[:140]}" with title "Titan: {t}"',
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
    return True


def list_(limit=60):
    return {
        "items": rows("SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (limit,)),
        "unread": one("SELECT COUNT(*) n FROM notifications WHERE read=0")["n"],
    }


def mark(nid=None):
    run("UPDATE notifications SET read=1" + (" WHERE id=?" if nid else ""), (nid,) if nid else ())


# event -> notification rules. Only meaningful transitions notify; plain info events never do.
def from_event(ev):
    k, d, src = ev["kind"], ev["data"], ev["source"]
    if k == "service.down":
        notify(f"svc:{src}", f"{src} is unavailable", "A local service stopped responding.", "error", src)
    elif k == "workflow.failed":
        notify(f"wf:{src}", f"Scheduled job failing: {src}", f"last state {d.get('state')}", "warn", src)
    elif k == "agent.failed":
        notify(f"agent:{src}", f"Agent {src} reported a failure", "", "warn", src)
    elif k == "approval.requested":
        notify(f"appr:{d.get('approval')}", "Approval needed", d.get("action", ""), "warn", src)
    elif k == "system.warning":
        notify(f"sys:{d.get('message')}", "System warning", d.get("message", ""), "warn", "system")
    elif k == "model.fallback":
        notify(f"fb:{d.get('task')}", "Model fallback used", d.get("reason", ""), "info", "router")
    elif k == "task.failed" and d.get("error") and "approval rejected" not in str(d.get("error")):
        notify(f"task:{d.get('task')}", "Task failed", str(d.get("error"))[:140], "warn", "queue")
