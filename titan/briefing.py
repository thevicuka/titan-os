"""Daily intelligence briefing. Facts come only from connected sources and are listed separately from AI recommendations."""

import datetime
import json
import os
import subprocess
import time

from . import adapters, config, projects
from .core import new_id, one, publish, rows, run, setting


def facts(calendar=None):
    now = time.time()
    day = now - 86400
    f = {}
    d = projects.daily()
    f["priorities"] = [f"{t['title']}" + (f" ({t['why']})" if t["why"] else "") for t in d if not t["done"]][:6]
    f["deadlines"] = [f"{t['title']} due {t['due']}" for t in d if t["due"] and not t["done"]][:5]
    f["calendar"] = (
        [f"{e.get('start_txt', '')} {e.get('summary', '')}" for e in (calendar or {}).get("events", [])][:8]
        if (calendar or {}).get("ok")
        else ["Calendar not connected: no meetings included."]
    )
    tk = rows(
        "SELECT title,status,error FROM tasks WHERE COALESCE(completed,started,created)>? ORDER BY created DESC", (day,)
    )
    f["agent_activity"] = {
        "completed": [t["title"] for t in tk if t["status"] == "completed"][:6],
        "running": [t["title"] for t in tk if t["status"] == "running"][:6],
        "failed": [f"{t['title']}: {(t['error'] or '')[:60]}" for t in tk if t["status"] == "failed"][:6],
        "pending_approvals": [a["action"] for a in rows("SELECT action FROM approvals WHERE status='pending'")],
    }
    f["intelligence"] = [
        f"{i['headline']} ({i['source']})"
        for i in rows(
            "SELECT i.headline, s.name source FROM intel_items i LEFT JOIN intel_sources s ON s.id=i.source_id WHERE i.fetched>? ORDER BY i.relevance DESC LIMIT 6",
            (day,),
        )
    ]
    f["opportunities"] = [
        f"{o['title']} at {o['org']} ({o['location']})"
        for o in rows(
            "SELECT o.* FROM opportunities o LEFT JOIN opp_state s ON s.url=o.url WHERE COALESCE(s.status,'new')='new' ORDER BY o.discovered DESC LIMIT 5"
        )
    ]
    f["projects"] = [
        f"{p['name']}: {p['progress']}%" + (f", blocked: {', '.join(p['blockers'])}" if p["blockers"] else "")
        for p in projects.projects()
        if p["status"] != "done"
    ][:6]
    m = adapters.system_metrics()
    wf = adapters.workflows()
    lm = adapters.lmstudio_models()
    f["system"] = [
        f"Memory {m.get('mem', {}).get('used_pct', '?')}%, disk {m.get('disk', {}).get('used_pct', '?')}%",
        f"Local AI: {'up, ' + str(sum(1 for x in lm.get('models', []) if x['state'] == 'loaded')) + ' model(s) loaded' if lm['ok'] else 'DOWN'}",
        f"{sum(1 for w in wf if w['status'] == 'failed')} of {len(wf)} scheduled jobs failing",
    ]
    return f


def recommend(f):
    prompt = (
        f"You are {config.NAME}, {config.OWNER}'s chief of staff. From ONLY these verified facts, write 4 to 6 short, concrete recommended next actions for today, "
        "most important first. One line each, no preamble. Do not invent facts.\n\nFACTS:\n"
        + json.dumps(f, indent=1)[:6000]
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
            timeout=90,
            env=env,
            cwd=str(config.cli_cwd()),
        )
        out = r.stdout.strip()
        if out:
            return out
    except Exception:
        pass
    return "(AI recommendations unavailable: Claude CLI did not respond. The facts above are still accurate.)"


def generate(trigger="manual", calendar=None):
    f = facts(calendar)
    bid = new_id("brf")
    run("INSERT INTO briefings VALUES(?,?,?,?,?,?)", (bid, time.time(), "daily", json.dumps(f), recommend(f), trigger))
    publish("briefing.generated", id=bid, trigger=trigger)
    return get(bid)


def get(bid):
    b = one("SELECT * FROM briefings WHERE id=?", (bid,))
    if b:
        b["facts"] = json.loads(b["facts"])
    return b


def list_():
    return rows("SELECT id, ts, trigger FROM briefings ORDER BY ts DESC LIMIT 30")


def export_md(bid):
    b = get(bid)
    if not b:
        return None
    d = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "briefs")
    os.makedirs(d, exist_ok=True)
    day = datetime.datetime.fromtimestamp(b["ts"]).strftime("%Y-%m-%d_%H%M")
    lines = [f"# Titan briefing {day}", "", "## Verified facts (from connected sources)"]
    for k, v in b["facts"].items():
        lines.append(f"### {k.replace('_', ' ').title()}")
        if isinstance(v, dict):
            for kk, vv in v.items():
                lines.append(f"- **{kk}**: " + ("; ".join(vv) if isinstance(vv, list) and vv else "none"))
        else:
            lines += [f"- {x}" for x in v] or ["- none"]
    lines += ["", "## AI-generated recommendations (not verified facts)", b["recommendations"]]
    path = os.path.join(d, f"briefing-{day}.md")
    open(path, "w").write("\n".join(lines))
    return path


def loop(get_calendar):
    time.sleep(45)
    while True:
        try:
            cfg = setting("briefing")
            now = datetime.datetime.now()
            today_start = datetime.datetime.combine(now.date(), datetime.time(cfg["hour"])).timestamp()
            if (
                cfg["auto"]
                and now.timestamp() >= today_start
                and not one("SELECT id FROM briefings WHERE ts>=?", (today_start,))
            ):
                generate("scheduled", get_calendar())
        except Exception as exc:
            print("briefing error", exc, flush=True)
        time.sleep(300)
