"""Did the build Mac compile the commit it was given?

A sync that compares size and time can leave an old file behind, and Xcode then builds it
without a word. So the Mac's copy is listed file by file, as git would hash each one, and
compared with the commit: once after the sync and again after the archive. `listing` runs on
the Mac (this file is sent there), the rest here, so nothing from the package is imported.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys

#: What Xcode, SwiftPM and Finder write into a project folder by themselves.
TOOL_MADE = {".swiftpm", "xcuserdata", ".DS_Store"}


def blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _hash(path: str) -> str:
    if os.path.islink(path):
        return blob(os.fsencode(os.readlink(path)))
    with open(path, "rb") as f:
        return blob(f.read())


def listing(root: str) -> dict[str, str]:
    """{path below root: git's hash of the file there}."""
    out = {}
    for folder, dirs, files in os.walk(root):
        links = [d for d in dirs if os.path.islink(os.path.join(folder, d))]
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in files + links:
            path = os.path.join(folder, name)
            if name != ".git" and (os.path.islink(path) or os.path.isfile(path)):
                out[os.path.relpath(path, root)] = _hash(path)
    return out


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout.strip()


def committed(repo: str, commit: str) -> dict[str, str]:
    raw = subprocess.run(["git", "-C", repo, "ls-tree", "-r", "-z", commit], capture_output=True, check=True).stdout
    out = {}
    for line in raw.split(b"\0"):
        if line:
            meta, path = line.split(b"\t", 1)
            _, kind, sha = meta.decode().split()
            if kind == "blob":  # a submodule is a commit of another repository
                out[os.fsdecode(path)] = sha
    return out


def _filtered(repo: str, path: str, want: str, have: str) -> bool:
    """Git LFS and line-ending rules store something else than what is checked out."""
    local = os.path.join(repo, path)
    try:
        return _hash(local) == have and git(repo, "hash-object", "--path", path, "--", local) == want
    except (OSError, subprocess.CalledProcessError):
        return False


def compare(repo: str, commit: str, found: dict[str, str], app_dir: str) -> dict[str, list[str]]:
    """changed: committed files with other content on the Mac.
    missing: committed files of the app's own folder that aren't there (an exclude can do that).
    extra: files there that aren't in the commit, except what Xcode writes itself."""
    want = committed(repo, commit)
    # A Mac's disk keeps one spelling of Store/ and store/, whichever came first.
    absent = {f.casefold(): f for f in want if f not in found}
    found = {f if f in want else absent.get(f.casefold(), f): sha for f, sha in found.items()}
    inside = "" if app_dir in ("", ".") else app_dir.rstrip("/") + "/"
    made = lambda path: any(part in TOOL_MADE or part.endswith(".xcworkspace") for part in path.split("/"))  # noqa: E731
    return {"changed": sorted(f for f in found if f in want and found[f] != want[f]
                              and not _filtered(repo, f, want[f], found[f])),
            "missing": sorted(f for f in want if f not in found and f.startswith(inside)),
            "extra": sorted(f for f in found if f not in want and not made(f))}


if __name__ == "__main__":
    print(json.dumps(listing(sys.argv[1])))
