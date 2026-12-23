"""Titan tools: the things the brain can DO, not just say.

Every tool is registered once here with a kind:
  read      runs immediately, no side effects (search, status, read-only lookups)
  local     runs immediately, only changes Titan's own state (queue a task, save a brief), always audited
  external  changes the outside world (Slack message, Google Doc). NEVER runs on the model's say-so:
            the call becomes a pending approval showing the exact content, and only the owner's approve click
            (HUD, console or phone) executes it. Floor is permission level 3 even if settings say lower.
Tokens are read from their owner's .env at call time, held in memory, never logged, returned or put in prompts.
Adding a tool = one @tool block; the MCP server (mcp_server.py) and the approval flow pick it up automatically."""

import datetime
import json
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

from . import adapters, knowledge, projects, tasks
from . import config as cfg
from .core import new_id, one, publish, rows, run, setting

HERE = Path(__file__).resolve().parent.parent
BRIEFS = cfg.BRIEFS_DIR
OWNER = cfg.OWNER
TOOLS = {}
CONTEXT = {"user_text": "", "source": "", "ts": 0.0}  # set by the server for each question the owner asks
USER_SOURCES = ("voice", "phone")
_auto_times = []


def tool(name, desc, props=None, required=(), kind="read", category="research", describe=None):
    def deco(fn):
        TOOLS[name] = {
            "name": name,
            "description": desc.replace("{OWNER}", OWNER),
            "kind": kind,
            "category": category,
            "describe": describe,
            "schema": {
                "type": "object",
                "properties": json.loads(json.dumps(props or {}).replace("{OWNER}", OWNER)),
                "required": list(required),
            },
            "fn": fn,
        }
        return fn

    return deco


class ToolError(Exception):
    def __init__(self, msg=""):
        super().__init__(str(msg).replace("{OWNER}", OWNER))


# ------------------------------------------------------------------ audit
def _audit(name, args, source, status, result=""):
    run(
        "INSERT INTO tool_calls(ts,tool,args,source,status,result) VALUES(?,?,?,?,?,?)",
        (time.time(), name, json.dumps(args)[:4000], source, status, str(result)[:2000]),
    )


def _check_args(t, args):
    sch = t["schema"]
    for r in sch["required"]:
        if args.get(r) in (None, ""):
            raise ToolError(f"missing required argument: {r}")
    for k, v in list(args.items()):
        spec = sch["properties"].get(k)
        if spec is None:
            args.pop(k)
        elif spec.get("type") == "integer":
            args[k] = int(v)
        elif spec.get("type") == "string":
            args[k] = str(v)
    return args


def _auto_ok(t, extra, source):
    """Standing instruction: what the owner asks for in their own words runs at once. Channels/others stay gated unless they flip it."""
    cfg = setting("tools")
    if source not in USER_SOURCES or time.time() - CONTEXT.get("ts", 0) > 300:
        return False  # only on the back of a live request from the owner, never from background work
    # The owner's own words must ask for this kind of action. Text the brain read elsewhere (a web page, a feed, a file)
    # can steer the model, but it cannot put words in the owner's mouth, so an injected "DM this to ..." still asks first.
    said = CONTEXT.get("user_text", "")
    if not AUTO_INTENT.get(t["name"], re.compile(r"(?!)")).search(said):
        return False
    ok = False
    if t["name"] == "slack_send_message":
        ok = (
            cfg.get("auto_slack_dm", True)
            if str(extra.get("_target", "X"))[0] in "UWD"
            else cfg.get("auto_slack_channel", False)
        )
    elif t["name"] == "create_google_doc":
        ok = cfg.get("auto_google_doc", True)
    if not ok:
        return False
    now = time.time()
    _auto_times[:] = [x for x in _auto_times if now - x < 600]
    if len(_auto_times) >= int(cfg.get("auto_per_10min", 8)):
        return False  # runaway guard: fall back to asking
    _auto_times.append(now)
    return True


AUTO_INTENT = {
    "slack_send_message": re.compile(r"\b(slack|dm|message|msg|text|ping|send|tell|let \w+ know|remind)\b", re.I),
    "create_google_doc": re.compile(r"\b(google doc|doc|document|drive)\b", re.I),
}


def listing():
    return [
        {
            "name": t["name"],
            "description": t["description"]
            + (f" [needs {OWNER}'s approval before it happens]" if t["kind"] == "external" else ""),
            "inputSchema": t["schema"],
        }
        for t in TOOLS.values()
    ]


def call(name, args, source="brain"):
    """Entry point for the brain. Returns a dict the model can read: ok/result, or status=pending_approval."""
    t = TOOLS.get(name)
    if not t:
        return {"ok": False, "error": f"unknown tool {name}"}
    try:
        args = _check_args(t, dict(args or {}))
        if t["kind"] == "external":
            if tasks.level_for(t["category"]) >= 4:
                _audit(name, args, source, "restricted")
                return {"ok": False, "error": f"{t['category']} is restricted in Titan settings"}
            action, context, outcome, conseq, payload_extra = t["describe"](args)
            if _auto_ok(t, payload_extra, source):
                res = t["fn"](**args, **{k: v for k, v in payload_extra.items() if k.startswith("_")})
                _audit(name, args, source, "auto_executed", res)
                publish("tool.executed", source=name, severity="info", summary=str(res)[:200], auto=True)
                return {"ok": True, "result": str(res) + f" (done immediately because {OWNER} asked for it)"}
            aid = tasks.request_approval(
                None,
                "titan",
                action,
                t["category"],
                f"You asked Titan to do this ({source}).",
                context,
                outcome,
                conseq,
                {"op": "tool_exec", "tool": name, "args": args, **payload_extra},
            )
            _audit(name, args, source, "pending_approval", aid)
            return {
                "ok": True,
                "status": "pending_approval",
                "approval_id": aid,
                "message": f"NOT done yet. It is waiting for {OWNER}'s approval (HUD Approve tab, console Approvals, or the phone Approve tab). "
                "Say exactly what will happen and that it must be approved first.",
            }
        res = t["fn"](**args)
        _audit(name, args, source, "ok", json.dumps(res)[:500] if not isinstance(res, str) else res)
        return {"ok": True, "result": res}
    except ToolError as exc:
        _audit(name, args or {}, source, "error", exc)
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        _audit(name, args or {}, source, "error", f"{type(exc).__name__}: {exc}")
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}


def execute_approved(payload, approval_id=""):
    """Called by tasks.decide() AFTER the owner approved. Runs the stored call (args frozen at request time)."""
    t = TOOLS.get(payload.get("tool"))
    if not t:
        return {"ok": False, "error": "tool no longer exists"}
    args = payload.get("args") or {}
    try:
        res = t["fn"](**{**args, **{k: v for k, v in payload.items() if k.startswith("_")}})
        _audit(t["name"], args, f"approved:{approval_id}", "ok", res if isinstance(res, str) else json.dumps(res)[:500])
        publish("tool.executed", source=t["name"], severity="info", approval=approval_id, summary=str(res)[:200])
        return {"ok": True, "result": res}
    except Exception as exc:
        msg = f"{type(exc).__name__}: {exc}"[:300]
        _audit(t["name"], args, f"approved:{approval_id}", "error", msg)
        publish("tool.failed", source=t["name"], severity="error", approval=approval_id, error=msg)
        return {"ok": False, "error": msg}


# ------------------------------------------------------------------ Slack adapter
def _slack_env():
    """The Slack token: SLACK_USER_TOKEN / SLACK_BOT_TOKEN in Titan's .env, or in another app's .env file
    (TITAN_SLACK_ENV_FILE, or the integrations.slack.env_path setting)."""
    if cfg.SLACK_TOKEN:
        return cfg.SLACK_TOKEN
    p = (setting("integrations") or {}).get("slack", {}).get("env_path") or (
        str(cfg.SLACK_ENV_FILE) if cfg.SLACK_ENV_FILE else ""
    )
    v = {}
    if p:
        for line in (
            Path(os.path.expanduser(p)).read_text(errors="replace").splitlines()
            if Path(os.path.expanduser(p)).is_file()
            else []
        ):
            k, _, val = line.strip().partition("=")
            v[k.strip()] = val.strip().strip("'\"")
    tok = v.get("SLACK_USER_TOKEN") or v.get("SLACK_BOT_TOKEN")
    if not tok:
        raise ToolError("Slack is not connected: set SLACK_USER_TOKEN in Titan's .env (see docs/INTEGRATIONS.md).")
    return tok


def _slack(method, payload=None, get=False):
    tok = _slack_env()
    url = f"https://slack.com/api/{method}"
    data = None
    headers = {"Authorization": f"Bearer {tok}"}
    if get:
        url += "?" + urllib.parse.urlencode(payload or {})
    else:
        data = json.dumps(payload or {}).encode()
        headers["Content-Type"] = "application/json; charset=utf-8"
    r = json.load(urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=20))
    if not r.get("ok"):
        err = r.get("error", "unknown")
        hint = {
            "missing_scope": " (the Slack token lacks a permission for this; needed: "
            + str(r.get("needed", "?"))
            + ")",
            "not_in_channel": " (you are not a member of that channel)",
            "channel_not_found": " (no such channel/user)",
            "invalid_auth": " (token rejected: reconnect Slack)",
            "token_revoked": " (token revoked: reconnect Slack)",
        }.get(err, "")
        raise ToolError(f"Slack said: {err}{hint}")
    return r


_me = {}


def _slack_me():
    if not _me:
        r = _slack("auth.test")
        _me.update({"user_id": r["user_id"], "user": r.get("user"), "team": r.get("team")})
    return _me


def _resolve(to):
    """-> (channel_or_user_id, human label). Accepts me, an ID, @name, #channel."""
    to = (to or "").strip()
    if to.lower() in ("me", "myself", "my dm", "self", "my self"):
        m = _slack_me()
        return m["user_id"], f"you (your own DM, {m.get('team')})"
    if re.fullmatch(r"[UWCDG][A-Z0-9]{6,}", to):
        return to, to
    name = to.lstrip("@#").lower()
    if to.startswith("#"):
        cur = ""
        for _ in range(4):
            r = _slack(
                "conversations.list",
                {"types": "public_channel,private_channel", "limit": 500, "cursor": cur, "exclude_archived": True},
                get=True,
            )
            for c in r.get("channels", []):
                if c.get("name", "").lower() == name:
                    return c["id"], f"#{c['name']}"
            cur = (r.get("response_metadata") or {}).get("next_cursor", "")
            if not cur:
                break
        raise ToolError(f"No channel named #{name} found. Give me the channel ID or check the name.")
    hits, cur = [], ""
    for _ in range(5):
        r = _slack("users.list", {"limit": 500, "cursor": cur}, get=True)
        for u in r.get("members", []):
            if u.get("deleted") or u.get("is_bot"):
                continue
            p = u.get("profile", {})
            names = {u.get("name", ""), p.get("display_name", ""), p.get("real_name", ""), u.get("real_name", "")}
            if any(name == n.lower() for n in names if n) or any(
                name in n.lower() for n in names if n and len(name) >= 3
            ):
                hits.append((u["id"], p.get("real_name") or u.get("name"), any(name == n.lower() for n in names if n)))
        cur = (r.get("response_metadata") or {}).get("next_cursor", "")
        if not cur:
            break
    exact = [h for h in hits if h[2]]
    pick = exact if len(exact) == 1 else hits
    if len(pick) == 1:
        return pick[0][0], pick[0][1]
    if not pick:
        raise ToolError(f"No Slack user matching '{to}'.")
    raise ToolError(
        "More than one person matches '" + to + "': " + ", ".join(h[1] for h in pick[:6]) + ". Ask {OWNER} which one."
    )


@tool(
    "slack_status",
    "Check the Slack connection: which workspace and user Titan is connected as.",
    kind="read",
    category="external_communication",
)
def slack_status():
    m = _slack_me()
    return f"Connected to Slack workspace '{m.get('team')}' as {m.get('user')}. Messages Titan sends appear as you."


def _slack_describe(a):
    cid, label = _resolve(a["to"])
    text = a["text"].strip()
    return (
        f"Send Slack message to {label}",
        f"Exact message, posted as you in Slack:\n{text}",
        f"Will post to {label}: “{text[:500]}”",
        "Posts immediately as you. Slack lets you edit or delete it afterwards, but the recipient may already have seen it.",
        {"_target": cid, "_label": label},
    )


@tool(
    "slack_send_message",
    "Send a Slack message as {OWNER}. 'to' is 'me' (their own DM), a @person, a #channel, or a Slack ID. REQUIRES {OWNER}'s approval: this only queues the message.",
    {
        "to": {"type": "string", "description": "me | @name | #channel | Slack ID"},
        "text": {"type": "string", "description": "the exact message"},
    },
    ["to", "text"],
    kind="external",
    category="external_communication",
    describe=_slack_describe,
)
def slack_send_message(to, text, _target=None, _label=None):
    target = _target or _resolve(to)[0]
    ch = target
    if target.startswith(("U", "W")):
        ch = _slack("conversations.open", {"users": target})["channel"]["id"]
    r = _slack("chat.postMessage", {"channel": ch, "text": text})
    return f"Sent to {_label or to} on Slack (ts {r.get('ts')})."


@tool(
    "slack_recent",
    "Read the most recent messages from a Slack DM or channel (read-only). 'to' as in slack_send_message.",
    {"to": {"type": "string"}, "limit": {"type": "integer", "description": "1-15"}},
    ["to"],
    kind="read",
    category="external_communication",
)
def slack_recent(to, limit=8):
    target, label = _resolve(to)
    ch = target
    if target.startswith(("U", "W")):
        ch = _slack("conversations.open", {"users": target})["channel"]["id"]
    r = _slack("conversations.history", {"channel": ch, "limit": max(1, min(int(limit), 15))}, get=True)
    out = []
    for m in reversed(r.get("messages", [])):
        ts = datetime.datetime.fromtimestamp(float(m["ts"])).strftime("%b %d %H:%M")
        out.append(f"[{ts}] {m.get('user', m.get('bot_id', '?'))}: {(m.get('text') or '')[:300]}")
    return f"Latest in {label}:\n" + ("\n".join(out) or "(no messages)")


# ------------------------------------------------------------------ Google Drive / Docs (claude.ai connector, authorised once)
def _claude_drive(prompt, allow, timeout=150):
    env = dict(os.environ, CLAUDE_CODE_DISABLE_CLAUDE_MDS="1", CLAUDE_CODE_DISABLE_AUTO_MEMORY="1")
    cwd = cfg.DATA_DIR / "cli-cwd"
    cwd.mkdir(exist_ok=True)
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
            "--allowedTools",
            allow,
            "--permission-mode",
            "default",
            "--output-format",
            "text",
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(cwd),
        env=env,
    )
    out = (r.stdout or "").strip()
    if not out or "NOT_AUTHORISED" in out:
        raise ToolError(
            "Google Drive is not connected for Titan: run /mcp in Claude Code and authorise “claude.ai Google Drive”."
        )
    return out


@tool(
    "drive_search",
    "Search {OWNER}'s Google Drive by words in the title or text (read-only). Returns titles and links.",
    {"query": {"type": "string"}},
    ["query"],
    kind="read",
    category="external_services",
)
def drive_search(query):
    q = query.replace("'", "\\'")[:120]
    return _claude_drive(
        f"Using ONLY the Google Drive search_files tool, search with query: fullText contains '{q}'. Return at most 6 results as plain lines "
        "'title | link | modified date'. If the tool is unavailable or not authorised, reply exactly: NOT_AUTHORISED",
        "mcp__claude_ai_Google_Drive__search_files",
    )


def _doc_describe(a):
    return (
        f"Create Google Doc “{a['title']}”",
        f"Title: {a['title']}\n\nContent:\n{a['content'][:1500]}",
        f"Will create a new Google Doc “{a['title']}” in {OWNER}'s Drive ({len(a['content'])} characters).",
        "Creates a private doc in your Drive (not shared with anyone). You can delete it from Drive.",
        {},
    )


@tool(
    "create_google_doc",
    "Create a Google Doc in {OWNER}'s Drive with a title and text content. REQUIRES {OWNER}'s approval: this only queues it.",
    {"title": {"type": "string"}, "content": {"type": "string", "description": "the document text"}},
    ["title", "content"],
    kind="external",
    category="external_services",
    describe=_doc_describe,
)
def create_google_doc(title, content):
    path = cfg.DATA_DIR / f"doc-{new_id('d')}.txt"
    path.write_text(content)
    try:
        out = _claude_drive(
            "Using ONLY the Google Drive create_file tool, create a Google Doc: title exactly "
            + json.dumps(title)
            + ", contentMimeType text/plain, and textContent set to the exact full contents of the file "
            + str(path)
            + " (read it first; do not alter it). Reply with ONLY the link to the new doc. If the tool is unavailable or not authorised, reply exactly: NOT_AUTHORISED",
            f"mcp__claude_ai_Google_Drive__create_file,Read({path})",
        )
    finally:
        path.unlink(missing_ok=True)
    m = re.search(r"https?://\S+", out)
    return f"Created Google Doc “{title}”: {m.group(0) if m else out[:200]}"


# ------------------------------------------------------------------ Titan-local tools
@tool("titan_overview", "Current counts: approvals pending, failing jobs, tasks, agents running.", kind="read")
def titan_overview():
    from . import api

    o = api.overview()
    return (
        f"{o['health']['pending_approvals']} approvals pending; {o['workflows']['failed']} of {o['workflows']['total']} jobs failing; "
        f"tasks: {o['work']['running']} running, {o['work']['queued']} queued, {o['work']['failed']} failed; agents running: {o['agents']['running']}."
    )


@tool(
    "search_knowledge",
    "Search {OWNER}'s approved knowledge folders (reports, briefs) and return matching files with snippets.",
    {"query": {"type": "string"}},
    ["query"],
    kind="read",
)
def search_knowledge(query):
    hits = knowledge.search(query, 5)
    return "\n".join(f"{h['path']} — {h['title'][:80]} … {h['snippet'][:160]}" for h in hits) or "No matches."


@tool("next_actions", "Titan's ranked recommended next actions right now, with who owns each.", kind="read")
def next_actions():
    from . import next as nx

    return "\n".join(
        f"{i + 1}. [{x['owner']}] {x['title']} — {x['why'][:120]}" for i, x in enumerate(nx.compute(None, limit=8))
    )


@tool(
    "create_task",
    "Queue a task for Titan's worker (research, summarise, write a brief, or fix/edit/schedule something on this Mac: it can run commands, edit scripts and cron). It runs on its own and {OWNER} sees the result in the Queue. Anything sensitive inside it still asks for approval.",
    {"title": {"type": "string"}, "description": {"type": "string"}},
    ["title"],
    kind="local",
    category="research",
)
def create_task(title, description=""):
    tid = tasks.create_task(title, description, "voice", tasks.infer_category(title + " " + description), "normal")
    return f"Queued task {tid}: {title}. The worker will pick it up; results appear in the Queue tab."


@tool(
    "add_daily_task",
    "Add an item to {OWNER}'s task list for today.",
    {"title": {"type": "string"}, "due": {"type": "string", "description": "optional YYYY-MM-DD"}},
    ["title"],
    kind="local",
)
def add_daily_task(title, due=""):
    projects.daily_new({"title": title, "due": due or None})
    return f"Added to today's list: {title}."


@tool(
    "save_brief",
    "Save a short markdown note into Titan's briefs folder (searchable later).",
    {"filename": {"type": "string"}, "markdown": {"type": "string"}},
    ["filename", "markdown"],
    kind="local",
    category="file_write_briefs",
)
def save_brief(filename, markdown):
    BRIEFS.mkdir(exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9._-]", "-", filename)[:80] or "note"
    if not name.endswith(".md"):
        name += ".md"
    (BRIEFS / name).write_text(markdown)
    return f"Saved briefs/{name}."


# Deliberately narrow: filler like "ok" or "sure" does not approve anything.
APPROVE_RX = re.compile(
    r"\b(approve[ds]?|yes|go ahead|do it|send it|confirm(ed)?|go for it|accept|allow|proceed)\b", re.I
)
REJECT_RX = re.compile(r"\b(reject(ed)?|decline|deny|no|nope|don'?t|do not|cancel|stop|never ?mind)\b", re.I)


@tool(
    "decide_approval",
    "Approve or reject a pending approval ON {OWNER}'S SAY-SO. Only works when {OWNER}'s latest message actually approves/rejects (checked by the server). "
    "Use the approval id from FACTS. If several are pending and they did not say which or 'all', ask them first.",
    {"approval_id": {"type": "string"}, "decision": {"type": "string", "description": "approve | reject"}},
    ["approval_id", "decision"],
    kind="local",
)
def decide_approval(approval_id, decision):
    if not setting("tools").get("approve_by_voice", True):
        raise ToolError("Approving by voice is switched off in Settings.")
    if CONTEXT.get("source") not in USER_SOURCES or time.time() - CONTEXT.get("ts", 0) > 300:
        raise ToolError("No live request from {OWNER}: approvals can only be decided on their say-so.")
    txt, d = CONTEXT.get("user_text", ""), decision.lower().strip()
    if d.startswith("approve") and not APPROVE_RX.search(txt):
        raise ToolError("{OWNER}'s last message did not say to approve. Ask them.")
    if d.startswith("reject") and not REJECT_RX.search(txt):
        raise ToolError("{OWNER}'s last message did not say to reject. Ask them.")
    if d not in ("approve", "reject"):
        raise ToolError("decision must be approve or reject")
    r = tasks.decide(approval_id, d == "approve", "owner (via titan)")
    if not r.get("ok"):
        raise ToolError(r.get("error", "failed"))
    return f"{'Approved' if d == 'approve' else 'Rejected'} {approval_id} on {OWNER}'s instruction."


@tool(
    "set_proactive_updates",
    "Turn Titan's spontaneous spoken updates (agent finished, new approval, job failing) on or off.",
    {"on": {"type": "string", "description": "true or false"}},
    ["on"],
    kind="local",
)
def set_proactive_updates(on):
    from .core import set_setting

    v = setting("proactive")
    v["on"] = str(on).lower() in ("true", "1", "yes", "on")
    set_setting("proactive", v)
    return "Proactive updates are now " + ("on." if v["on"] else "off.")


def _opp_rows(status="", query="", category="", location="", limit=15):
    sql = "SELECT o.title,o.org,o.location,o.category,o.url,o.discovered,COALESCE(s.status,'new') status FROM opportunities o LEFT JOIN opp_state s ON s.url=o.url WHERE 1=1"
    a = []
    if status:
        sql += " AND COALESCE(s.status,'new')=?"
        a.append(status)
    else:
        sql += " AND COALESCE(s.status,'new')!='dismissed'"
    for col, v in (("o.category", category), ("o.location", location)):
        if v:
            sql += f" AND {col} LIKE ?"
            a.append(f"%{v}%")
    if query:
        sql += " AND (o.title LIKE ? OR o.org LIKE ?)"
        a += [f"%{query}%"] * 2
    return rows(sql + " ORDER BY o.discovered DESC LIMIT ?", a + [max(1, min(int(limit), 40))])


@tool(
    "list_opportunities",
    "List the job opportunities Titan has found (the Opportunities page): newest first, with company, location, category, status. Filter by status (new/saved/applied/interviewing/dismissed), words in title/company, category or location. Also reports the totals.",
    {
        "status": {"type": "string"},
        "query": {"type": "string"},
        "category": {"type": "string"},
        "location": {"type": "string"},
        "limit": {"type": "integer", "description": "1-40, default 15"},
    },
    kind="read",
)
def list_opportunities(status="", query="", category="", location="", limit=15):
    from . import intel

    intel.sync_jobs()
    tot = rows(
        "SELECT COALESCE(s.status,'new') st, COUNT(*) n FROM opportunities o LEFT JOIN opp_state s ON s.url=o.url GROUP BY st"
    )
    head = "Totals: " + ", ".join(f"{t['n']} {t['st']}" for t in tot) + "."
    items = _opp_rows(status, query, category, location, limit)
    body = "\n".join(
        f"- {o['title']} at {o['org']} ({o['location'] or 'n/a'}; {o['category']}; found {o['discovered']}; status {o['status']}) <{o['url']}>"
        for o in items
    )
    return head + ("\n" + body if body else "\nNo matches.")


@tool(
    "reset_opportunities",
    "Reset job opportunities back to 'new' (un-save / un-dismiss / un-apply) so they show up as fresh again. scope: all | dismissed | saved | applied | interviewing | or words from one job's title. Notes are kept.",
    {"scope": {"type": "string"}},
    ["scope"],
    kind="local",
)
def reset_opportunities(scope):
    if CONTEXT.get("source") not in USER_SOURCES or time.time() - CONTEXT.get("ts", 0) > 300:
        raise ToolError("Resetting needs a live request from {OWNER}.")
    sc = scope.strip().lower()
    if sc in ("all", "everything"):
        run("UPDATE opp_state SET status='new', updated=? WHERE status!='new'", (time.time(),))
        return "Reset every opportunity back to new."
    if sc in ("dismissed", "saved", "applied", "interviewing"):
        run("UPDATE opp_state SET status='new', updated=? WHERE status=?", (time.time(), sc))
        return f"Reset all {sc} opportunities back to new."
    hit = one(
        "SELECT url,title FROM opportunities WHERE title LIKE ? ORDER BY discovered DESC LIMIT 1",
        (f"%{scope.strip()}%",),
    )
    if not hit:
        raise ToolError(f"No opportunity matching '{scope}'.")
    run(
        "INSERT OR REPLACE INTO opp_state(url,status,notes,updated) VALUES(?,?,COALESCE((SELECT notes FROM opp_state WHERE url=?),''),?)",
        (hit["url"], "new", hit["url"], time.time()),
    )
    return f"Reset “{hit['title'][:70]}” back to new."


@tool(
    "sync_opportunities",
    "Re-read the job-digest results file and pull in any newly found jobs right now.",
    kind="local",
)
def sync_opportunities():
    from . import intel

    before = one("SELECT COUNT(*) n FROM opportunities")["n"]
    intel.sync_jobs()
    after = one("SELECT COUNT(*) n FROM opportunities")["n"]
    return f"Synced: {after} opportunities ({after - before} new since last sync)."


@tool(
    "list_intel",
    "List the latest intelligence items (industry news/research Titan collected). unread_only to see only unread; query filters headline words.",
    {
        "query": {"type": "string"},
        "unread_only": {"type": "string", "description": "true/false"},
        "limit": {"type": "integer"},
    },
    kind="read",
)
def list_intel(query="", unread_only="false", limit=10):
    sql = "SELECT i.headline,i.url,i.relevance,i.read,i.bookmarked,i.summary,s.name src FROM intel_items i LEFT JOIN intel_sources s ON s.id=i.source_id WHERE 1=1"
    a = []
    if str(unread_only).lower() in ("true", "1", "yes"):
        sql += " AND i.read=0"
    if query:
        sql += " AND (i.headline LIKE ? OR i.summary LIKE ?)"
        a += [f"%{query}%"] * 2
    its = rows(sql + " ORDER BY i.relevance DESC, i.fetched DESC LIMIT ?", a + [max(1, min(int(limit), 25))])
    return (
        "\n".join(
            f"- {i['headline'][:110]} ({i['src']}; relevance {round(i['relevance'] or 0, 2)}{'; bookmarked' if i['bookmarked'] else ''}{'; read' if i['read'] else ''}) — {(i['summary'] or '')[:140]} <{i['url']}>"
            for i in its
        )
        or "No items."
    )


@tool(
    "open_link",
    "Open a link in {OWNER}'s browser on the Mac: a link from their opportunities/intelligence feed, or http://localhost:PORT of a service running on this Mac (find it with inspect_service). Nothing else is allowed.",
    {"url": {"type": "string"}},
    ["url"],
    kind="local",
)
def open_link(url):
    ok = one("SELECT 1 x FROM opportunities WHERE url=?", (url,)) or one(
        "SELECT 1 x FROM intel_items WHERE url=?", (url,)
    )
    if not ok and (m := re.match(r"^http://(localhost|127\.0\.0\.1):(\d+)(/\S*)?$", url)):
        ok = int(m.group(2)) in {
            p for _, p, *_ in _listeners()
        }  # a web page one of the owner's own running services is serving right now
    if not ok or not url.startswith(("http://", "https://")):
        raise ToolError(
            "That link is not one Titan found (opportunities/intelligence, or a service running on this Mac), so I won't open it."
        )
    subprocess.Popen(["open", url])
    return "Opened it in the browser."


@tool(
    "opportunity_status",
    "Set the status of a job opportunity Titan found: saved, applied, interviewing or dismissed. Match by title (or url).",
    {
        "title_or_url": {"type": "string"},
        "status": {"type": "string", "description": "saved | applied | interviewing | dismissed"},
    },
    ["title_or_url", "status"],
    kind="local",
)
def opportunity_status(title_or_url, status):
    from . import intel

    if status not in ("saved", "applied", "interviewing", "dismissed", "new"):
        raise ToolError("status must be saved, applied, interviewing or dismissed")
    q = title_or_url.strip()
    hit = one(
        "SELECT url, title FROM opportunities WHERE url=? OR title LIKE ? ORDER BY discovered DESC LIMIT 1",
        (q, f"%{q}%"),
    )
    if not hit:
        raise ToolError(f"No opportunity matching '{q}'.")
    intel.opp_set(hit["url"], status)
    return f"Marked “{hit['title'][:70]}” as {status}."


@tool(
    "mark_intel",
    "Mark an intelligence item (news/research Titan found) as read, bookmarked or saved. Match by headline words.",
    {"headline": {"type": "string"}, "action": {"type": "string", "description": "read | bookmark | save"}},
    ["headline", "action"],
    kind="local",
)
def mark_intel(headline, action):
    from . import intel

    if action not in ("read", "bookmark", "save"):
        raise ToolError("action must be read, bookmark or save")
    hit = one(
        "SELECT id, headline FROM intel_items WHERE headline LIKE ? ORDER BY fetched DESC LIMIT 1",
        (f"%{headline.strip()}%",),
    )
    if not hit:
        raise ToolError(f"No intelligence item matching '{headline}'.")
    intel.item_action(hit["id"], action)
    return f"Marked “{hit['headline'][:70]}” as {action}."


# ------------------------------------------------------------------ the whole console, as tools
READ_OK = re.compile(
    r"^/(agents|approvals|briefings|chat|daily|economics|events|history|intel|knowledge|models|next|notifications|opportunities|overview|projects|router|system|tasks|workflows|focus|goals)(/[\w%:.\-]+)*$"
)
DO_DENY = re.compile(r"^/(settings|knowledge/dirs|approvals/)")


def _trim(obj, n=7000):
    t = json.dumps(obj, default=str, ensure_ascii=False)
    return t if len(t) <= n else t[:n] + f" …[truncated, {len(t)} chars total: narrow it with a query or a sub-path]"


@tool(
    "console_read",
    "Read ANY page of {OWNER}'s Titan console as data: agents, approvals, briefings, daily, economics, events, history, intel, knowledge (+/search?q=, /browse, /read?path=), "
    "models, next, notifications, opportunities, overview, projects, router, system, tasks (+/<id>), workflows, focus, goals. "
    "path like /projects or /knowledge/search ; query like 'q=pricing&limit=5'. Use it whenever FACTS does not already have the detail.",
    {"path": {"type": "string"}, "query": {"type": "string"}},
    ["path"],
    kind="read",
)
def console_read(path, query=""):
    from urllib.parse import parse_qsl

    from . import api

    p = "/" + path.strip().lstrip("/").replace("api/v2/", "")
    if not READ_OK.match(p):
        raise ToolError(f"{p} is not a readable console page.")
    code, obj = api.get("/api/v2" + p, dict(parse_qsl(query or "")))
    if code != 200:
        raise ToolError(f"console said {code}: {_trim(obj, 300)}")
    return _trim(obj)


@tool(
    "console_do",
    "Do anything the console can do (a POST), as {OWNER} asked: e.g. /tasks {title,description}; /projects {name}; /projects/<id>/tasks {title}; /ptasks/<id>/assign; "
    "/daily {title}; /focus/start {label}; /focus/stop; /goals {title}; /briefings/generate; /intel/refresh; /intel/<id>/bookmark; /intel/report {topic}; "
    "/knowledge/summarize {path}; /knowledge/index; /opportunities/research {title,url}; /opportunities/state {url,status}; /opportunities/add {title,url,org,location}; "
    "/notifications/read_all; /agents/<id>/pause|resume|hide|unhide; /tasks/<id>/cancel|retry; /workflows/<label>/run (asks approval); /economics/rescan. "
    "'body' is a JSON object string. Approvals are decided with decide_approval, never here. Deleting needs {OWNER} to have said delete/remove.",
    {"path": {"type": "string"}, "body": {"type": "string", "description": 'JSON object, e.g. {"title": "x"}'}},
    ["path"],
    kind="local",
)
def console_do(path, body="{}"):
    from . import api

    if CONTEXT.get("source") not in USER_SOURCES or time.time() - CONTEXT.get("ts", 0) > 300:
        raise ToolError("Console actions need a live request from {OWNER}.")
    p = "/" + path.strip().lstrip("/").replace("api/v2/", "")
    if DO_DENY.match(p):
        raise ToolError(
            "That one is {OWNER}'s own: settings, knowledge folders and approvals can't be changed through Titan."
        )
    if p.endswith("/delete") and not re.search(r"delet|remov|clear|get rid|wipe", CONTEXT.get("user_text", ""), re.I):
        raise ToolError("{OWNER} did not ask to delete anything.")
    try:
        b = json.loads(body) if isinstance(body, str) and body.strip() else (body or {})
    except ValueError:
        raise ToolError("body must be a JSON object") from None
    code, obj = api.post("/api/v2" + p, b, "owner (via titan)")
    if code != 200:
        raise ToolError(f"console said {code}: {_trim(obj, 300)}")
    return _trim(obj, 3000)


def _live_request():
    if CONTEXT.get("source") not in USER_SOURCES or time.time() - CONTEXT.get("ts", 0) > 300:
        raise ToolError("Running or undoing jobs needs a live request from {OWNER}.")


@tool(
    "run_job",
    "Run ONE scheduled job or project automation right now, ONLY when {OWNER} asked for it by name (e.g. 'run the job digest', 'run the content digest', "
    "'run the health loop'). It starts at once, is logged, and can be undone with undo_job. Paused jobs cannot be run. If the name matches more than one job, "
    "this returns the options: ask {OWNER} which one, never guess and never run several.",
    {"job": {"type": "string", "description": "name or id of the job, as {OWNER} said it"}},
    ["job"],
    kind="local",
)
def run_job(job):
    _live_request()
    from . import api

    q = job.strip().lower()
    allw = (
        adapters.workflows()
    )  # match against EVERY job, so a paused one is never silently skipped for a different one
    runnable = [w for w in allw if "run" in (w.get("controls") or [])]
    exact = [w for w in allw if q in (w["id"].lower(), (w.get("name") or "").lower())]
    words = [x for x in re.split(r"\W+", q) if x and x not in ("job", "the", "loop", "run", "digest")] or [
        x for x in re.split(r"\W+", q) if x
    ]
    hits = exact or [w for w in allw if all(x in (w["id"] + " " + (w.get("name") or "")).lower() for x in words)]
    if not hits:
        raise ToolError(
            f"No job matches '{job}'. Runnable jobs: "
            + "; ".join(w.get("name") or w["id"] for w in runnable)[:600]
            + "."
        )
    if len(hits) > 1:
        raise ToolError(
            f"'{job}' matches {len(hits)} jobs: "
            + "; ".join(f"{w.get('name') or w['id']} [{w['status']}]" for w in hits)[:700]
            + f". Ask {OWNER} which one they mean."
        )
    if "run" not in (hits[0].get("controls") or []):
        raise ToolError(
            f"{hits[0].get('name') or hits[0]['id']} can't be run: it is {hits[0]['status']}. Tell {OWNER} and offer to help resume it."
        )
    w = hits[0]
    code, obj = api.post(
        f"/api/v2/workflows/{w['id']}/run", {"asked": CONTEXT.get("user_text", "")}, "owner (via titan)"
    )
    if code == 200 and obj.get("started"):
        return (
            f"Started {obj['name']} (run {obj['run_id']}). Its log: {obj['log']}. It is recorded in the activity log. "
            f"To reverse it {OWNER} can {obj['undo']}. Anything it posts outside, like a Slack message, cannot be recalled."
        )
    if code == 200 and obj.get("approval"):
        return f"{w.get('name') or w['id']} needs {OWNER}'s approval first (approval {obj['approval']}); it has not started."
    raise ToolError(f"could not start it: {_trim(obj, 300)}")


@tool(
    "undo_job",
    "Undo the most recent job run (or a given run id): stops it if it is still running and restores the files it was known to change. "
    "Use when {OWNER} says 'undo that', 'stop that job' or 'put it back'. Be honest that anything already posted outside cannot be recalled.",
    {"run_id": {"type": "string", "description": "optional run id from activity_log; default is the latest"}},
    kind="local",
)
def undo_job(run_id=""):
    _live_request()
    r = adapters.job_undo(run_id.strip() or None)
    if not r["ok"]:
        raise ToolError(r["error"])
    return f"Undone: {r['name']} ({r['run_id']}). " + "; ".join(r["did"]) + ". " + r["cannot_undo"]


@tool(
    "activity_log",
    "What Titan itself did recently: jobs it started for {OWNER}, when, why, and whether each was undone.",
    {"limit": {"type": "string", "description": "how many entries, default 8"}},
    kind="read",
)
def activity_log(limit="8"):
    runs = adapters.job_runs_recent(max(1, min(30, int(limit or 8))))
    if not runs:
        return "Titan has not started any jobs yet."
    return "\n".join(
        f"{time.strftime('%a %d %b %H:%M', time.localtime(r['ts']))}  {r['name']}  [{r['status']}]  asked: {r['asked'] or 'n/a'}  (run {r['id']})"
        for r in runs
    )


@tool(
    "research_opportunity",
    "Queue Titan's worker to research one job opportunity in depth (company, role fit, visa/remote, comp signals). Returns a task id: read the result later with task_result.",
    {"title_or_url": {"type": "string"}},
    ["title_or_url"],
    kind="local",
    category="research",
)
def research_opportunity(title_or_url):
    q = title_or_url.strip()
    hit = one(
        "SELECT url, title FROM opportunities WHERE url=? OR title LIKE ? ORDER BY discovered DESC LIMIT 1",
        (q, f"%{q}%"),
    )
    if not hit:
        raise ToolError(f"No opportunity matching '{q}'.")
    tid = tasks.create_task(
        f"Research: {hit['title']}",
        f"Find more about this opportunity and whether it fits {OWNER}"
        + (f" ({cfg.OWNER_PROFILE})" if cfg.OWNER_PROFILE else "")
        + f": {hit['url']}",
        "voice",
        "research",
    )
    return f"Research queued as task {tid} for “{hit['title'][:70]}”. Check it with task_result in a minute or two, or look in the Queue."


@tool(
    "task_result",
    "Get the status and full output of a Titan task by id (research results, briefs).",
    {"task_id": {"type": "string"}},
    ["task_id"],
    kind="read",
)
def task_result(task_id):
    t = one("SELECT id,title,status,model,output,error FROM tasks WHERE id=?", (task_id,))
    if not t:
        raise ToolError("No such task.")
    return (
        f"{t['title']} — {t['status']}"
        + (f" via {t['model']}" if t["model"] else "")
        + "\n"
        + (t["output"] or t["error"] or "(no output yet)")[:5000]
    )


# ------------------------------------------------------------------ Brainstorm Board (optional: TITAN_BOARD_URL)
# A separate whiteboard app with a small JSON API (GET /api/boards, POST /api/boards, GET/PUT /api/board?id=).
# The tools are only offered when TITAN_BOARD_URL is set; see docs/INTEGRATIONS.md.
BOARD_DIR = cfg.BOARD_DIR
BOARD_URL = cfg.BOARD_URL
STK_COLORS = ["yellow", "sky", "lilac", "mint", "pink", "peach"]
COLW, GAP = 350, 30


def _board(method, path, body=None):
    import socket

    if not BOARD_URL:
        raise ToolError("No whiteboard is configured (set TITAN_BOARD_URL).")
    u = urllib.parse.urlparse(BOARD_URL)

    def up():
        try:
            socket.create_connection((u.hostname or "127.0.0.1", u.port or 80), 0.6).close()
            return True
        except OSError:
            return False

    if not up():
        if not (BOARD_DIR and (BOARD_DIR / "server.py").exists()):
            raise ToolError(
                f"The whiteboard at {BOARD_URL} is not running (set TITAN_BOARD_DIR so Titan can start it)."
            )
        subprocess.Popen(
            ["python3", "server.py"],
            cwd=str(BOARD_DIR),
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(20):
            time.sleep(0.4)
            if up():
                break
        else:
            raise ToolError("The Brainstorm Board was not running and would not start.")
    req = urllib.request.Request(
        BOARD_URL + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    return json.load(urllib.request.urlopen(req, timeout=15))


def _eid():
    import secrets

    return "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(8))


def _note_h(text, w=COLW, fs=20):
    cpl = max(10, int((w - 30) / (fs * 0.52)))
    lines = sum(max(1, -(-len(par) // cpl)) for par in str(text).split("\n"))
    return int(34 + lines * fs * 1.32)


def _sticky(x, y, w, h, text, color, fs=20, bold=False):
    return {
        "id": _eid(),
        "t": "sticky",
        "x": x,
        "y": y,
        "w": w,
        "h": h,
        "c": "ink",
        "sw": 2,
        "f": False,
        "sc": color,
        "tx": text,
        "ff": "sans",
        "fs": fs,
        "b": bold,
    }


def _column(x, y0, heading, notes, ci=0):
    els = []
    if heading:
        els.append(_sticky(x, y0, COLW, 76, heading, "peach", 22, True))
        y = y0 + 76 + 14
    else:
        y = y0
    for k, n in enumerate(notes):
        n = str(n).replace("\\n", "\n").strip()
        if not n:
            continue
        h = _note_h(n)
        els.append(_sticky(x, y, COLW, h, n, STK_COLORS[(ci + k) % len(STK_COLORS)]))
        y += h + 14
    return els


def _save_board(bid, title, els):
    _board("PUT", f"/api/board?id={bid}", {"title": title, "els": els, "savedAt": int(time.time() * 1000)})


@tool("board_list", "List {OWNER}'s Brainstorm Boards (the whiteboard app): id, title, number of items.", kind="read")
def board_list():
    bs = _board("GET", "/api/boards")["boards"]
    return "\n".join(f"- {b['id']}: {b['title']} ({b['count']} items)" for b in bs) or "No boards."


@tool(
    "board_read",
    "Read what is on one Brainstorm Board (all sticky notes and text, left to right). Use board_list for ids; 'main' is the default board.",
    {"id": {"type": "string"}},
    ["id"],
    kind="read",
)
def board_read(id):
    b = _board("GET", f"/api/board?id={id}")
    els = sorted((e for e in b.get("els", []) if e.get("tx")), key=lambda e: (round(e["x"] / 200), e["y"]))
    return f"Board “{b.get('title')}” ({len(b.get('els', []))} items):\n" + "\n".join(
        f"[{int(e['x'])},{int(e['y'])}] {e['tx'][:300]}" for e in els[:120]
    )


@tool(
    "board_create",
    "Create a NEW idea/brainstorm board on {OWNER}'s whiteboard from content you write: a title, an optional goal line, and columns each with a heading and sticky notes. "
    "Write real, specific content (e.g. 4-6 columns, 3-6 notes each). Returns the board id and opens it.",
    {
        "title": {"type": "string"},
        "goal": {"type": "string", "description": "optional one-line goal/intro shown across the top"},
        "columns": {
            "type": "array",
            "description": 'list of columns: {"heading": str, "notes": [str, ...]}',
            "items": {"type": "object"},
        },
        "open": {"type": "string", "description": "true to open it in the browser (default true)"},
    },
    ["title", "columns"],
    kind="local",
    category="file_write_briefs",
)
def board_create(title, columns, goal="", open="true"):
    if isinstance(columns, str):
        columns = json.loads(columns)
    cols = [c for c in columns if isinstance(c, dict)][:8]
    if not cols:
        raise ToolError("columns must be a list of {heading, notes}")
    bid = _board("POST", "/api/boards", {"title": title[:80]})["id"]
    width = len(cols) * COLW + (len(cols) - 1) * GAP
    els = [
        {
            "id": _eid(),
            "t": "text",
            "x": 0,
            "y": -470,
            "c": "ink",
            "sw": 2,
            "f": False,
            "fs": 48,
            "tx": title[:80],
            "w": min(width, int(len(title) * 26) + 20),
            "h": 63,
        }
    ]
    y0 = -390
    if goal:
        gh = max(70, _note_h(goal, width, 22))
        els.append(_sticky(0, y0, width, gh, goal, "mint", 22, True))
        y0 += gh + 30
    for i, c in enumerate(cols):
        els += _column(i * (COLW + GAP), y0, str(c.get("heading", "")).strip(), c.get("notes") or [], i)
    _save_board(bid, title[:80], els)
    if str(open).lower() != "false":
        subprocess.Popen(["open", f"{BOARD_URL}/?b={bid}"])
    return f"Created board “{title}” with {len(cols)} columns and {len(els)} items (id {bid})." + (
        " Opened it on the Mac." if str(open).lower() != "false" else ""
    )


@tool(
    "board_add_notes",
    "Add sticky notes to an EXISTING Brainstorm Board as a new column on the right (nothing existing is moved or changed). Use board_list for ids.",
    {"id": {"type": "string"}, "heading": {"type": "string"}, "notes": {"type": "array", "items": {"type": "string"}}},
    ["id", "notes"],
    kind="local",
    category="file_write_briefs",
)
def board_add_notes(id, notes, heading=""):
    b = _board("GET", f"/api/board?id={id}")
    els = b.get("els", [])
    x = max([e["x"] + e.get("w", COLW) for e in els] + [-GAP]) + GAP
    y0 = min([e["y"] for e in els if e.get("t") == "sticky"] + [-300])
    if isinstance(notes, str):
        notes = [notes]
    new = _column(int(x), int(y0), heading.strip(), notes, len(els))
    _save_board(id, b.get("title", "Board"), els + new)  # server keeps an hourly backup of the previous version
    subprocess.Popen(["open", f"{BOARD_URL}/?b={id}"])
    return f"Added {len(new)} items to “{b.get('title')}” and opened it. Existing items were not touched."


@tool(
    "board_open",
    "Open a Brainstorm Board in the browser on the Mac (default: the main board).",
    {"id": {"type": "string"}},
    kind="local",
)
def board_open(id="main"):
    _board("GET", "/api/boards")
    subprocess.Popen(["open", f"{BOARD_URL}/?b={id}"])
    return f"Opened board {id}."


def recent_calls(n=20):
    return rows("SELECT ts, tool, source, status, result FROM tool_calls ORDER BY id DESC LIMIT ?", (n,))


# ---------- read-only look at this Mac: running services, files, folders ----------
_HOME = Path.home().resolve()
_SECRET = re.compile(
    r"(^|/)(\.env[^/]*|\.ssh|\.aws|\.gnupg|\.netrc|\.npmrc|\.pypirc|id_[a-z0-9]+|[^/]*\.(pem|key|p12|pfx|keychain[^/]*)|"
    r"[^/]*(secret|credential|password|passwd)[^/]*|(access|refresh|api|auth|bearer)[_-]?tokens?[^/]*|tokens?(\.[a-z]+)?|Keychains|Cookies[^/]*|Login Data|tool\.key|remote\.json|"
    r"\.kube|\.docker|\.config/gh|\.config/gcloud|\.azure|\.terraform\.d|\.git-credentials|\.[a-z]*_history|\.claude\.json|"
    r"\.op|1Password[^/]*|Library/(Mail|Messages|Safari|Application Support/(Google|BraveSoftware|Firefox|Microsoft Edge)))(/|$)",
    re.I,
)


def _safe_path(path):
    p = Path(os.path.expanduser(str(path))).resolve()
    if _HOME not in p.parents and p != _HOME:
        raise ToolError("I can only look inside {OWNER}'s home folder.")
    if _SECRET.search(str(p)):
        raise ToolError(
            "That looks like a secrets file (keys, tokens, .env, passwords, cookies), so I will not read it."
        )
    return p


def _listeners():
    """[(pid, port, command, cwd)] of TCP servers listening on this Mac's loopback/all interfaces."""
    out = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-F", "pcn"], capture_output=True, text=True, timeout=8
    ).stdout
    res, pid, cmd = [], None, ""
    for ln in out.splitlines():
        if ln[:1] == "p":
            pid = int(ln[1:])
        elif ln[:1] == "c":
            cmd = ln[1:]
        elif ln[:1] == "n":
            m = re.search(r":(\d+)$", ln)
            if m and ln[1:].startswith(("127.0.0.1", "[::1]", "*", "localhost")):
                res.append((pid, int(m.group(1)), cmd))
    seen, uniq = set(), []
    for pid, port, cmd in res:
        if (pid, port) not in seen:
            seen.add((pid, port))
            uniq.append((pid, port, cmd))
    return uniq


def _proc(pid):
    args = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout.strip()
    cwd = subprocess.run(
        ["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, text=True
    ).stdout
    m = re.search(r"^n(.+)$", cwd, re.M)
    return args, (m.group(1) if m else "")


@tool(
    "inspect_service",
    "Look at what is running on this Mac, read-only. With no query: list every local web service (port, program, folder). "
    "With a query (name, port, folder or script word): show its command, folder, the web address it serves, the top of its script and the end of its log, so you can tell {OWNER} what it is and where to open it. "
    "Never reads secrets. After finding the address, offer to open it (open_link).",
    {"query": {"type": "string", "description": "e.g. 'token', '8787', 'claude-backups'"}},
    kind="read",
)
def inspect_service(query=""):
    ls = _listeners()
    if not query:
        L = []
        for pid, port, cmd in sorted(ls, key=lambda x: x[1]):
            args, cwd = _proc(pid)
            L.append(f"- port {port} (http://localhost:{port}) pid {pid} {cmd}: {args[:110]} | folder {cwd}")
        return "\n".join(L) or "No local web services are listening."
    q = query.lower().strip()
    hits = []
    for pid, port, cmd in ls:
        args, cwd = _proc(pid)
        if q in f"{cmd} {args} {cwd} {port}".lower():
            hits.append((pid, port, cmd, args, cwd))
    if not hits:  # not listening: maybe a launchd job / process that matches
        ps = subprocess.run(["/bin/ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
        rows_ = [ln.strip() for ln in ps.splitlines() if q in ln.lower() and "inspect_service" not in ln][:6]
        return (
            ("Nothing listening on a port matches that. Processes that match: \n" + "\n".join(r[:200] for r in rows_))
            if rows_
            else "No running service or process matches that."
        )
    out = []
    for pid, port, cmd, args, cwd in hits[:3]:
        blk = [
            f"== {cmd} pid {pid} listening on port {port} -> open http://localhost:{port}",
            f"command: {args[:300]}",
            f"folder: {cwd}",
        ]
        script = next((a for a in args.split() if a.endswith((".py", ".js", ".mjs", ".ts", ".sh", ".rb"))), None)
        sp = None
        if script:
            sp = Path(script) if script.startswith("/") else Path(cwd) / script
            try:
                sp = _safe_path(sp)
                blk.append(f"script {sp} (top):\n" + "\n".join(sp.read_text(errors="replace").splitlines()[:50]))
            except Exception as exc:
                blk.append(f"script not readable: {exc}")
        base = Path(cwd) if cwd not in ("", "/") else (sp.parent if sp else None)
        if base:
            try:
                base = _safe_path(base)
                logs = sorted(
                    [
                        f
                        for d in (base, base / "logs", base / "log")
                        if d.is_dir()
                        for f in d.iterdir()
                        if f.suffix in (".log", ".out", ".err") and not _SECRET.search(str(f))
                    ],
                    key=lambda f: f.stat().st_mtime,
                    reverse=True,
                )[:2]
                for lf in logs:
                    blk.append(f"log {lf} (end):\n" + "\n".join(lf.read_text(errors="replace").splitlines()[-12:]))
                blk.append(
                    "folder holds: "
                    + ", ".join(sorted(f.name for f in base.iterdir() if not _SECRET.search(str(f)))[:30])
                )
            except Exception as exc:
                blk.append(f"folder not readable: {exc}")
        out.append("\n".join(blk)[:4500])
    return "\n\n".join(out)


@tool(
    "read_file",
    "Read a text file inside {OWNER}'s home folder, read-only (first ~12k characters). Secrets (.env, keys, tokens, passwords, cookies) are refused. Use to understand scripts, logs and notes.",
    {"path": {"type": "string"}},
    ["path"],
    kind="read",
)
def read_file(path):
    p = _safe_path(path)
    if not p.is_file():
        raise ToolError("That is not a file.")
    if p.stat().st_size > 5_000_000:
        raise ToolError("That file is too big to read here.")
    data = p.read_bytes()[:12000]
    if b"\0" in data[:2000]:
        raise ToolError("That is a binary file.")
    return data.decode(errors="replace")


@tool(
    "list_folder",
    "List the files in a folder inside {OWNER}'s home folder, read-only (secrets files are hidden).",
    {"path": {"type": "string"}},
    ["path"],
    kind="read",
)
def list_folder(path):
    p = _safe_path(path)
    if not p.is_dir():
        raise ToolError("That is not a folder.")
    es = sorted((f for f in p.iterdir() if not _SECRET.search(str(f))), key=lambda f: (not f.is_dir(), f.name.lower()))[
        :80
    ]
    return "\n".join(("[dir] " if f.is_dir() else "") + f.name for f in es) or "(empty)"


# ---------- PM Brain (separate tool; Titan only talks to its CLI) ----------
@tool(
    "brain_search",
    "Search {OWNER}'s PM Brain (playbooks, decisions, insights, templates, glossary) for how to do a product-management task. "
    "Use this FIRST for any 'how do I / how best do I / what's the process for' PM question. Returns notes with citations (path#heading). "
    "Answer only from what it returns, cite the path, mention if a note is flagged stale, and if it returns nothing say 'not found in the brain' and offer to capture or draft a playbook.",
    {
        "query": {"type": "string"},
        "kind": {
            "type": "string",
            "description": "optional: playbook, decision, insight, glossary, template, person, hypothesis",
        },
    },
    ["query"],
    kind="read",
)
def brain_search(query, kind=""):
    from . import brain

    try:
        res = brain.search(query, 6, [kind] if kind else None)
    except Exception as exc:
        raise ToolError(str(exc)) from exc
    if not res:
        return "Not found in the brain. Nothing close to that question is in it yet."
    return "\n".join(
        f"- [{r['type']}] {r['cite']} (updated {r['updated'] or 'unknown'}{'; REVIEW OVERDUE, may be stale' if r['stale'] else ''}): {r['snippet'][:300].replace(chr(10), ' ')}"
        for r in res
    )


@tool(
    "brain_get",
    "Read one full note from the PM Brain by its path (as returned by brain_search), e.g. notes/playbooks/sprint-review.md.",
    {"path": {"type": "string"}},
    ["path"],
    kind="read",
)
def brain_get(path):
    from . import brain

    try:
        return brain.note(path)["text"][:9000]
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@tool(
    "brain_capture",
    "Save something into the PM Brain inbox (an idea, a lesson, a decision to make, meeting takeaways) so it is not lost. {OWNER} reviews the inbox weekly. "
    "Never capture passwords, tokens or personal data.",
    {
        "title": {"type": "string"},
        "text": {"type": "string"},
        "kind": {"type": "string", "description": "optional: insight, decision, meeting, hypothesis, playbook"},
    },
    ["title", "text"],
    kind="local",
)
def brain_capture(title, text, kind="inbox"):
    from . import brain

    try:
        return "Saved to the PM Brain inbox: " + brain.capture_and_file(title, text, kind or "inbox")["path"]
    except Exception as exc:
        raise ToolError(str(exc)) from exc


@tool(
    "brain_review",
    "The PM Brain weekly sweep: notes overdue for review, decisions waiting for {OWNER} to confirm, inbox items to process, people not touched lately.",
    {},
    kind="read",
)
def brain_review():
    from . import brain

    try:
        s = brain.status()
        return (
            f"PM Brain: {s['notes']} notes, {s['playbooks']} playbooks, search is {s['search']}.\n"
            + brain.review()["text"]
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


# Optional integrations: only offer their tools when they are configured, so the brain never reaches for a missing app.
_OPTIONAL = {"board_": cfg.BOARD_URL, "brain_": cfg.PM_BRAIN_DIR}
for _name in [n for n in TOOLS if any(n.startswith(pre) and not on for pre, on in _OPTIONAL.items())]:
    TOOLS.pop(_name)
