"""Snapshot of existing work (files, folders, whole projects) that a session builds on.

Without context the panel researches from scratch. With context, Socrates copies the given
paths into <session>/context/ once, so every agent reads the same frozen state and nobody
can change the originals. Git projects are copied by `git ls-files` (respects .gitignore);
other folders skip the usual build and dependency directories. Large files are skipped and
listed in context/MANIFEST.md."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache",
             ".mypy_cache", ".ruff_cache", ".tox", "dist", "build", ".next", ".cache", "sessions",
             ".idea", ".vscode", ".DS_Store"}
MAX_FILE = 2 * 1024 * 1024
MAX_TOTAL = 200 * 1024 * 1024


def _git_files(folder: Path) -> list[Path] | None:
    """Files git would track in folder, or None when git does not apply: not a repo, or the
    folder itself is ignored (then the user clearly wants its contents anyway)."""
    try:
        ignored = subprocess.run(["git", "-C", str(folder), "check-ignore", "-q", "."],
                                 capture_output=True, timeout=30)
        if ignored.returncode == 0:
            return None
        out = subprocess.run(["git", "-C", str(folder), "ls-files", "-co", "--exclude-standard", "-z"],
                             capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return [folder / p for p in out.stdout.decode(errors="replace").split("\0") if p]


def _walk_files(folder: Path) -> list[Path]:
    files = []
    for root, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        files += [Path(root) / n for n in sorted(names) if n not in SKIP_DIRS]
    return files


def _target_name(target: Path, name: str) -> Path:
    out, n = target / name, 2
    while out.exists():
        out, n = target / f"{name}-{n}", n + 1
    return out


def snapshot(paths: list[Path], target: Path) -> dict:
    """Copy files and folders into target. Returns a summary for the session state."""
    target.mkdir(parents=True, exist_ok=True)
    total, copied, skipped, sources = 0, 0, [], []
    for raw in paths:
        src = raw.expanduser().resolve()
        if not src.exists():
            raise FileNotFoundError(f"Context path does not exist: {raw}")
        dest = _target_name(target, src.name)
        if src.is_file():
            pairs = [(src, dest)]
        else:
            files = _git_files(src)
            how = "git ls-files"
            if not files:  # not a repo, ignored folder, or nothing tracked
                files, how = _walk_files(src), "folder walk"
            pairs = [(f, dest / f.relative_to(src)) for f in files if f.is_file()]
        sources.append({"path": str(src), "as": dest.name,
                        "how": "file" if src.is_file() else how})
        for f, out in pairs:
            size = f.stat().st_size
            if size > MAX_FILE:
                skipped.append((str(f), f"{size / 1e6:.1f} MB, larger than 2 MB"))
                continue
            if total + size > MAX_TOTAL:
                skipped.append((str(f), "total context limit of 200 MB reached"))
                continue
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, out)
            total += size
            copied += 1
    write_manifest(target, sources, copied, total, skipped)
    return {"sources": sources, "files": copied, "bytes": total, "skipped": len(skipped)}


def write_manifest(target: Path, sources: list[dict], copied: int, total: int,
                   skipped: list[tuple[str, str]]) -> None:
    lines = ["# Context", "",
             "Existing work the user gave this session: a read only snapshot.", "",
             f"{copied} files, {total / 1e6:.1f} MB.", "", "## Sources", ""]
    lines += [f"- `{s['as']}/` from `{s['path']}` ({s['how']})" for s in sources]
    if skipped:
        lines += ["", f"## Not copied ({len(skipped)})", "",
                  "Still available at the original path if really needed.", ""]
        lines += [f"- `{p}`: {why}" for p, why in skipped[:100]]
        if len(skipped) > 100:
            lines.append(f"- ... and {len(skipped) - 100} more")
    (target / "MANIFEST.md").write_text("\n".join(lines) + "\n")
