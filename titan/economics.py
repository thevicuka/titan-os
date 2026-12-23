"""AI economics from real sources only:
 - cloud tokens: Claude Code transcripts (~/.claude/projects/**/*.jsonl), exact token counts reported by the API
 - local tokens: Titan routing_log (LM Studio usage)
Dollar figures appear only for models whose price YOU entered (Settings), and are labelled estimates. Never billing data."""

import json
import time
from pathlib import Path

from .core import db, one, rows, run, setting

ROOT = Path.home() / ".claude/projects"
STATE = {"scanning": False, "last": None}


def scan(limit_files=400):
    """Incremental: only new/changed transcripts. Aggregates per day/model/project."""
    if STATE["scanning"] or not ROOT.exists():
        return 0
    STATE["scanning"] = True
    done = 0
    try:
        known = {r["path"]: (r["mtime"], r["size"]) for r in rows("SELECT * FROM usage_files")}
        files = sorted(ROOT.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        for f in files:
            st = f.stat()
            if known.get(str(f)) == (st.st_mtime, st.st_size):
                continue
            if done >= limit_files:
                break
            proj = f.parent.name.replace(str(Path.home()).replace("/", "-") + "-", "").replace("-", "/")[:60] or "home"
            agg = {}
            seen = set()
            try:
                with open(f, errors="ignore") as fh:
                    for line in fh:
                        if '"usage"' not in line:
                            continue
                        try:
                            d = json.loads(line)
                        except ValueError:
                            continue
                        m = d.get("message") or {}
                        u = m.get("usage")
                        if not u or not m.get("model") or m["model"].startswith("<"):
                            continue
                        mid = m.get("id") or d.get("uuid")
                        if mid in seen:
                            continue
                        seen.add(mid)
                        day = (d.get("timestamp") or "")[:10]
                        a = agg.setdefault((day, m["model"]), [0, 0, 0, 0, 0])
                        a[0] += u.get("input_tokens", 0)
                        a[1] += u.get("output_tokens", 0)
                        a[2] += u.get("cache_read_input_tokens", 0)
                        a[3] += u.get("cache_creation_input_tokens", 0)
                        a[4] += 1
            except Exception:
                continue
            c = db()
            c.execute(
                "DELETE FROM usage_f WHERE path=?", (str(f),)
            )  # re-scan replaces this file's contribution exactly
            for (day, model), a in agg.items():
                c.execute("INSERT INTO usage_f VALUES(?,?,?,?,?,?,?,?,?)", (str(f), day, model, proj, *a[:4], a[4]))
            c.execute("INSERT OR REPLACE INTO usage_files VALUES(?,?,?)", (str(f), st.st_mtime, st.st_size))
            c.commit()
            done += 1
        STATE["last"] = time.time()
    finally:
        STATE["scanning"] = False
    return done


def rebuild():
    run("DELETE FROM usage_f")
    run("DELETE FROM usage_files")
    return scan(100000)


def report(days=30):
    since = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
    prices = setting("prices")  # {"model": {"in": $/Mtok, "out": $/Mtok}} entered by the user
    by_model = rows(
        """SELECT model, SUM(input) input, SUM(output) output, SUM(cache_read) cache_read, SUM(cache_write) cache_write, SUM(msgs) msgs
                       FROM usage_f WHERE day>=? GROUP BY model ORDER BY output DESC""",
        (since,),
    )
    for m in by_model:
        p = prices.get(m["model"])
        m["est_usd"] = round((m["input"] * p["in"] + m["output"] * p["out"]) / 1e6, 2) if p else None
    by_day = rows(
        "SELECT day, SUM(input+output) tokens, SUM(output) output FROM usage_f WHERE day>=? GROUP BY day ORDER BY day",
        (since,),
    )
    by_proj = rows(
        "SELECT project, SUM(input+output) tokens, SUM(msgs) msgs FROM usage_f WHERE day>=? GROUP BY project ORDER BY tokens DESC LIMIT 12",
        (since,),
    )
    local = one(
        "SELECT COUNT(*) n, COALESCE(SUM(tokens),0) t FROM routing_log WHERE selected LIKE 'local:%' AND ts>?",
        (time.time() - days * 86400,),
    )
    cloud = one(
        "SELECT COUNT(*) n FROM routing_log WHERE selected LIKE 'claude:%' AND ts>?", (time.time() - days * 86400,)
    )
    fb = one("SELECT COUNT(*) n FROM routing_log WHERE fallback IS NOT NULL AND ts>?", (time.time() - days * 86400,))
    tot = one("SELECT COALESCE(SUM(input+output),0) t FROM usage_f WHERE day>=?", (since,))["t"]
    half = time.strftime("%Y-%m-%d", time.localtime(time.time() - 7 * 86400))
    last7 = one("SELECT COALESCE(SUM(input+output),0) t FROM usage_f WHERE day>=?", (half,))["t"]
    prev7 = one(
        "SELECT COALESCE(SUM(input+output),0) t FROM usage_f WHERE day>=? AND day<?",
        (time.strftime("%Y-%m-%d", time.localtime(time.time() - 14 * 86400)), half),
    )["t"]
    priced = [m["est_usd"] for m in by_model if m["est_usd"] is not None]
    return {
        "days": days,
        "source": "Claude Code transcripts (exact token counts reported by the API). No provider billing API is connected.",
        "total_tokens": tot,
        "by_model": by_model,
        "by_day": by_day,
        "by_project": by_proj,
        "est_usd_priced_models": round(sum(priced), 2) if priced else None,
        "prices_set": sorted(prices),
        "week_over_week": {
            "last7": last7,
            "prev7": prev7,
            "change_pct": round(100 * (last7 - prev7) / prev7) if prev7 else None,
        },
        "titan_router": {
            "local_requests": local["n"],
            "local_tokens": local["t"],
            "claude_requests": cloud["n"],
            "fallbacks": fb["n"],
        },
        "scanning": STATE["scanning"],
        "last_scan": STATE["last"],
    }


def loop():
    time.sleep(30)
    while True:
        try:
            scan()
        except Exception as exc:
            print("usage scan error", exc, flush=True)
        time.sleep(600)
