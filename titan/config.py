"""Configuration. Everything personal or machine-specific is read here, from the environment or from a .env
file in the project root (see .env.example). No third-party packages needed: the .env parser is built in.

Every setting is optional. With none set, Titan runs as "Titan" for an owner called "the user", keeps its data in
./data, and leaves out integrations that are not configured (Slack, PM Brain, whiteboard, job feed, ideas repo)."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path):
    """Minimal .env reader: KEY=value lines, # comments, optional quotes. Real environment variables win."""
    try:
        text = path.read_text()
    except OSError:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip().removeprefix("export ").strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        os.environ.setdefault(key, val)


_load_dotenv(ROOT / ".env")


def env(key, default=""):
    return os.environ.get(key, default)


def path_env(key, default=""):
    """A path setting, ~ expanded; relative paths are relative to the project root. Empty means not configured."""
    v = env(key, default)
    if not v:
        return None
    p = Path(v).expanduser()
    return p if p.is_absolute() else (ROOT / p)


# --- identity ---------------------------------------------------------------------------------------------
NAME = env("TITAN_NAME", "Titan")  # what the assistant is called (and the wake word, by default)
OWNER = env("TITAN_OWNER_NAME", "") or "the user"  # how the assistant refers to you in its prompts
OWNER_LABEL = env("TITAN_OWNER_NAME", "") or "User"  # speaker label in the conversation transcript
OWNER_ABOUT = env("TITAN_OWNER_ABOUT", "")  # one line about you, e.g. "a product manager in Berlin"
OWNER_PROFILE = env("TITAN_OWNER_PROFILE", "")  # what a job opportunity should fit, for research tasks

# --- server ---------------------------------------------------------------------------------------------
PORT = int(env("TITAN_PORT", "4180"))
DATA_DIR = path_env("TITAN_DATA_DIR", "data")
BRIEFS_DIR = path_env("TITAN_BRIEFS_DIR", "briefs")
LOG_DIR = path_env("TITAN_LOG_DIR", "~/Library/Logs/titan-os")
LAUNCHD_PREFIX = env("TITAN_LAUNCHD_PREFIX", "io.github.titan-os")  # launchd labels: <prefix>.server / <prefix>.voice

# --- brain ----------------------------------------------------------------------------------------------
BRAIN = env("TITAN_BRAIN", "claude")  # claude (Claude Code CLI) | local (OpenAI-compatible server)
CLAUDE_MODEL = env("TITAN_CLAUDE_MODEL", "sonnet")
LMSTUDIO_URL = env("LMSTUDIO_URL", "http://localhost:1234").rstrip("/").removesuffix("/v1")
LOCAL_MODEL = env("TITAN_LOCAL_MODEL", "")  # empty: use the router setting (changeable in the console)
VOICE = env("TITAN_VOICE", "Samantha")  # macOS `say` voice

# --- where agent workers may work -------------------------------------------------------------------------
# Folders that background "operator" tasks may read and edit (claude/codex --add-dir). Colon separated.
WORKER_DIRS = [str(Path(d).expanduser()) for d in env("TITAN_WORKER_DIRS", str(ROOT / "workspace")).split(":") if d]

# --- optional integrations (leave empty to switch off) ----------------------------------------------------
SLACK_TOKEN = env("SLACK_USER_TOKEN") or env("SLACK_BOT_TOKEN")
SLACK_ENV_FILE = path_env("TITAN_SLACK_ENV_FILE")  # or read the token from another app's .env
PM_BRAIN_DIR = path_env("TITAN_PM_BRAIN_DIR")  # a PM Brain checkout (notes + CLI); see docs/INTEGRATIONS.md
BOARD_URL = env("TITAN_BOARD_URL").rstrip("/")  # a whiteboard server with the board API, e.g. http://localhost:4173
BOARD_DIR = path_env("TITAN_BOARD_DIR")  # where to start that server from if it is not running
JOBS_FILE = path_env("TITAN_JOBS_FILE")  # JSON written by a job-search script; feeds the Opportunities page
IDEAS_INBOX = path_env("TITAN_IDEAS_INBOX", "data/ideas_inbox")
IDEAS_REPO = path_env("TITAN_IDEAS_REPO")  # code repo the ideas are scoped against (read-only)
EXTRA_KNOWLEDGE_DIRS = [d for d in env("TITAN_KNOWLEDGE_DIRS").split(":") if d]


# --- files no Claude CLI that Titan starts may read or write, whatever else it is allowed ----------------
# Claude Code permission rules: ~/ is your home folder, // an absolute path, ** any depth. Bash is a separate
# matter: shell-capable operator tasks need approval by default (see SECURITY.md).
_SECRET_PATHS = [
    "~/.ssh/**",
    "~/.aws/**",
    "~/.gnupg/**",
    "~/.config/gh/**",
    "~/.config/gcloud/**",
    "~/.kube/**",
    "~/.docker/**",
    "~/.netrc",
    "~/.git-credentials",
    "~/.npmrc",
    "~/.pypirc",
    "~/Library/Keychains/**",
    "**/.env",
    "**/.env.*",
    f"/{DATA_DIR}/tool.key",
    f"/{DATA_DIR}/remote.json",
    f"/{ROOT}/.env",
]
SECRET_DENY_RULES = ",".join(f"{t}({p})" for t in ("Read", "Edit", "Write") for p in _SECRET_PATHS)


def cli_cwd():
    """An empty folder the Claude CLI runs from, so it picks up no project files or instructions."""
    d = DATA_DIR / "cli-cwd"
    d.mkdir(parents=True, exist_ok=True)
    return d
