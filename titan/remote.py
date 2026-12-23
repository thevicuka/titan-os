"""Remote (phone) access: a second listener bound ONLY to the Tailscale address, behind a passcode.
Nothing is exposed unless a passcode has been set AND a Tailscale address exists. No plaintext secrets stored:
the passcode is a salted scrypt hash, session tokens are stored as sha256. Failed logins are rate-limited per IP.
Set the passcode locally with:  .venv/bin/python -m titan.remote set-passcode   (prompts, never echoes)"""

import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time

from titan import config

FILE = config.DATA_DIR / "remote.json"
SESSION_DAYS = 30
MAX_FAILS, LOCK_S = 5, 600  # per address: 5 wrong passcodes lock that address for 10 minutes
MAX_FAILS_ALL = 20  # all addresses together: 20 wrong passcodes in 10 minutes lock the phone login for everyone
SCRYPT_N = 2**17  # OWASP's recommended scrypt cost (N=2^17, r=8, p=1); about 128 MB and ~0.3 s per check
_lock = threading.Lock()
_fails = {}  # ip -> [count, first_ts]
_all_fails = []  # timestamps of recent failures from any address


def _load():
    try:
        return json.loads(FILE.read_text())
    except Exception:
        return {}


def _save(d):
    FILE.parent.mkdir(exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # never readable by others, not even briefly
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(d))
    os.chmod(tmp, 0o600)
    tmp.replace(FILE)


def _scrypt(pw, salt, n=SCRYPT_N):
    return hashlib.scrypt(pw.encode(), salt=salt, n=n, r=8, p=1, dklen=32, maxmem=256 * 1024 * 1024)


def configured():
    return bool(_load().get("hash"))


def set_passcode(pw):
    if len(pw) < 8:
        raise ValueError("passcode must be at least 8 characters")
    salt = secrets.token_bytes(16)
    d = _load()
    d.update(
        {"salt": salt.hex(), "hash": _scrypt(pw, salt).hex(), "n": SCRYPT_N, "tokens": {}}
    )  # changing it signs every phone out
    _save(d)


def locked(ip):
    now = time.time()
    with _lock:
        _all_fails[:] = [t for t in _all_fails if now - t < LOCK_S]
        if len(_all_fails) >= MAX_FAILS_ALL:
            return True
        c = _fails.get(ip)
        return bool(c and c[0] >= MAX_FAILS and now - c[1] < LOCK_S)


def login(pw, ip):
    """Returns a session token or None. Constant-time compare; lockout after repeated failures."""
    if locked(ip):
        return None
    d = _load()
    ok = False
    if d.get("hash"):
        # records made before the cost was raised carry no "n" and used 2^14
        ok = hmac.compare_digest(_scrypt(pw or "", bytes.fromhex(d["salt"]), int(d.get("n", 2**14))).hex(), d["hash"])
    with _lock:
        if not ok:
            c = _fails.get(ip)
            if not c or time.time() - c[1] > LOCK_S:
                c = _fails[ip] = [0, time.time()]
            c[0] += 1
            _all_fails.append(time.time())
            return None
        _fails.pop(ip, None)
    tok = secrets.token_urlsafe(32)
    now = time.time()
    toks = {k: v for k, v in d.get("tokens", {}).items() if v > now}
    toks[hashlib.sha256(tok.encode()).hexdigest()] = now + SESSION_DAYS * 86400
    d["tokens"] = toks
    _save(d)
    return tok


def valid(tok):
    if not tok:
        return False
    d = _load()
    exp = d.get("tokens", {}).get(hashlib.sha256(tok.encode()).hexdigest())
    return bool(exp and exp > time.time())


def logout(tok):
    d = _load()
    d.get("tokens", {}).pop(hashlib.sha256((tok or "").encode()).hexdigest(), None)
    _save(d)


def tailscale_ip():
    """The Mac's 100.64.0.0/10 address (Tailscale). Parsed from ifconfig so it works with the app or the CLI."""
    try:
        out = subprocess.run(["/sbin/ifconfig"], capture_output=True, text=True, timeout=4).stdout
    except Exception:
        return None
    for m in re.finditer(r"inet (100\.(\d+)\.\d+\.\d+) ", out):
        if 64 <= int(m.group(2)) <= 127:
            return m.group(1)
    return None


def host_ok(host_header, ip):
    h = (host_header or "").split(":")[0].lower()
    return h == ip or h.endswith(".ts.net")


# routes a phone may call (everything else is local-Mac only)
ALLOW_GET = re.compile(r"^(/m|/app|/brain-graph\.js|/api/v2/(?!knowledge|settings).+)$")
ALLOW_POST = re.compile(
    r"^/api/ask$|^/api/v2/(tasks|next/do|daily|daily/\w+|focus/(start|stop)|briefings/generate|notifications/(read|read_all)|"
    r"tasks/\w+/(cancel|retry)|approvals/\w+/(approve|reject)|agents/.+/(pause|resume)|workflows/.+/run|opportunities/state|brain/capture|next/(dismiss|restore)|approvals/clear_history|tasks/clear_completed|intel/refresh|intel/\w+/(read|unread|bookmark|unbookmark)|ptasks/\w+/update)$"
)

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "set-passcode":
        if sys.stdin.isatty():
            a, b = getpass.getpass("New remote passcode (8+ chars): "), getpass.getpass("Repeat: ")
        else:  # no terminal (e.g. run from a chat tool): ask through a macOS dialog with hidden input

            def _ask(msg):
                script = f'text returned of (display dialog "{msg}" default answer "" with hidden answer with title "Titan remote access" buttons {{"Cancel","OK"}} default button "OK")'
                r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
                if r.returncode != 0:
                    sys.exit("Cancelled; nothing saved.")
                return r.stdout.rstrip("\n")

            a = _ask("Choose a passcode for phone access (8+ characters):")
            b = _ask("Type it again to confirm:")
        if a != b:
            sys.exit("Passcodes differ; nothing saved.")
        set_passcode(a)
        print(
            "Saved. All phones are signed out. Restart Titan to start the remote listener:\n  launchctl kickstart -k gui/$(id -u)/"
            + config.LAUNCHD_PREFIX
            + ".server   (or restart ./scripts/run.sh)"
        )
    elif cmd == "status":
        print({"passcode_set": configured(), "tailscale_ip": tailscale_ip()})
    elif cmd == "revoke":
        d = _load()
        d["tokens"] = {}
        _save(d)
        print("All phone sessions revoked.")
    else:
        print("usage: python -m titan.remote [set-passcode|status|revoke]")
