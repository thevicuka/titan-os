#!/usr/bin/env bash
# One-time setup for Titan OS on macOS.
#   scripts/setup.sh           server and console only
#   scripts/setup.sh --voice   also the always-on voice listener (Python packages, whisper model, mic helper)
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"
VOICE=0
[ "${1:-}" = "--voice" ] && VOICE=1

say_step() { printf '\n\033[1m==> %s\033[0m\n' "$1"; }
warn() { printf '\033[33m  ! %s\033[0m\n' "$1"; }

[ "$(uname)" = "Darwin" ] || { echo "Titan OS runs on macOS (it uses say, launchd, EventKit and the macOS mic)."; exit 1; }

say_step "Python"
# The server runs on any Python 3.10+. The voice listener's wake-word library needs onnxruntime, which ships wheels
# for Python 3.10 to 3.13 only, so with --voice prefer one of those.
pick_python() {
  local c
  if [ -n "${PYTHON:-}" ]; then echo "$PYTHON"; return; fi
  if [ "$VOICE" = 1 ]; then
    for c in python3.12 python3.11 python3.13 python3.10; do command -v $c >/dev/null && { echo $c; return; }; done
  fi
  echo python3
}
PY="$(pick_python)"
"$PY" -c 'import sys; assert sys.version_info >= (3, 10), sys.version' 2>/dev/null \
  || { echo "Python 3.10 or newer is needed (brew install python@3.12), or set PYTHON=/path/to/python3"; exit 1; }
if [ "$VOICE" = 1 ] && ! "$PY" -c 'import sys; assert sys.version_info < (3, 14)' 2>/dev/null; then
  echo "Voice needs Python 3.10-3.13 (for onnxruntime). Run: brew install python@3.12, then rm -rf .venv and run this again."; exit 1
fi
if [ -x .venv/bin/python ] && [ "$VOICE" = 1 ] && ! .venv/bin/python -c 'import sys; assert sys.version_info < (3, 14)' 2>/dev/null; then
  echo "The existing .venv uses $(.venv/bin/python --version), too new for the voice packages. Run: rm -rf .venv, then this again."; exit 1
fi
"$PY" -c 'import sqlite3; sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE t USING fts5(x)")' \
  || { echo "This Python's SQLite has no FTS5. Use Homebrew's python3."; exit 1; }
[ -d .venv ] || "$PY" -m venv .venv
echo "  .venv ready ($(.venv/bin/python --version))"

say_step "Settings"
if [ ! -f .env ]; then cp .env.example .env; echo "  created .env from .env.example: open it and set TITAN_OWNER_NAME"; else echo "  .env exists, left as is"; fi
chmod 600 .env                  # it can hold tokens: readable by you only
mkdir -p data briefs workspace
chmod 700 data                  # database, tool key and phone passcode hash

say_step "Brain"
if command -v claude >/dev/null; then echo "  Claude Code CLI found: $(command -v claude)"
else warn "Claude Code CLI not found. Install it (https://docs.claude.com/en/docs/claude-code) and run 'claude' once to log in, or set TITAN_BRAIN=local in .env."; fi
curl -s -m 2 "${LMSTUDIO_URL:-http://localhost:1234}/v1/models" >/dev/null && echo "  local model server answering" \
  || echo "  no local model server on :1234 (optional: LM Studio or Ollama, used as fallback and for simple tasks)"

say_step "Calendar helper (optional)"
if command -v swiftc >/dev/null; then
  swiftc -O native/cal.swift -o native/titan-cal -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker native/cal-Info.plist 2>/dev/null \
    && echo "  built native/titan-cal (reads today's events from Calendar.app; macOS asks for access on first use)" \
    || warn "could not build native/titan-cal; calendar falls back to the claude.ai Google Calendar connector"
else
  warn "swiftc not found (xcode-select --install). Skipping native helpers."
fi

if [ "$VOICE" = 1 ]; then
  say_step "Voice listener"
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q -r requirements-voice.txt || { echo "Could not install the voice packages (see above)."; exit 1; }
  .venv/bin/python -c "import openwakeword.utils as u; u.download_models(['hey_jarvis'])" >/dev/null 2>&1 || true
  echo "  python packages installed"
  for tool in whisper-cli ffmpeg; do
    command -v $tool >/dev/null || warn "$tool not found: brew install $([ $tool = whisper-cli ] && echo whisper-cpp || echo ffmpeg)"
  done
  mkdir -p models
  if [ ! -f models/ggml-small.en.bin ]; then
    echo "  downloading whisper model ggml-small.en.bin (~470 MB)"
    curl -L --fail -o models/ggml-small.en.bin.part https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small.en.bin \
      && mv models/ggml-small.en.bin.part models/ggml-small.en.bin
  fi
  if command -v swiftc >/dev/null; then
    swiftc -O native/mic.swift -o native/titan-mic && echo "  built native/titan-mic (echo-cancelled mic, lets you talk over Titan)" \
      || warn "could not build native/titan-mic; the listener uses ffmpeg instead"
  fi
fi

say_step "Done"
PORT=$(grep -E '^TITAN_PORT=' .env 2>/dev/null | cut -d= -f2); PORT=${PORT:-4180}
cat <<MSG
  Start it:            scripts/run.sh            (add --voice for the listener)
  Open:                http://127.0.0.1:$PORT/  (voice HUD)   and   /app  (full console)
  Start at login:      scripts/install-launchd.sh  $( [ "$VOICE" = 1 ] && echo "--voice" )
  Phone access:        docs/PHONE.md
MSG
