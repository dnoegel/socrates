"""Download the sources in the library so every agent (and the user) can read them locally.

Files land in library/docs/: the original (.pdf/.html) plus a plain text version (.txt) that
any agent or tool can process. library/docs/index.jsonl maps URL to files."""

from __future__ import annotations

import fcntl
import hashlib
import ipaddress
import json
import re
import shutil
import socket
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse

USER_AGENT = "Mozilla/5.0 (compatible; socrates-research-fetcher)"
MAX_BYTES = 25 * 1024 * 1024


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "pre", "section", "article"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.skip = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        if tag == "title":
            self._in_title = True
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self.skip:
            self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts)
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def html_to_text(html: str) -> tuple[str, str]:
    parser = _TextExtractor()
    parser.feed(html)
    return parser.title.strip(), parser.text()


def pdf_to_text(data: bytes, path: Path | None = None) -> str:
    """Prefer poppler's pdftotext (better layout), fall back to pypdf."""
    if path is not None and shutil.which("pdftotext"):
        try:
            out = subprocess.run(["pdftotext", "-enc", "UTF-8", str(path), "-"],
                                 capture_output=True, timeout=120)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.decode(errors="replace").strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(data))
    return "\n\n".join((page.extract_text() or "") for page in reader.pages).strip()


def normalize_url(url: str) -> str:
    """Prefer the full text where the URL is a landing page we know."""
    m = re.match(r"https?://arxiv\.org/abs/([^?#]+)", url)
    if m:
        return f"https://arxiv.org/pdf/{m.group(1)}"
    m = re.match(r"https?://openreview\.net/forum\?id=([^&#]+)", url)
    if m:
        return f"https://openreview.net/pdf?id={m.group(1)}"
    return url


def is_public_http(url: str) -> bool:
    """Only fetch public http(s) hosts: no localhost or private networks."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return False
    return True


def _slug(text: str, url: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:50] or "doc"
    return f"{base}-{hashlib.sha1(url.encode()).hexdigest()[:8]}"


def fetch_one(source: dict, folder: Path, timeout: int = 30) -> dict:
    url = source["url"]
    entry = {"url": url, "title": source.get("title", ""), "found_by": source.get("found_by", ""),
             "type": source.get("type", ""), "status": "skipped"}
    target = normalize_url(url)
    if not is_public_http(target):
        entry["error"] = "not a public http(s) url"
        return entry
    try:
        req = urllib.request.Request(target, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            data = resp.read(MAX_BYTES + 1)
    except Exception as exc:  # network errors are expected for some sources
        entry.update(status="failed", error=str(exc)[:200])
        return entry
    if len(data) > MAX_BYTES:
        entry.update(status="failed", error="larger than 25 MB")
        return entry
    name = _slug(source.get("title") or urlparse(target).path, url)
    try:
        if ctype == "application/pdf" or data[:5] == b"%PDF-":
            (folder / f"{name}.pdf").write_bytes(data)
            text = pdf_to_text(data, folder / f"{name}.pdf")
            entry["file"] = f"{name}.pdf"
        elif "html" in ctype:
            html = data.decode(errors="replace")
            (folder / f"{name}.html").write_text(html)
            title, text = html_to_text(html)
            entry["title"] = entry["title"] or title
            entry["file"] = f"{name}.html"
        elif ctype.startswith("text/") or ctype in ("application/json", "application/x-ndjson"):
            text = data.decode(errors="replace")
        else:
            entry.update(status="skipped", error=f"unsupported content type {ctype}")
            return entry
    except Exception as exc:
        entry.update(status="failed", error=f"could not extract text: {str(exc)[:150]}")
        return entry
    (folder / f"{name}.txt").write_text(f"Source: {url}\n\n{text}")
    entry.update(status="ok", text=f"{name}.txt", content_type=ctype, bytes=len(data),
                 chars=len(text))
    return entry


@contextmanager
def _locked(folder: Path):
    """Serialize index updates across agent processes."""
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".lock").open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def lookup(folder: Path, url: str) -> dict | None:
    for e in read_sources(folder / "index.jsonl"):
        if e["url"] == url and e.get("status") == "ok":
            return e
    return None


def get_doc(folder: Path, url: str, title: str = "", found_by: str = "") -> dict:
    """Return the stored document for a URL, downloading and converting it on first use."""
    hit = lookup(folder, url)
    if hit:
        return hit
    with _locked(folder):
        hit = lookup(folder, url)  # another agent may have fetched it meanwhile
        if hit:
            return hit
        entry = fetch_one({"url": url, "title": title, "found_by": found_by}, folder)
        with (folder / "index.jsonl").open("a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry


def read_sources(path: Path) -> list[dict]:
    out = []
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("url"), str):
            out.append(obj)
    return out


def fetch_library_docs(library: Path, max_docs: int = 80, workers: int = 6) -> tuple[int, int]:
    """Fetch sources from library/sources.jsonl that are not downloaded yet.
    Returns (fetched ok, attempted)."""
    folder = library / "docs"
    folder.mkdir(parents=True, exist_ok=True)
    index = folder / "index.jsonl"
    done = {e["url"] for e in read_sources(index) if e.get("status") == "ok"}
    todo, seen = [], set(done)
    for s in read_sources(library / "sources.jsonl"):
        if s["url"] not in seen:
            seen.add(s["url"])
            todo.append(s)
    budget = max(0, max_docs - len(done))
    # High relevance first.
    rank = {"high": 0, "medium": 1, "low": 2}
    todo = sorted(todo, key=lambda s: rank.get(str(s.get("relevance", "")).lower(), 3))[:budget]
    if not todo:
        return 0, 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda s: get_doc(folder, s["url"], s.get("title", ""),
                                                  s.get("found_by", "")), todo))
    return sum(e.get("status") == "ok" for e in results), len(results)
