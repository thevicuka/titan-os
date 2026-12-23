# Contributing to Titan OS

Thanks for helping. Titan is small on purpose: a Python standard-library server, plain HTML and JavaScript, no build step, one SQLite file.

## Run it locally

```sh
scripts/setup.sh
scripts/run.sh          # http://127.0.0.1:4180/app
```

To keep your real data out of the way while you work, point Titan at a scratch folder:

```sh
TITAN_DATA_DIR=/tmp/titan-dev TITAN_BRIEFS_DIR=/tmp/titan-dev/briefs TITAN_PORT=4390 python3 server.py
```

## Before you open a pull request

```sh
pip install ruff==0.17.6                     # once
ruff check . && ruff format --check .        # lint and format (config in pyproject.toml)
python3 -m unittest discover -s tests -v     # tests, standard library only
```

CI runs the same: lint on Linux, tests on macOS with Python 3.10, 3.12 and 3.13.
Changes to the voice packages go in `requirements-voice.in`; regenerate the pinned `requirements-voice.txt` with the command at the top of that file.

## Where things live

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). In short: `server.py` (HTTP, brain, speech), `voice.py` (listener), `titan/` (everything else), `ui/` (pages), `native/` (Swift helpers).

## Guidelines

- Keep pull requests small and focused. One change per PR.
- Do not add a dependency to the server. The voice listener may use packages in `requirements-voice.txt`; say why in the PR if you add one.
- Anything that acts outside the Mac (posting, sending, spending, deleting, account changes) must go through the approval gate in `titan/tools.py` / `titan/tasks.py`. Never let the model approve its own request.
- New settings go in `titan/config.py` and `.env.example`, with a comment, and must be optional.
- Never commit secrets, `.env` files, your `data/` folder or personal paths.
- Security-relevant changes (new tools, routes, listeners, anything that runs a CLI) need a test in `tests/test_security.py` and a line in [SECURITY.md](SECURITY.md).

## License

By contributing, you agree that your contributions are licensed under the GNU AGPL-3.0, the same license as the project.
