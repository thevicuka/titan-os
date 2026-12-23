"""Persistence (sqlite), event bus, settings. One DB file: <TITAN_DATA_DIR>/titan.db (default data/titan.db)."""

import json
import sqlite3
import threading
import time
import uuid

from . import config

DB_PATH = config.DATA_DIR / "titan.db"
_local = threading.local()
_emit_hook = [None]  # server.py sets this so events reach the SSE stream

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, source TEXT, severity TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, title TEXT, description TEXT, origin TEXT, agent TEXT, priority TEXT,
  status TEXT, created REAL, started REAL, completed REAL, workflow TEXT, category TEXT, output TEXT, error TEXT,
  model TEXT, route_reason TEXT, attempts INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS approvals(id TEXT PRIMARY KEY, task_id TEXT, requester TEXT, action TEXT, category TEXT, reason TEXT,
  context TEXT, outcome TEXT, consequences TEXT, payload TEXT, status TEXT, created REAL, decided_at REAL, decided_by TEXT);
CREATE TABLE IF NOT EXISTS routing_log(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, task_id TEXT, task TEXT, selected TEXT,
  reason TEXT, fallback TEXT, result TEXT, latency REAL, tokens INTEGER);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS ev_ts ON events(ts);
CREATE TABLE IF NOT EXISTS intel_sources(id TEXT PRIMARY KEY, name TEXT, url TEXT, category TEXT, kind TEXT, enabled INTEGER DEFAULT 1, last_fetch REAL, last_error TEXT);
CREATE TABLE IF NOT EXISTS intel_items(id TEXT PRIMARY KEY, source_id TEXT, headline TEXT, url TEXT, published TEXT, category TEXT, summary TEXT,
  why TEXT, relevance REAL, read INTEGER DEFAULT 0, bookmarked INTEGER DEFAULT 0, saved INTEGER DEFAULT 0, fetched REAL);
CREATE TABLE IF NOT EXISTS opp_state(url TEXT PRIMARY KEY, status TEXT, notes TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS opportunities(url TEXT PRIMARY KEY, title TEXT, org TEXT, category TEXT, location TEXT, kind TEXT, pay TEXT, deadline TEXT,
  discovered TEXT, verification TEXT, agent TEXT, manual INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS kfiles(path TEXT PRIMARY KEY, mtime REAL, size INTEGER, title TEXT, chars INTEGER, indexed REAL, error TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS kfts USING fts5(path UNINDEXED, title, body, tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS briefings(id TEXT PRIMARY KEY, ts REAL, kind TEXT, facts TEXT, recommendations TEXT, trigger TEXT);
CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, key TEXT, severity TEXT, title TEXT, body TEXT, source TEXT, read INTEGER DEFAULT 0, count INTEGER DEFAULT 1);
CREATE INDEX IF NOT EXISTS notif_key ON notifications(key, ts);
CREATE TABLE IF NOT EXISTS tool_calls(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, tool TEXT, args TEXT, source TEXT, status TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS chat(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, role TEXT, text TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS job_runs(id TEXT PRIMARY KEY, ts REAL, job TEXT, name TEXT, actor TEXT, asked TEXT, pid INTEGER, log TEXT,
  snapshot TEXT, status TEXT, undone REAL, note TEXT);
CREATE TABLE IF NOT EXISTS metrics(ts REAL, mem_pct REAL, load1 REAL, disk_pct REAL, battery REAL, svc_up INTEGER, svc_total INTEGER, wf_failed INTEGER);
CREATE TABLE IF NOT EXISTS wf_history(ts REAL, label TEXT, status TEXT, exit_code INTEGER);
CREATE TABLE IF NOT EXISTS usage_files(path TEXT PRIMARY KEY, mtime REAL, size INTEGER);
DROP TABLE IF EXISTS usage_daily;
CREATE TABLE IF NOT EXISTS usage_f(path TEXT, day TEXT, model TEXT, project TEXT, input INTEGER, output INTEGER, cache_read INTEGER, cache_write INTEGER, msgs INTEGER, PRIMARY KEY(path, day, model));
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, name TEXT, description TEXT, status TEXT, priority TEXT, objectives TEXT, deadline TEXT, agent TEXT, docs TEXT, created REAL);
CREATE TABLE IF NOT EXISTS ptasks(id TEXT PRIMARY KEY, project_id TEXT, title TEXT, kind TEXT, status TEXT, due TEXT, agent TEXT, titan_task TEXT, blocked INTEGER DEFAULT 0, created REAL, done REAL);
CREATE TABLE IF NOT EXISTS daily_tasks(id TEXT PRIMARY KEY, day TEXT, title TEXT, done INTEGER DEFAULT 0, importance INTEGER DEFAULT 2, due TEXT, minutes INTEGER, created REAL);
CREATE TABLE IF NOT EXISTS focus(id TEXT PRIMARY KEY, started REAL, ended REAL, minutes INTEGER, label TEXT, task_id TEXT);
CREATE TABLE IF NOT EXISTS ideas(id TEXT PRIMARY KEY, ts REAL, title TEXT, problem TEXT, audience TEXT, idea TEXT, success TEXT, questions TEXT, submitter TEXT, source TEXT, status TEXT, scope_md TEXT, scope_error TEXT, scoped_at REAL, num INTEGER);
CREATE TABLE IF NOT EXISTS goals(id TEXT PRIMARY KEY, title TEXT, target TEXT, progress INTEGER DEFAULT 0, created REAL);
"""


def db():
    c = getattr(_local, "c", None)
    if c is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(DB_PATH, timeout=10)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        _local.c = c
    return c


def close_db():
    """Release this thread's connection. Request threads are one-shot; leaving theirs open leaks file handles until
    the process hits its limit (256 under launchd) and every query then fails with 'unable to open database file'."""
    c = getattr(_local, "c", None)
    if c is not None:
        _local.c = None
        try:
            c.close()
        except Exception:
            pass


def rows(sql, args=()):
    return [dict(r) for r in db().execute(sql, args).fetchall()]


def one(sql, args=()):
    r = db().execute(sql, args).fetchone()
    return dict(r) if r else None


def run(sql, args=()):
    c = db()
    cur = c.execute(sql, args)
    c.commit()
    return cur


def new_id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def publish(kind, source="titan", severity="info", **data):
    """Record + broadcast an event (agent.started, task.failed, approval.requested, ...)."""
    ts = time.time()
    cur = run(
        "INSERT INTO events(ts,kind,source,severity,data) VALUES(?,?,?,?,?)",
        (ts, kind, source, severity, json.dumps(data, default=str)),
    )
    ev = {"id": cur.lastrowid, "ts": ts, "kind": kind, "source": source, "severity": severity, "data": data}
    if _emit_hook[0]:
        try:
            _emit_hook[0]("event", ev=ev)
        except Exception:
            pass
    try:
        from . import notify

        notify.from_event(ev)
    except Exception:
        pass
    return ev


def recent_events(limit=60, kind_prefix=None):
    sql, args = "SELECT * FROM events", []
    if kind_prefix:
        sql += " WHERE kind LIKE ?"
        args.append(kind_prefix + "%")
    out = rows(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))
    for e in out:
        e["data"] = json.loads(e["data"] or "{}")
    return out


DEFAULTS = {
    # permission level per action category: 1 read-only, 2 run without approval, 3 require approval, 4 restricted (never)
    # Default policy: routine things the owner asks for run at once. Finance, account changes and sensitive data need approval.
    # Deletion stays gated because it cannot be undone. Change any of these in Settings (console) or POST /api/v2/settings. Posting to team channels is gated separately by tools.auto_slack_channel.
    # "automation" tasks get a shell (the operator): they wait for your approval unless you lower it in Settings.
    "permissions": {
        "automation": 3,
        "research": 2,
        "file_write_briefs": 2,
        "file_modification": 2,
        "file_deletion": 3,
        "external_communication": 2,
        "email": 2,
        "external_services": 2,
        "account_changes": 3,
        "sensitive_system": 3,
        "financial": 3,
        "purchases": 3,
    },
    # router preferences
    "router": {
        "order": ["local", "claude", "openai"],
        "local_max_words": 80,
        "allow_cloud": True,
        "cost_preference": "low",
        "restricted": [],
        # Local model Titan prefers for voice/chat and simple tasks. Change it any time from the Models page or via
        # POST /api/v2/settings {"router": {"local_model": "<id>"}}; "" means "use whichever model is loaded".
        "local_model": config.LOCAL_MODEL,
    },
    "limits": {"task_timeout_s": 240, "max_attempts": 2, "paused": False},
    "ui": {"hidden_agents": [], "widgets": {}},
    "knowledge": {"dirs": [str(config.BRIEFS_DIR)] + config.EXTRA_KNOWLEDGE_DIRS},
    "intel": {
        "topics": [
            "agent",
            "llm",
            "claude",
            "anthropic",
            "openai",
            "local model",
            "lm studio",
            "mcp",
            "product management",
            "startup",
            "saas",
        ],
        "interval_min": 45,
        "importance_threshold": 0.6,
        "notify": True,
    },
    "briefing": {"hour": 8, "auto": True},
    "notify": {"os": True, "min_severity": "warn"},
    # standing instructions: what Titan may do the moment the owner asks (no second approval click)
    "tools": {
        "auto_slack_dm": True,
        "auto_google_doc": True,
        "auto_slack_channel": False,
        "approve_by_voice": True,
        "auto_per_10min": 8,
    },
    "proactive": {"on": True, "speak": True, "quiet_start": 21, "quiet_end": 8, "min_gap_s": 90},
    "integrations": {"slack": {"env_path": ""}},
    "alerts": {"mem_pct": 92, "disk_pct": 92, "battery_pct": 15, "agent_fail_streak": 3},
    "prices": {},
    # Project automations Titan should know about even when no launchd/cron entry schedules them. Example:
    # {"projects": [{"name": "My project", "dir": "~/code/my-project", "jobs": [
    #     {"id": "weekly-digest", "name": "Weekly digest", "schedule": "Mondays 9:00", "command": "scripts/digest.sh",
    #      "logs": "logs/*digest*.log", "undo_files": ["state/seen.json"]}]}]}
    # "undo_files" are copied before each run and put back by "undo". Set it with POST /api/v2/settings {"jobs": {...}}.
    "jobs": {"projects": []},
}


def setting(key):
    r = one("SELECT value FROM kv WHERE key=?", (key,))
    base = json.loads(json.dumps(DEFAULTS.get(key, {})))
    if r:
        base.update(json.loads(r["value"]))
    return base


def set_setting(key, value):
    cur = setting(key)
    cur.update(value)
    run(
        "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(cur)),
    )
    publish("settings.changed", key=key)
    return cur
