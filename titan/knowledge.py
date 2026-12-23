"""Knowledge hub: approved directories only, FTS5 index (lexical, stemmed), readers for md/txt/csv/html/pdf/docx/xlsx/pptx."""

import csv
import io
import os
import re
import subprocess
import time
import zipfile
from pathlib import Path

from .core import one, publish, rows, run, set_setting, setting

EXT = {".md", ".txt", ".csv", ".html", ".htm", ".pdf", ".docx", ".xlsx", ".pptx", ".json", ".py"}
MAX_BYTES = 8 * 2**20
SKIP = {".git", "node_modules", ".venv", "__pycache__", ".obsidian", "dist", "build"}
SENSITIVE = re.compile(r"(\.env|secret|credential|password|token|id_rsa|\.pem$|\.key$)", re.I)
STATE = {"indexing": False, "last": None}


def dirs():
    return [Path(d).expanduser() for d in setting("knowledge")["dirs"]]


def allowed(path):
    p = Path(path).expanduser().resolve()
    return any(
        str(p).startswith(str(d.resolve()) + os.sep) or p == d.resolve() for d in dirs()
    ) and not SENSITIVE.search(p.name)


def _zip_text(path, pattern):
    out = []
    with zipfile.ZipFile(path) as z:
        for n in sorted(z.namelist()):
            if re.match(pattern, n):
                out.append(re.sub(r"<[^>]+>", " ", z.read(n).decode("utf8", "ignore")))
    return " ".join(out)


def read_text(path):
    p = Path(path)
    ext = p.suffix.lower()
    if ext in (".md", ".txt", ".json", ".py"):
        return p.read_text(errors="replace")
    if ext in (".html", ".htm"):
        return re.sub(
            r"\s+", " ", re.sub(r"<(script|style).*?</\1>|<[^>]+>", " ", p.read_text(errors="replace"), flags=re.S)
        )
    if ext == ".csv":
        return "\n".join(" | ".join(r) for r in list(csv.reader(io.StringIO(p.read_text(errors="replace"))))[:3000])
    if ext == ".pdf":
        return subprocess.run(["pdftotext", "-q", str(p), "-"], capture_output=True, text=True, timeout=60).stdout
    if ext == ".docx":
        return _zip_text(p, r"word/document\.xml")
    if ext == ".pptx":
        return _zip_text(p, r"ppt/slides/slide\d+\.xml")
    if ext == ".xlsx":
        return _zip_text(p, r"xl/(sharedStrings|worksheets/sheet\d+)\.xml")
    return ""


def index_all():
    if STATE["indexing"]:
        return {"ok": False, "error": "already indexing"}
    STATE["indexing"] = True
    n_new = n_skip = n_err = 0
    try:
        seen = set()
        for d in dirs():
            if not d.exists():
                continue
            for root, ds, fs in os.walk(d):
                ds[:] = [x for x in ds if x not in SKIP and not x.startswith(".")]
                for f in fs:
                    p = Path(root) / f
                    if p.suffix.lower() not in EXT or SENSITIVE.search(f):
                        continue
                    try:
                        st = p.stat()
                        if st.st_size > MAX_BYTES:
                            continue
                        seen.add(str(p))
                        row = one("SELECT mtime FROM kfiles WHERE path=?", (str(p),))
                        if row and row["mtime"] == st.st_mtime:
                            n_skip += 1
                            continue
                        text = read_text(p)
                        title = next((ln.lstrip("# ").strip() for ln in text.splitlines() if ln.strip()), p.name)[:120]
                        run("DELETE FROM kfts WHERE path=?", (str(p),))
                        run("INSERT INTO kfts(path,title,body) VALUES(?,?,?)", (str(p), title, text[:400000]))
                        run(
                            "INSERT OR REPLACE INTO kfiles(path,mtime,size,title,chars,indexed,error) VALUES(?,?,?,?,?,?,NULL)",
                            (str(p), st.st_mtime, st.st_size, title, len(text), time.time()),
                        )
                        n_new += 1
                    except Exception as exc:
                        n_err += 1
                        run(
                            "INSERT OR REPLACE INTO kfiles(path,mtime,size,title,chars,indexed,error) VALUES(?,?,?,?,?,?,?)",
                            (str(p), 0, 0, p.name, 0, time.time(), str(exc)[:120]),
                        )
        for r in rows("SELECT path FROM kfiles"):  # drop files that vanished or left the approved dirs
            if r["path"] not in seen:
                run("DELETE FROM kfiles WHERE path=?", (r["path"],))
                run("DELETE FROM kfts WHERE path=?", (r["path"],))
        STATE["last"] = time.time()
        publish("knowledge.indexed", new=n_new, unchanged=n_skip, errors=n_err)
        return {"ok": True, "indexed": n_new, "unchanged": n_skip, "errors": n_err}
    finally:
        STATE["indexing"] = False


def search(q, limit=15):
    q = re.sub(r"[^\w\s]", " ", q).strip()
    if not q:
        return []
    terms = " OR ".join(f'"{t}"' for t in q.split()[:12])
    try:
        return rows(
            """SELECT path, title, snippet(kfts, 2, '[', ']', ' … ', 24) snippet, bm25(kfts, 0, 4, 1) rank
                       FROM kfts WHERE kfts MATCH ? ORDER BY rank LIMIT ?""",
            (terms, limit),
        )
    except Exception:
        return []


def status():
    return {
        "dirs": [str(d) for d in dirs()],
        "exists": [d.exists() for d in dirs()],
        "files": one("SELECT COUNT(*) n FROM kfiles")["n"],
        "errors": one("SELECT COUNT(*) n FROM kfiles WHERE error IS NOT NULL")["n"],
        "indexing": STATE["indexing"],
        "last": STATE["last"],
        "recent": rows("SELECT path,title,indexed FROM kfiles WHERE error IS NULL ORDER BY indexed DESC LIMIT 8"),
        "search": "lexical full-text (stemmed, ranked). Semantic/embedding search is not enabled.",
    }


def browse(path):
    p = Path(path).expanduser()
    if not allowed(p) and p.resolve() not in [d.resolve() for d in dirs()]:
        return {"ok": False, "error": "outside approved directories"}
    items = []
    for c in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:200]:
        if c.name.startswith(".") or SENSITIVE.search(c.name):
            continue
        items.append(
            {"name": c.name, "path": str(c), "dir": c.is_dir(), "size": c.stat().st_size if c.is_file() else None}
        )
    return {"ok": True, "path": str(p), "items": items}


def read_file(path):
    if not allowed(path):
        return {"ok": False, "error": "outside approved directories (or a sensitive file name)"}
    try:
        return {"ok": True, "path": path, "text": read_text(path)[:60000]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def add_dir(path):
    p = Path(path).expanduser()
    if not p.is_dir():
        return {"ok": False, "error": "not a directory"}
    if str(p.resolve()) in ("/", str(Path.home().resolve())):
        return {"ok": False, "error": "too broad: pick a specific folder"}
    cur = setting("knowledge")["dirs"]
    set_setting("knowledge", {"dirs": cur + [str(path)] if str(path) not in cur else cur})
    return {"ok": True}


def remove_dir(path):
    set_setting("knowledge", {"dirs": [d for d in setting("knowledge")["dirs"] if d != path]})
    return {"ok": True}
