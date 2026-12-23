"""Proactive Titan: notices real events and tells the owner, instead of waiting to be asked.
Signals (all real): a new approval, a coding-agent session that just finished (with what it did), a Titan task that finished or failed,
a scheduled job that just started failing. Speaks on the Mac when idle and outside quiet hours; always lands in the conversation log
(so the phone shows it too). Nothing is announced about old state at startup: the first scan only records what already exists."""

import os
import subprocess
import time

from . import adapters, config, tools
from .core import publish, rows, setting

ANNOUNCE_FN = [None]  # server sets: fn(text, speak_it) -> None
STATE_FN = [None]  # server sets: fn() -> mode string
SEEN = {"approvals": set(), "tasks": set(), "ao": {}, "wf": {}, "opps": set(), "intel": set(), "init": False}
QUEUE = []  # [(ts, text)]
LAST = [0.0]


def _summarise(name, update):
    update = (update or "").strip()
    if len(update) < 220:
        return update
    prompt = (
        f"In ONE spoken sentence (max 30 words), say what the coding agent '{name}' just finished, from this final message only. "
        "No preamble, no markdown.\n\n" + update[:2500]
    )
    env = dict(os.environ, CLAUDE_CODE_DISABLE_CLAUDE_MDS="1", CLAUDE_CODE_DISABLE_AUTO_MEMORY="1")
    try:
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
                "--strict-mcp-config",
                "--allowedTools",
                "",
                "--output-format",
                "text",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
            cwd=str(config.cli_cwd()),
        )
        if r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return update[:200].rsplit(" ", 1)[0] + "…"


def scan():
    new = []
    recent_user = time.time() - tools.CONTEXT.get("ts", 0) < 120
    # approvals
    for a in rows("SELECT id, action, created FROM approvals WHERE status='pending'"):
        if a["id"] not in SEEN["approvals"]:
            SEEN["approvals"].add(a["id"])
            if SEEN["init"] and not recent_user:
                new.append((f"New approval waiting for you: {a['action']}.", False))
    # titan tasks
    for t in rows(
        "SELECT id,title,status,output,error FROM tasks WHERE status IN ('completed','failed') ORDER BY COALESCE(completed,created) DESC LIMIT 15"
    ):
        if t["id"] not in SEEN["tasks"]:
            SEEN["tasks"].add(t["id"])
            if SEEN["init"]:
                body = (t["output"] or "").strip().replace("\n", " ")
                new.append(
                    (
                        f"My worker finished “{t['title'][:70]}”: {body[:180]}"
                        if t["status"] == "completed"
                        else f"A task failed: “{t['title'][:70]}”. {(t['error'] or '')[:120]}",
                        False,
                    )
                )
    # coding agents finishing (ao sessions: running -> idle/completed)
    try:
        ag = adapters.ao_agents()
        for a in ag.get("agents", []):
            for e in a.get("executions", []):
                if e.get("terminated") is False and adapters._age_h(e["updated_at"]) > 24:
                    continue
                prev, cur = SEEN["ao"].get(e["id"]), e["status"]
                SEEN["ao"][e["id"]] = cur
                if SEEN["init"] and prev == "running" and cur in ("idle", "completed", "awaiting_input"):
                    word = "needs your input" if cur == "awaiting_input" else "just finished"
                    new.append(
                        (
                            f"{a['name']} session “{(e['title'] or e['id'])[:50]}” {word}. {_summarise(e['title'], e.get('update'))}",
                            cur == "awaiting_input",
                        )
                    )
    except Exception:
        pass
    # jobs that just started failing
    try:
        for w in adapters.workflows():
            prev = SEEN["wf"].get(w["id"])
            SEEN["wf"][w["id"]] = w["status"]
            if SEEN["init"] and prev and prev != "failed" and w["status"] == "failed":
                d = w.get("diagnosis") or {}
                new.append(
                    (
                        f"The job {w['id'].replace('com.', '')} just started failing: {d.get('title') or w.get('error') or 'unknown cause'}.",
                        False,
                    )
                )
    except Exception:
        pass
    # new roles found for the owner
    try:
        fresh = []
        for o in rows(
            "SELECT o.url, o.title, o.org FROM opportunities o LEFT JOIN opp_state s ON s.url=o.url WHERE COALESCE(s.status,'new')='new'"
        ):
            if o["url"] not in SEEN["opps"]:
                SEEN["opps"].add(o["url"])
                fresh.append(o)
        if SEEN["init"] and fresh:
            names = ", and ".join(
                f"{o['title'][:60]} at {o['org']}" if o["org"] else o["title"][:60] for o in fresh[:2]
            )
            more = f", plus {len(fresh) - 2} more" if len(fresh) > 2 else ""
            new.append(
                (
                    "I found "
                    + (f"{len(fresh)} new roles" if len(fresh) > 1 else "a new role")
                    + f": {names}{more}. Want the details?",
                    True,
                )
            )
        # new industry intelligence on the owner's topics
        thr = float(setting("intel").get("importance_threshold", 0.6))
        items = []
        for i in rows(
            "SELECT i.id, i.headline, i.relevance, s.name src FROM intel_items i LEFT JOIN intel_sources s ON s.id=i.source_id "
            "WHERE i.read=0 ORDER BY i.fetched DESC LIMIT 60"
        ):
            if i["id"] not in SEEN["intel"]:
                SEEN["intel"].add(i["id"])
                if (i["relevance"] or 0) >= thr:
                    items.append(i)
        if SEEN["init"] and items:
            top = max(items, key=lambda x: x["relevance"] or 0)
            new.append(
                (
                    f"{len(items)} new item{'s' if len(items) > 1 else ''} on your topics. Top one: {top['headline'][:110]}, from {top['src'] or 'your feeds'}. Want me to go through "
                    f"{'them' if len(items) > 1 else 'it'}?",
                    True,
                )
            )
    except Exception:
        pass
    SEEN["init"] = True
    return new


def _quiet(cfg):
    h = time.localtime().tm_hour
    a, b = int(cfg.get("quiet_start", 21)), int(cfg.get("quiet_end", 8))
    return (h >= a or h < b) if a > b else (a <= h < b)


def tick():
    cfg = setting("proactive")
    items = scan()
    now = time.time()
    if cfg.get("on", True):
        QUEUE.extend((now, t, f) for t, f in items)
    QUEUE[:] = [
        (ts, t, f) for ts, t, f in QUEUE if now - ts < 1800
    ]  # stale news is dropped, never read out hours later
    if not QUEUE or not ANNOUNCE_FN[0]:
        return
    mode = STATE_FN[0]() if STATE_FN[0] else "idle"
    hold = cfg.get(
        "wait_for_greeting", True
    )  # news is logged silently and told to the owner only after they say "hi Titan"
    speak_ok = (
        (not hold)
        and cfg.get("speak", True)
        and not _quiet(cfg)
        and mode == "idle"
        and now - LAST[0] >= int(cfg.get("min_gap_s", 90))
    )
    log_only = hold or now - QUEUE[0][0] > 600  # waited long enough: put it in the log silently
    if speak_ok or log_only:
        chunk = QUEUE[:3]
        del QUEUE[:3]
        batch = [t for _, t, _f in chunk]
        text = batch[0] if len(batch) == 1 else "Quick update. " + " ".join(batch)
        LAST[0] = now
        ANNOUNCE_FN[0](text, speak_ok, any(f for _, _t, f in chunk))
        publish("titan.proactive", source="titan", severity="info", summary=text[:200])


def loop():
    while True:
        try:
            tick()
        except Exception as exc:
            print("proactive:", exc, flush=True)
        time.sleep(20)
