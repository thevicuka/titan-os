# Phone access

Titan can serve a mobile page (`/m`) to your phone: ask questions, see the queue, approve or reject, start a focus session. It is off until you set it up, and it is never on the open internet.

## How it is protected

- A second listener binds **only** to your Mac's [Tailscale](https://tailscale.com) address. Without a Tailscale address, or without a passcode, it does not start. It never binds to `0.0.0.0`.
- A passcode, stored as a salted scrypt hash (N=2^17, r=8, p=1). Sessions are `HttpOnly`, `SameSite=Strict` cookies (30 days), stored as SHA-256 hashes.
- Failed logins are rate-limited: 5 wrong passcodes lock that address for 10 minutes, and 20 from all addresses together lock the login for everyone for 10 minutes.
- An allowlist of routes: the phone can read the console and approve, but cannot change settings, knowledge folders, or call the brain's tools directly.

## Set it up

The full walkthrough, including a Tailscale access rule that limits Titan to your own devices, is in [SECURITY.md](../SECURITY.md#phone-and-remote-access-with-tailscale). Short version:


1. Install Tailscale on the Mac and the phone and sign both into the same tailnet.
2. Set a passcode (8+ characters):
   ```sh
   .venv/bin/python -m titan.remote set-passcode
   ```
3. Restart Titan (`scripts/run.sh`, or `launchctl kickstart -k gui/$(id -u)/io.github.titan-os.server`).
4. On the phone open `http://<your-mac>.<tailnet>.ts.net:4180/m` (or the Mac's 100.x address) and sign in. Add it to the home screen.

Check: `.venv/bin/python -m titan.remote status`. Sign every phone out: `.venv/bin/python -m titan.remote revoke`.
