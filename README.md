# Titan OS

A personal command center for people who run AI agents. Say "hello Titan" and it answers out loud. Ask what your agents are doing, what failed overnight, what needs your approval, what to do next. Hand it a job and it queues the work for a background agent, asks before anything leaves your machine, and tells you when it is done.

Titan runs on your Mac, binds to localhost, and keeps everything in one SQLite file. The brain is the [Claude Code](https://docs.claude.com/en/docs/claude-code) CLI you already use, with a local model ([LM Studio](https://lmstudio.ai) or any OpenAI-compatible server) as fallback.

![The Titan voice HUD: agents on the left, the voice orb in the middle, mission status on the right](docs/images/hud.png)

<details>
<summary>The full console (<code>/app</code>)</summary>

![The Titan console overview: recommended next actions, system status, agents, models, work queue and automations](docs/images/overview.png)

</details>

_Screenshots use sample tasks on a fresh install._

[Quick start](#quick-start) · [What it does](#what-it-does) · [Run it privately](#run-it-privately) · [Configuration](#configuration) · [Security](SECURITY.md) · [Integrations](docs/INTEGRATIONS.md) · [Phone access](docs/PHONE.md) · [Contributing](CONTRIBUTING.md)

## What it does

- **Voice HUD** (`/`): always-on wake word, speech-to-text with whisper.cpp, spoken answers with macOS `say`. You can talk over it to interrupt, say "stop", "standby" or "engage". Answers stream on screen as they are spoken.
- **Full console** (`/app`): Overview, Briefing, Agents, Automations, Work Queue, Ideas, Approvals, Models, Intelligence, Opportunities, Knowledge, Projects, Focus, System, AI Economics, Integrations, Notifications, Settings.
- **Agents:** sees your coding-agent sessions (read-only, from the `ao` agent orchestrator's database at `~/.ao/data/ao.db`, if you use it) and which agent CLIs are installed (claude, codex, gemini, aider and more).
- **Work queue:** "research X", "write a brief on Y", "fix the cron job that keeps failing". A router picks a local model, Claude or Codex for each task, by size, web need and what is available.
- **Approvals, enforced on the server:** every action has a permission level. Anything that posts, spends, deletes or touches accounts waits for your click (on the Mac or the phone). The brain cannot approve on its own: a voice "yes" only counts when your own last words said so.
- **Automations:** reads your launchd jobs and crontab, explains why one fails (missing script, macOS privacy block, bad credentials), and runs a job by name with an **undo** that stops it and restores the files it changes.
- **Proactive updates:** tells you when an agent finishes, a job starts failing or an approval arrives. Quiet hours, and news waits until you say hello.
- **Daily briefing:** facts first (calendar, failures, queue), then recommended next actions.
- **Intelligence:** RSS/Atom feeds on your topics, ranked by relevance, with "save to knowledge" and "write me a report".
- **Knowledge:** full-text search over folders you approve (your briefs and notes).
- **Phone:** a passcode-protected mobile page over [Tailscale](https://tailscale.com) only, never the open internet.
- **Tools for the brain:** about 30 tools over MCP (read the console, queue tasks, run jobs, inspect local services, Slack, Google Docs...), each audited, external ones behind approval.

## Why Titan OS

Once you run several agents, scheduled jobs and models, the hard part is no longer getting work done but knowing what is going on: which agent is stuck, which job broke at 3 a.m., what is waiting for you. Titan puts all of it in one place you can talk to, and keeps you in charge of anything that leaves your machine.

It is built and maintained by Victor Ukachukwu ([@thevicuka](https://github.com/thevicuka)).

## Quick start

Titan runs on **macOS** (it speaks with `say`, starts at login with launchd and reads Calendar.app). Every step below is copy-paste; the whole thing takes about five minutes without voice.

### 1. Check what you need

| You need | Check | Install |
| --- | --- | --- |
| macOS 13 or newer, with git | `git --version` | `xcode-select --install` |
| Python 3.10 to 3.13 | `python3 --version` | `brew install python@3.12` |
| An AI brain: the Claude Code CLI, **or** a local model server | `claude --version` | [Claude Code](https://docs.claude.com/en/docs/claude-code), or [LM Studio](https://lmstudio.ai) / [Ollama](https://ollama.com) |

The server itself has **no Python dependencies**: it uses the standard library only. Python 3.14 works for the server but not for voice (the wake-word library's `onnxruntime` has no wheels for it yet).

### 2. Clone it

Clone it outside `~/Documents` and `~/Desktop`: macOS privacy rules can stop launchd from starting it there later.

```sh
git clone https://github.com/thevicuka/titan-os.git ~/titan-os
cd ~/titan-os
```

### 3. Set it up

```sh
scripts/setup.sh
```

This creates a virtual environment in `.venv`, copies `.env.example` to `.env` (readable by you only), makes the `data/`, `briefs/` and `workspace/` folders, and builds the optional Calendar.app helper. It is safe to run again. If you would rather do it by hand:

```sh
python3 -m venv .venv
cp .env.example .env && chmod 600 .env
mkdir -p data briefs workspace && chmod 700 data
```

To use a specific Python, run `PYTHON=/opt/homebrew/bin/python3.12 scripts/setup.sh`.

### 4. Connect an AI brain (where your AI key goes)

Titan never asks for or stores an AI key itself. The brain is a CLI or server you already trust, and the key stays with it:

- **Claude Code (default).** Run `claude` once and sign in. That keeps the credential in your macOS keychain. If you use an Anthropic API key instead, export `ANTHROPIC_API_KEY` in your shell, or put it in Titan's `.env` (which is `chmod 600` and git-ignored). Titan passes it only to the Claude CLI.
- **A local model only.** Start LM Studio or Ollama, then set in `.env`:
  ```sh
  TITAN_BRAIN=local
  LMSTUDIO_URL=http://localhost:1234      # Ollama: http://localhost:11434
  ```
  No key and no cloud. In this mode the voice brain answers from what Titan sees, without web search or tools.
- **Codex (optional, background tasks).** If the `codex` CLI is installed and signed in, the router can also send tasks to it.

Then open `.env` and set your first name, so Titan knows who it works for:

```sh
open -e .env          # set TITAN_OWNER_NAME=Sam (everything else is optional)
```

### 5. First run

```sh
scripts/run.sh
```

You should see `Titan on http://127.0.0.1:4180`. Open:

- <http://127.0.0.1:4180/app>: the full console
- <http://127.0.0.1:4180/>: the voice HUD. You can type to it without any mic setup.

Check it answers from another terminal:

```sh
curl -s http://127.0.0.1:4180/api/mode                 # {"mode": "idle", ...}
curl -s -X POST http://127.0.0.1:4180/api/ask -H 'Content-Type: application/json' \
     -d '{"text": "What needs my attention?"}'           # {"reply": "..."}
```

Stop it with `Ctrl+C`.

### 6. Optional: voice

```sh
brew install whisper-cpp ffmpeg
scripts/setup.sh --voice  # pinned Python packages, whisper model (~470 MB), echo-cancelled mic helper
scripts/run.sh --voice
```

Say "hello Titan". macOS asks for microphone permission the first time. Wear headphones or keep the speaker volume moderate so Titan does not hear itself.

### 7. Optional: start at login

```sh
scripts/install-launchd.sh --voice     # or without --voice; --remove to undo
```

Logs go to `~/Library/Logs/titan-os/`. Restart it with `launchctl kickstart -k gui/$(id -u)/io.github.titan-os.server`.

### 8. Upgrade

```sh
cd ~/titan-os
git pull
scripts/setup.sh                       # add --voice if you use voice; your .env and data/ are kept
launchctl kickstart -k gui/$(id -u)/io.github.titan-os.server    # or stop and start scripts/run.sh
```

Your settings (`.env`), database and keys (`data/`) and notes (`briefs/`) are git-ignored, so `git pull` never touches them.

### Uninstall

```sh
scripts/install-launchd.sh --remove
rm -rf ~/titan-os                      # this also deletes data/ (your database) and briefs/
```

## Run it privately

Titan can run commands and read files on your Mac, so it is built to be reachable **only by you**:

- **Default: this Mac only.** The server listens on `127.0.0.1`. Nothing else on your network can reach it, and it refuses requests from other websites open in your browser.
- **Your phone or another computer: a private network.** Use [Tailscale](https://tailscale.com) (free for personal use). Titan's phone page binds only to your Mac's Tailscale address and needs a passcode. Step-by-step setup, including an access rule that limits it to your own devices: [SECURITY.md](SECURITY.md#phone-and-remote-access-with-tailscale).
- **Never on the public internet.** Do not port-forward it, put it behind a public reverse proxy or tunnel, or run `tailscale funnel` on it. There is no safe public mode.

## Configuration

Everything is set in `.env`. [`.env.example`](.env.example) lists every setting with a comment. The ones you will most likely want:

| Variable | What it does |
| --- | --- |
| `TITAN_OWNER_NAME` | Your first name, used in the assistant's prompts. |
| `TITAN_OWNER_ABOUT` | One line about you, given to the brain as context. |
| `TITAN_NAME` | What the assistant is called, and its wake word. Default `Titan`. |
| `TITAN_BRAIN` | `claude` (Claude Code CLI, default) or `local` (OpenAI-compatible local server only). |
| `LMSTUDIO_URL`, `TITAN_LOCAL_MODEL` | Your local model server and model. The Models page and router use LM Studio's API; the chat fallback works with any OpenAI-compatible server (Ollama: `http://localhost:11434`). |
| `TITAN_WORKER_DIRS` | Folders background tasks may read and edit. Default `./workspace`. Keep it narrow. |
| `TITAN_VOICE` | macOS voice for `say` (`say -v '?'` lists them). |
| `SLACK_USER_TOKEN` | Optional: let Titan DM you or people you name. |

Settings that change while Titan runs (permission levels, router order, intel topics, quiet hours, knowledge folders, scheduled project jobs) live in the console's **Settings** page.

### Permission levels

Each action category has a level: 1 read-only, 2 runs without asking, 3 needs your approval, 4 never. Defaults: research and notes run at once; **tasks that get a shell** (fixing a script, editing cron), deleting files, account changes, sensitive system changes, money and purchases need approval. Posting to Slack channels always needs approval; DMs and new Google Docs run at once only when your own words ask for them (switch that off in Settings → tools).

### Calendar

Titan reads today's events from the claude.ai Google Calendar connector (run `/mcp` in Claude Code once and connect it), or from Calendar.app through the small native helper `scripts/setup.sh` builds.

## How it fits together

```
voice.py ──wake word, whisper──▶ server.py ──▶ brain: claude -p (stream) ──MCP──▶ titan/mcp_server.py ──▶ /api/tool
   (mic)                         │  HUD, console, phone, SSE             └─ fallback: local model
                                 └─ titan/: tasks + approvals, router, adapters (agents, launchd, cron, models),
                                    intel, knowledge (FTS5), briefing, proactive, projects, remote (phone)
```

One SQLite database (`data/titan.db`). No web framework, no build step: the server uses the Python standard library and the UI is plain HTML and JavaScript. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Roadmap

- Linux support (speech, services and calendar behind adapters)
- A settings page for integrations, instead of `.env`
- Other speech engines (Piper, ElevenLabs) and wake words
- Packaged install (Homebrew formula)
- A demo mode with sample data

## Development

```sh
python3 -m unittest discover -s tests -v     # tests (standard library only)
ruff check . && ruff format --check .        # lint and format (pip install ruff)
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for where things live and how to send a change.

## Security

Titan can run commands and edit files through the agents it starts. Read [SECURITY.md](SECURITY.md) for what it can reach, how it is locked down and how to run it privately, before you widen `TITAN_WORKER_DIRS` or turn on phone access. Report problems privately there.

## Credits

Created by **Victor Ukachukwu ([@thevicuka](https://github.com/thevicuka))**.

## License

[GNU AGPL-3.0](LICENSE). You can use, change and run Titan OS for free. If you run a changed version as a service for other people, you must share your changes under the same license.

### Third-party software

Titan OS ships no third-party code or models. The optional voice setup installs these on your machine under their own licenses:

- Python packages in `requirements-voice.txt` (MIT, BSD and Apache-2.0, all compatible with the AGPL).
- [whisper.cpp](https://github.com/ggml-org/whisper.cpp) and its `ggml-small.en` model (MIT).
- [openWakeWord](https://github.com/dscripka/openWakeWord) (Apache-2.0). Its pre-trained `hey_jarvis` model is licensed **CC BY-NC-SA 4.0** (non-commercial). Titan only uses it for the "jarvis" wake word; every other wake word uses whisper name-spotting.
