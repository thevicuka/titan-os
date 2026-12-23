# Security

Titan is a local assistant with real reach: it starts AI agents that can read files, run commands and send messages as you. This page says what it can do, how that is fenced in, how to run it privately, and what is still on you.

## Reporting a problem

Please do not open a public issue for security problems. Report them privately through
[GitHub security advisories](https://github.com/thevicuka/titan-os/security/advisories/new).
Include what you found, how to reproduce it, and the version or commit.

You should get a reply within 7 days. Once a fix is out, you will be credited in the release notes unless you prefer not to be.

## Supported versions

Only the latest commit on `main` gets security fixes.

## Threat model in one paragraph

Titan trusts **you** and **programs already running as you on this Mac**. It does not trust: other devices on your network, websites open in your browser, anything on the internet, and the text it reads (web pages, feeds, files, idea submissions, Slack messages), because that text can contain instructions aimed at the AI ("prompt injection"). The rules below keep those untrusted sources from acting through Titan without your click.

## What Titan can do on your machine

| Who | Can | Fenced by |
| --- | --- | --- |
| **The voice brain** (`claude -p`, per question) | Search the web, read files, write notes in `briefs/`, call Titan's tools | No shell (`Bash` denied). Writes only in `briefs/`. Credential files are denied to its Read/Edit/Write tools (`~/.ssh`, `~/.aws`, `~/.config/gh`, `~/.kube`, `~/.docker`, `.env` files, keychains, Titan's own keys; list in `titan/config.py`). |
| **Titan's tools** (about 30, over MCP) | Read the console, queue tasks, run a named scheduled job, read files in your home folder, Slack, Google Docs | Each is `read`, `local` or `external` (`titan/tools.py`). `read_file` / `list_folder` / `inspect_service` stay inside your home folder and refuse secrets. External tools become an approval showing the exact content, unless your **own words** asked for that kind of action in the last 5 minutes (a Slack DM, a new Google Doc). Channel posts always ask. A runaway guard falls back to asking after 8 automatic sends in 10 minutes. |
| **Background "operator" tasks** (category `automation`) | Run shell commands, edit files, edit cron and launchd jobs | **Need your approval by default** (permission level 3). Edits are limited to `TITAN_WORKER_DIRS` (default `./workspace`), but the shell runs as you and is **not a sandbox**: it can read anything you can. `sudo`, `git push`, `git reset --hard` and `security` (keychain) are denied, which is a guardrail, not a wall. Chat and ticket tokens (`SLACK_*`, `*_TOKEN`, `*_SECRET`, `*_API_KEY` except the model's own key) are removed from its environment. |
| **Research tasks** | Web search, read, write a brief | No shell, no edits outside `briefs/`. |
| **Scheduled jobs you name** | Run at once, with an undo that stops them and restores the files they are known to change | Only on a live request from you, one job at a time. Anything they post outside cannot be recalled. |

Approvals are decided only by you (the console, the HUD, the phone, or your own spoken "yes"/"approve"/"go ahead"). An agent can never approve its own request, and filler like "ok" or "sure" does not count as approval.

## How the server is locked down

- **Binds to `127.0.0.1` only.** The phone listener is a second socket on your Tailscale address only, never `0.0.0.0`.
- **Host check** on every request (stops DNS rebinding): only `127.0.0.1` / `localhost`, or your Tailscale name on the phone listener.
- **Cross-site requests refused** on every POST: a request carrying another site's `Origin` (or `Sec-Fetch-Site: cross-site`) gets a 403, so a web page you visit cannot ask the brain anything, mute the mic or press a console button. Console routes also need a custom `X-Titan` header, which forces a CORS preflight that Titan never grants.
- **No framing** (`X-Frame-Options: DENY`, `frame-ancestors 'none'`), `nosniff`, no referrer. Request bodies over 1 MB or not a JSON object are refused.
- **Tool bridge auth:** the MCP bridge the brain uses calls `/api/tool/*` with a random per-install key (`data/tool.key`, mode 600), compared in constant time. The phone can never call it.
- **Phone routes are an allowlist** (`titan/remote.py`): read the console, ask, approve or reject, focus, daily list. Never settings, knowledge folders or tools.
- **Your files:** `data/` is mode 700 and everything Titan writes there is created readable by you only (database, tool key, passcode hash, reports). `.env` is created mode 600.

## Where secrets live

| Secret | Where | Protection |
| --- | --- | --- |
| Claude Code sign-in | macOS keychain, managed by `claude` | Titan never reads it |
| `ANTHROPIC_API_KEY` (if you use one) | Your shell environment or `.env` | `.env` is mode 600 and git-ignored; passed only to the Claude CLI |
| `SLACK_USER_TOKEN` | `.env` (or another app's `.env` via `TITAN_SLACK_ENV_FILE`) | Read at call time, never logged, never put in prompts, removed from worker environments |
| Tool key | `data/tool.key` | Mode 600, random 256-bit, local only |
| Phone passcode | `data/remote.json` | scrypt hash (N=2^17, r=8, p=1, 16-byte salt), never stored in plain text; file mode 600 |
| Phone sessions | `data/remote.json` | Only SHA-256 hashes of 256-bit tokens; `HttpOnly`, `SameSite=Strict`, 30 days; `python -m titan.remote revoke` signs every phone out |

## Phone and remote access with Tailscale

Tailscale puts your Mac and your phone on a private network (a "tailnet") with end-to-end WireGuard encryption. Nothing is opened to the internet. It is free for personal use.

1. **Install Tailscale** on the Mac (`brew install --cask tailscale`, or the Mac App Store) and on the phone (App Store / Google Play). Sign in to the **same account** on both.
2. **Check the Mac has a Tailscale address:**
   ```sh
   tailscale ip -4                       # 100.x.y.z
   .venv/bin/python -m titan.remote status
   ```
3. **Set a phone passcode.** Use a long one (8 characters minimum; a 4-word phrase is better). It is hashed, never stored as typed.
   ```sh
   .venv/bin/python -m titan.remote set-passcode
   ```
4. **Restart Titan** (`scripts/run.sh`, or `launchctl kickstart -k gui/$(id -u)/io.github.titan-os.server`). The log says `phone access on http://100.x.y.z:4180/m (passcode required)`.
5. **On the phone**, with Tailscale on, open `http://<your-mac-name>.<your-tailnet>.ts.net:4180/m` (or `http://100.x.y.z:4180/m`) and sign in. Add it to the home screen.

**Limit it to your own devices.** A personal tailnet with only your devices needs nothing more. If other people are in your tailnet (family, a team), tag the Mac and allow only yourself to reach Titan's port. In the Tailscale admin console, **Access controls**, replace the default allow-all rule with something like:

```jsonc
{
  "tagOwners": { "tag:titan": ["you@example.com"] },
  "grants": [
    // only you, from any of your devices, may reach Titan's port on the tagged Mac
    { "src": ["you@example.com"], "dst": ["tag:titan"], "ip": ["tcp:4180"] },
    // keep whatever else your tailnet needs here; anything not granted is blocked
  ],
}
```

Then tag the Mac: `sudo tailscale up --advertise-tags=tag:titan` (or in the admin console, Machines, Edit tags). Use your own login in place of `you@example.com`. The [Tailscale grants docs](https://tailscale.com/kb/1324/grants) cover the full syntax.

**Do not:**

- run `tailscale funnel` on Titan's port: Funnel publishes it to the **public internet**;
- point `tailscale serve`, ngrok, Cloudflare Tunnel or a reverse proxy at `127.0.0.1:4180`: the Mac listener has no passcode because it trusts the local machine;
- port-forward 4180 on your router.

Lost a phone? `.venv/bin/python -m titan.remote revoke` signs every phone out; setting a new passcode does too.

## Running it safely

- Keep `TITAN_WORKER_DIRS` narrow: only folders you are happy for an agent to change.
- Read an operator task before you approve it. If you lower `automation` to level 2 in Settings, shell tasks start without asking.
- Content Titan reads can contain instructions. Titan treats it as data and keeps external actions behind approval, but read what it queues before you approve.
- Keep `data/` private and out of backups you share. It holds your chats, tasks and approvals.
- Review permission levels in Settings. Level 3 means "ask me first"; level 4 means never.

## Known limitations

- **The operator shell is not a sandbox.** Once you approve an `automation` task it runs commands as your user. Command deny rules are pattern-based and can be worked around by a determined model. Approve only tasks you have read.
- **Prompt injection is reduced, not solved.** A malicious page can still steer what the brain says, which tools it reads with, or what it queues for your approval. What it cannot do on its own: approve anything, post to a channel, run a shell task, or auto-send a DM you did not ask for.
- **Local processes are trusted.** Any program running as you can call the Mac listener. That is the same trust boundary as your shell.
- **The phone page is plain HTTP inside the tailnet.** Tailscale encrypts it end to end, so the cookie is not marked `Secure`.
- **macOS only.** Linux support is on the roadmap.
