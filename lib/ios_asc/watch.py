"""Waiting for Apple: a build being processed, a version in review. Reads only."""
from __future__ import annotations

import pathlib
import shlex
import subprocess
import time

from .client import AscError, Client, setting

#: Tries in a row that may fail before a watch gives up. A dropped connection must not end one.
TRIES = 12
#: States Apple moves a version out of by itself.
IN_REVIEW = ("WAITING_FOR_REVIEW", "IN_REVIEW", "ACCEPTED", "PENDING_APPLE_RELEASE", "PROCESSING_FOR_DISTRIBUTION")


def follow(read, going, *, every: float, limit: float | None = None, say=lambda state: None):
    """Call read() until going(state) is false, and return that state, or None after `limit` seconds.
    say(state) hears every change."""
    end = time.monotonic() + limit if limit is not None else None
    last, failed = None, 0
    while True:
        try:
            state, failed = read(), 0
        except Exception as exc:  # noqa: BLE001
            failed += 1
            if failed >= TRIES:
                raise AscError(f"{TRIES} checks failed in a row, the last with {type(exc).__name__}: {str(exc)[:300]}") from exc
        else:
            if state != last:
                say(state)
                last = state
            if not going(state):
                return state
        if end is not None and time.monotonic() + every > end:
            return None
        time.sleep(every)


def review_state(c: Client, bundle_id: str, version: str) -> str:
    d = c.get(f"/v1/apps/{c.app(bundle_id)['id']}/appStoreVersions?filter[platform]=IOS"
              f"&filter[versionString]={version}&limit=1")["data"]
    if not d:
        return "NOT_LISTED"
    return d[0]["attributes"].get("appVersionState") or d[0]["attributes"]["appStoreState"]


def queue(name: str, command: list[str], limit: str, note: str) -> int:
    """Run `command` as a job on Herald's own machine that wakes this conversation when it ends."""
    machine = setting("ios.herald_machine") or next(
        (m for m, v in (setting("devices.machines") or {}).items() if isinstance(v, dict) and v.get("local")), None)
    if not machine:
        raise AscError("set ios.herald_machine to the name `herald devices` has for the machine Herald runs on")
    return subprocess.call(["herald", "devices", "submit", machine, name, shlex.join(command),
                            "--cwd", str(pathlib.Path.home()), "--limit", limit, "--mem", "0.3", "--cores", "0.1",
                            "--no-gpu", "--any-order", "--wake", note])
