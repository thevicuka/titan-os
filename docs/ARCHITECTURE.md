# Architecture

Titan is two processes and one database.

| Process | File | Job |
| --- | --- | --- |
| Server | `server.py` | HTTP on `127.0.0.1` (and Tailscale, for the phone). Serves the HUD, console and phone pages, streams events over SSE, runs the brain, speaks with `say`, and starts the background loops. |
| Voice listener | `voice.py` | Reads the mic (echo-cancelled via `native/titan-mic`, or ffmpeg), spots the wake word (whisper name-spotting, or openWakeWord for "jarvis"), transcribes with whisper.cpp, and calls `/api/wake` and `/api/ask`. |

## The brain

`/api/ask` builds a **FACTS** block (`titan/context.py`: approvals, agents, jobs, queue, calendar, plan, intel, knowledge hits) and runs `claude -p` with a fixed system prompt, streaming JSON output, `--strict-mcp-config`, and only Titan's MCP server plus web search and file access inside the briefs folder. Sentences are spoken as soon as they are complete. If Claude fails, the same prompt goes to the local model.

The model can end a reply with an `ACTIONS:` line to drive the screen (open a tab, page or agent). Buttons that approve, delete, run or send are never clickable this way.

## Tools and approvals

`titan/tools.py` registers each tool once with a kind:

- **read**: runs at once, no side effects.
- **local**: changes only Titan's own state; audited.
- **external**: touches the outside world (Slack, Google Docs). Becomes a pending approval showing the exact content, unless it is a direct request covered by a standing setting.

`titan/mcp_server.py` is a thin stdio bridge: it forwards every call to `/api/tool/call` with a per-install key (`data/tool.key`), so the registry, approval gate and audit log stay in the server. Approvals are decided only by the owner principal (`titan/tasks.py: decide`); a requester can never approve its own request.

## Background loops

Started from `server.py`: task worker and monitor (`api.monitor_loop`), ideas inbox (`ideas.loop`), feeds (`intel.loop`), usage scan (`economics.loop`), metrics history (`history.loop`), daily briefing (`briefing.loop`), proactive updates (`proactive.loop`), and the phone listener.

## Where things live

| Path | What it is |
| --- | --- |
| `titan/config.py` | Every setting from `.env` |
| `titan/core.py` | SQLite schema, event bus, runtime settings and their defaults |
| `titan/api.py` | `/api/v2/*` routes for the console |
| `titan/tasks.py` | Work queue, router, approvals, worker processes |
| `titan/adapters.py` | Agents (ao), launchd, cron, project jobs, LM Studio, system stats; job run and undo |
| `titan/intel.py` | Feeds, relevance, opportunities |
| `titan/knowledge.py` | Folder indexing and FTS5 search |
| `titan/remote.py` | Phone listener auth |
| `ui/index.html`, `ui/app.html`, `ui/mobile.html` | HUD, console, phone (plain HTML/JS, no build) |
| `native/*.swift` | Echo-cancelled mic and Calendar.app reader |
| `tests/` | Smoke tests (a real server on a scratch folder) and security tests (`test_security.py`) |
| `pyproject.toml` | Python version, ruff lint and format settings |

## Why the layout looks like this

- `server.py` and `voice.py` sit at the root because they are the two programs you run (`scripts/run.sh`, launchd). Everything they share is in the `titan/` package.
- No web framework and no runtime dependencies for the server: one fewer supply chain to trust on a tool that can run commands as you. The voice listener's few packages are pinned in `requirements-voice.txt`.
- Modules talk through `titan/core.py` (database, settings, event bus) rather than importing each other's internals. Background loops are plain threads started by `server.py`.

## Known debts (help welcome)

- `server.py` mixes the HTTP handler, the brain call, speech and calendar. Planned split: `titan/http.py` (handler and listeners), `titan/brain_cli.py` (prompt and `claude -p` streaming), `titan/speech.py`.
- `titan/tools.py` holds every tool. Planned split by area: `tools/slack.py`, `tools/google.py`, `tools/console.py`, `tools/files.py`, keeping the registry and approval gate in `tools/__init__.py`.
- `titan/adapters.py` covers agents, launchd, cron, models and system stats; each could be its own module.
- Type hints are partial. New code should be typed; a `mypy` check will be added once the splits above land.
- The UI is three large HTML files with inline JavaScript, by design (no build step). A Content-Security-Policy for scripts needs the inline code moved to files first.
