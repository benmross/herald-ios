"""When a TestFlight upload may go out without a tap: only to the owner's own testers, and only
code that passed the owner's test gate.

The owner turns it on per app, in `ios.testflight_no_tap`:

  {"com.example.app": {"gate": "tools/gate.sh --check",
                       "origin": "https://github.com/example/app.git",
                       "settings": ["APP_LINK_URL"], "forbid": ["DEBUG_MENU"]}}

  gate      run in the checkout; exit 0 only when exactly this code passed
  origin    the repository this app is built from. Without it, a payload could name any
            repository, with a gate of its own that always passes
  settings  optional: the build settings an upload may change (any other one needs a tap)
  forbid    optional: markers the upload must have searched the app's binary for

There is no permit to hand out. `testflight.perform` is the one function that uploads, for a tap
and without one, and when red.py is not carrying out an approval it asks `refusals` itself, right
before altool, with nothing taken from its caller but the payload. The payload is only data: every
answer comes from the setting, git, App Store Connect, the gate and the record `testflight.build`
wrote. No approval is pretended either, so `client.write` still refuses App Review, testers,
groups and offers. This holds against any payload. It cannot hold against a program that edits the
owner's settings or Herald's own files, which nothing in the same user account can.
"""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

from . import beta
from .client import AscError, Client
from .source import git

GATE_TIMEOUT = 1800
NEEDED, OPTIONAL = {"gate", "origin"}, {"settings", "forbid"}


class NeedsTap(AscError):
    """An upload that may not go out without a tap, with every reason why."""

    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def herald():
    """Make Herald's own package importable from a script, and return it."""
    try:
        import herald as package
    except ImportError:
        found = shutil.which("herald")
        if not found:
            raise AscError("the herald command is not on PATH") from None
        sys.path.append(str(pathlib.Path(found).resolve().parents[1] / "lib"))
        import herald as package
    return package


# -- the owner's setting --------------------------------------------------------
def allowed() -> dict:
    """The setting as it is on disk now; the owner may have changed it during a build."""
    herald()
    from herald import config
    config.reload()
    value = config.get("ios.testflight_no_tap")
    return value if isinstance(value, dict) else {}


def _entry(bundle_id: str) -> dict:
    e = allowed().get(bundle_id)
    if e is None:
        raise NeedsTap([f"{bundle_id} is not in ios.testflight_no_tap"])
    text = lambda v: isinstance(v, str) and bool(v.strip())  # noqa: E731
    if not isinstance(e, dict) or not NEEDED <= set(e) or set(e) - NEEDED - OPTIONAL \
            or not all(text(e[k]) for k in NEEDED) or e["origin"].startswith("-") \
            or not all(isinstance(e.get(k, []), list) and all(map(text, e.get(k, []))) for k in OPTIONAL):
        raise NeedsTap([f"{bundle_id}'s entry in ios.testflight_no_tap needs gate and origin "
                        "(optional: settings and forbid, both lists)"])
    return e


# -- the conditions: each returns, or raises with the reason --------------------
def _payload(e: dict, p: dict) -> None:
    other = sorted(set(p.get("settings") or {}) - set(e.get("settings", [])))
    if other:
        raise AscError("it changes build settings its no-tap entry doesn't list: " + ", ".join(other))
    unchecked = [s for s in e.get("forbid", []) if s not in (p.get("forbid") or [])]
    if unchecked:
        raise AscError("the binary wasn't searched for " + ", ".join(map(repr, unchecked)))


def _built(p: dict, record: dict | None) -> None:
    if record is None:
        raise AscError("there is no record that these bytes were built from this commit")
    for key, says in (("extra", "that aren't in the commit"), ("missing", "less than the commit has in the app's folder")):
        files = record["source"][key]
        if files:
            raise AscError(f"the build Mac's copy had {len(files)} file{'s' * (len(files) != 1)} {says}: "
                           + ", ".join(files[:3]) + (" and more" if len(files) > 3 else ""))


def _internal_only(c: Client, app_id: str, p: dict) -> None:
    # Anything Apple does not plainly call internal counts as external.
    external = [g for g in beta._groups(c, app_id) if g["attributes"].get("isInternalGroup") is not True]
    auto = [g["attributes"].get("name") or "?" for g in external if g["attributes"].get("hasAccessToAllBuilds")]
    if auto:
        raise AscError("an external group gets every build: " + ", ".join(auto))
    if external and c.get(f"/v1/builds?filter[app]={app_id}&filter[version]={p['build']}"
                          f"&filter[preReleaseVersion.version]={p['version']}"
                          f"&filter[betaGroups]={','.join(g['id'] for g in external)}&limit=1")["data"]:
        raise AscError("this build number is assigned to an external group")


def _pushed(e: dict, p: dict) -> None:
    """Ask the repository in the setting itself, from an empty one, so nothing in the checkout
    (its remotes, its config, its idea of origin/main) can answer instead."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    run = lambda *a: subprocess.run(["git", *a], cwd=tmp, env=env, capture_output=True, text=True,  # noqa: E731
                                    stdin=subprocess.DEVNULL, timeout=300)
    with tempfile.TemporaryDirectory(prefix="ios-pushed-") as tmp:
        run("init", "-q")
        run("remote", "add", "origin", e["origin"])
        got = run("fetch", "-q", "--filter=tree:0", "origin", "+refs/heads/*:refs/pushed/*")
        if got.returncode:
            raise AscError("its origin could not be read, so it isn't known whether the commit is pushed")
        if not run("for-each-ref", "--contains", p["commit"], "--count=1", "refs/pushed/").stdout.strip():
            raise AscError(f"{p['commit'][:7]} is not pushed to its origin")


def _gate(e: dict, p: dict) -> None:
    try:
        r = subprocess.run(["bash", "-c", e["gate"]], cwd=p["repo"], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, errors="replace", timeout=GATE_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AscError(f"the test gate did not run ({type(exc).__name__})") from None
    if r.returncode:
        said = ((r.stdout + r.stderr).strip().splitlines() or [""])[-1]
        said = re.sub(r"[^\w .,:;()/#+-]", " ", said).strip()[:160]
        raise AscError(f"the test gate did not pass (exit {r.returncode}{': ' + said if said else ''})")


def _checkout(p: dict) -> None:
    head = git(p["repo"], "rev-parse", "HEAD")
    if head != p["commit"]:
        raise AscError(f"the checkout is at {head[:7]}, not {p['commit'][:7]}")
    if git(p["repo"], "status", "--porcelain", "--untracked-files=all"):
        raise AscError("the checkout has uncommitted or untracked files")
    # git status keeps quiet about files somebody told it to ignore changes in.
    if any(line[0].islower() or line[0] == "S" for line in git(p["repo"], "ls-files", "-v").splitlines()):
        raise AscError("the checkout hides changes from git status (assume-unchanged or skip-worktree)")


def refusals(c: Client, p: dict, record: dict | None) -> tuple[list[str], str]:
    """(every reason this upload needs a tap, the gate that passed). A check that can't be made has failed."""
    try:
        e = _entry(p["bundle_id"])
    except NeedsTap as exc:
        return exc.reasons, ""
    reasons = []
    # The checkout comes after the gate, which runs in it and could change it.
    for name, check in (("the payload", lambda: _payload(e, p)), ("the build record", lambda: _built(p, record)),
                        ("the TestFlight groups", lambda: _internal_only(c, c.app(p["bundle_id"])["id"], p)),
                        ("the push", lambda: _pushed(e, p)), ("the test gate", lambda: _gate(e, p)),
                        ("the checkout", lambda: _checkout(p))):
        try:
            check()
        except AscError as exc:
            reasons.append(str(exc)[:300])
        except Exception as exc:  # noqa: BLE001
            reasons.append(f"{name} could not be checked ({type(exc).__name__})")
    return reasons, e["gate"]


# -- the actions log ------------------------------------------------------------
def _said(state: str, name: str, p: dict, gate: str) -> str:
    return (f"{state} {name} {p['version']} ({p['build']}) from {p['commit'][:7]} to TestFlight for internal "
            f"testers, without a tap: the test gate passed (`{gate}`, exit 0)")


def log_start(name: str, p: dict, gate: str) -> int:
    """Written before the upload, so one that is cut off is in the log too."""
    from herald import db
    with db.session() as con:
        return db.record_action(con, actor="session", tier="amber", kind="ios.testflight", target=p["bundle_id"],
                                summary=_said("Uploading", name, p, gate), ref=p["commit"])


def log_end(row: int, state: str, name: str, p: dict, gate: str, ref: str) -> None:
    from herald import db
    with db.session() as con:
        con.execute("UPDATE actions SET summary = ?, ref = ? WHERE id = ?", (_said(state, name, p, gate), ref, row))
