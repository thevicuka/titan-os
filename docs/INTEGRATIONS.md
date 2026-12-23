# Integrations

Titan works on its own. Everything here is optional: leave a setting empty and the feature, its tools and its prompt text are switched off.

## Claude Code (the brain)

Install the [Claude Code CLI](https://docs.claude.com/en/docs/claude-code) and run `claude` once to log in. Titan runs it as `claude -p` with your project settings off, only the tools it needs, and its own MCP server (`titan/mcp_server.py`) for the Titan tools. Model: `TITAN_CLAUDE_MODEL` (default `sonnet`).

Google Calendar and Google Drive use the claude.ai connectors: in Claude Code run `/mcp` and connect **claude.ai Google Calendar** and **claude.ai Google Drive** once.

## Local models

[LM Studio](https://lmstudio.ai) on `http://localhost:1234` gives the full **Models** page (loaded models, load/unload) and lets the router send small tasks to a local model. Any OpenAI-compatible server works as the chat fallback: set `LMSTUDIO_URL` and, if you like, `TITAN_LOCAL_MODEL`.

## Codex CLI

If the `codex` CLI is installed and logged in, the router can send background tasks to it. `TITAN_OPENAI_MODEL` picks the model (empty: the CLI's default).

## Slack

Create a Slack app with a **user token** (`xoxp-...`) and these user scopes: `chat:write`, `im:write`, `im:history`, `users:read`, `channels:read`, `groups:read`, `channels:history`. Put it in `.env` as `SLACK_USER_TOKEN`. Messages are sent as you.

- DMs to you or to a person you name, in your own words, are sent at once (Settings → tools → `auto_slack_dm`).
- Channel posts always wait for your approval, showing the exact text.
- A runaway guard falls back to asking after 8 automatic sends in 10 minutes.

Already have a token in another app's `.env`? Point `TITAN_SLACK_ENV_FILE` at that file instead.

## Job feed (Opportunities page)

`TITAN_JOBS_FILE` is a JSON file your own job-search script keeps up to date:

```json
{"posted": [
  {"url": "https://example.com/jobs/1", "title": "Senior Product Manager", "company": "Example",
   "category": "Product management jobs", "location": "Remote (EU)", "date_added": "2026-12-01"}
]}
```

Titan reads it, never writes it, and tracks your status (saved, applied, interviewing, dismissed) separately. You can also add opportunities by hand in the console. Set `TITAN_OWNER_PROFILE` so "research this role" knows what to check fit against.

## Ideas inbox

Anything that can write a file can send Titan an idea: a chat bot, a form handler, a script. Drop one JSON file per idea into `TITAN_IDEAS_INBOX` (default `data/ideas_inbox`):

```json
{"title": "Bulk export", "problem": "Users copy rows by hand", "audience": "Admins",
 "idea": "A CSV export on the reports page", "success": "Admins stop asking support",
 "questions": "Which columns?", "submitter": "Alex", "source": "slack"}
```

`title` and `idea` are required. Ideas arrive as **Submitted**. Nothing is scoped until you approve one; scoping runs Claude read-only (Read, Glob, Grep) in `TITAN_IDEAS_REPO` and writes a brief plus an HTML report. Idea text is treated as data, never as instructions.

## Scheduled jobs

Titan lists your launchd user agents (`~/Library/LaunchAgents`) and crontab automatically. A commented-out crontab line shows as paused; a `# ── Name — schedule` comment above a line names it.

Automations that live inside a project and are not scheduled anywhere can be registered in Settings (`jobs`):

```json
{"projects": [{"name": "My project", "dir": "~/code/my-project", "jobs": [
  {"id": "weekly-digest", "name": "Weekly digest", "schedule": "Mondays 9:00",
   "command": "scripts/digest.sh", "logs": "logs/*digest*.log", "undo_files": ["state/seen.json"]}]}]}
```

`undo_files` are copied before each run, so "undo that" can put them back.

## Whiteboard

`TITAN_BOARD_URL` points at a whiteboard server with this small JSON API, which turns on the `board_*` tools ("make me a brainstorm board about pricing"):

| Method | Path | Body / result |
| --- | --- | --- |
| GET | `/api/boards` | `{"boards": [{"id", "title", "count"}]}` |
| POST | `/api/boards` | `{"title"}` → `{"id"}` |
| GET | `/api/board?id=` | `{"title", "els": [...]}` |
| PUT | `/api/board?id=` | `{"title", "els", "savedAt"}` |

Elements are sticky notes and text (`{"t": "sticky", "x", "y", "w", "h", "tx", "sc"}`). Set `TITAN_BOARD_DIR` to the folder with the board's `server.py` and Titan starts it when needed.

## PM Brain

`TITAN_PM_BRAIN_DIR` points at a notes tool with a command-line interface, which turns on `brain_search`, `brain_get`, `brain_capture` and `brain_review`. Titan only calls its CLI (`python -m brain --json <command>` in that folder, one JSON object printed per call) with the commands `search`, `get`, `capture`, `status`, `review`, `graph`, `sources`, `connect`, `disconnect` and `sync`.

## More services on the System page

`TITAN_WATCH="My bot=http://127.0.0.1:8765/,Grafana=http://localhost:3000/"` adds health checks for your own local services.
