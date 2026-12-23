#!/usr/bin/env bash
# Start Titan at login and keep it running (launchd user agents).
#   scripts/install-launchd.sh            server only
#   scripts/install-launchd.sh --voice    server and voice listener
#   scripts/install-launchd.sh --remove   stop and remove both
# Logs go to TITAN_LOG_DIR (default ~/Library/Logs/titan-os): launchd cannot write logs inside ~/Documents.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -x .venv/bin/python ] || { echo "Run scripts/setup.sh first."; exit 1; }
exec .venv/bin/python - "$@" <<'PY'
import os, plistlib, subprocess, sys
from pathlib import Path
sys.path.insert(0, os.getcwd())
from titan import config

root, py = Path.cwd(), str(Path.cwd() / ".venv/bin/python")
agents = Path.home() / "Library/LaunchAgents"
uid = os.getuid()
jobs = {"server": "server.py", "voice": "voice.py"}
want = ["server", "voice"] if "--voice" in sys.argv else ["server"]

def label(name): return f"{config.LAUNCHD_PREFIX}.{name}"

def unload(name):
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label(name)}"], capture_output=True)

if "--remove" in sys.argv:
    for name in jobs:
        unload(name)
        (agents / f"{label(name)}.plist").unlink(missing_ok=True)
    print("Removed the Titan launchd jobs.")
    sys.exit(0)

if str(root).startswith(str(Path.home() / "Documents")) or str(root).startswith(str(Path.home() / "Desktop")):
    print("Note: this folder is inside ~/Documents or ~/Desktop. macOS privacy rules can stop launchd from running it there.\n"
          "If the job keeps exiting, give your Python Full Disk Access, or move the folder (for example to ~/titan-os).")

config.LOG_DIR.mkdir(parents=True, exist_ok=True)
agents.mkdir(parents=True, exist_ok=True)
path = ":".join([str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"])
for name in want:
    log = str(config.LOG_DIR / f"{name}.log")
    plist = {"Label": label(name), "ProgramArguments": [py, str(root / jobs[name])], "WorkingDirectory": str(root),
             "RunAtLoad": True, "KeepAlive": True, "ProcessType": "Interactive",
             "EnvironmentVariables": {"PATH": path}, "StandardOutPath": log, "StandardErrorPath": log}
    f = agents / f"{label(name)}.plist"
    unload(name)
    with open(f, "wb") as fh:
        plistlib.dump(plist, fh)
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(f)], capture_output=True, text=True)
    print(f"{'Started' if r.returncode == 0 else 'Could not start'} {label(name)}  (log: {log}) {r.stderr.strip()}")
print(f"Restart later with: launchctl kickstart -k gui/{uid}/{label('server')}")
PY
