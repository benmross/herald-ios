"""`ios.notarize`: one tap has a Mac app checked by Apple's notary service.

Notarization needs the App Store Connect key, and a session may not read it. As
with TestFlight uploads, the performer reads it inside Herald after the tap and
gives it only to the project's own release script on the build Mac, through that
command's environment.

The tap names the app by its code directory hash, which covers everything signed
in it, and the script by its SHA-256. Both are read again after the tap, so what
runs and what is sent are what was shown. Notarizing publishes nothing.

Payload:
  dir      the project's folder on the Mac, under ~
  app      the signed .app, relative to dir
  cdhash   its code directory hash (`codesign -dvvv`)
  script   the release script, relative to dir. It is run as `<script> notarize` with
           NOTARY_KEY (a .p8 path), NOTARY_KEY_ID and NOTARY_ISSUER set
  sha256   the script's SHA-256
  host     optional build Mac (default ios.build_host)
"""
from __future__ import annotations

import re
import shlex

from . import signing
from .client import AscError, Client
from .testflight import _ensure_upload_key, _host

REQUIRED = {"dir", "app", "cdhash", "script", "sha256"}
PATH = r"[A-Za-z0-9_][A-Za-z0-9_. -]*(?:/[A-Za-z0-9_][A-Za-z0-9_. -]*)*"


def _check(p: dict) -> None:
    if not REQUIRED <= set(p) or set(p) - REQUIRED - {"host"} or not all(isinstance(v, str) for v in p.values()):
        raise ValueError("ios.notarize needs " + ", ".join(sorted(REQUIRED)) + " (optional: host)")
    for name, suffix in (("dir", ""), ("app", ".app"), ("script", "")):
        if not re.fullmatch(PATH, p[name]) or not p[name].endswith(suffix):
            raise ValueError(f"bad {name}")
    if not re.fullmatch(r"[0-9a-f]{40}", p["cdhash"]) or not re.fullmatch(r"[0-9a-f]{64}", p["sha256"]):
        raise ValueError("bad cdhash or sha256")


def inspect(host: str, p: dict) -> dict:
    """The app and script as they are on the Mac now, or an error if they are
    not what the payload names."""
    q = shlex.quote
    out = signing.ssh(host, f"""set -e
cd "$HOME"/{q(p['dir'])}
codesign --verify --deep --strict {q(p['app'])}
codesign -dvvv {q(p['app'])} 2>&1 | grep -E '^(CDHash|Authority|Timestamp)=' | head -8
for k in CFBundleIdentifier CFBundleShortVersionString CFBundleVersion; do echo "$k=$(/usr/libexec/PlistBuddy -c "Print :$k" {q(p['app'])}/Contents/Info.plist)"; done
echo "sha256=$(shasum -a 256 {q(p['script'])} | cut -d' ' -f1)"
""")
    facts: dict = {}
    for line in out.splitlines():
        key, _, value = line.partition("=")
        facts.setdefault(key, value)
    if facts.get("CDHash") != p["cdhash"]:
        raise ValueError("the app on the build Mac is not the one named; build again and ask again")
    if facts.get("sha256") != p["sha256"]:
        raise ValueError("the release script changed; ask again")
    if not facts.get("Authority", "").startswith("Developer ID Application"):
        raise ValueError("the app is not signed with a Developer ID")
    return facts


def render(c: Client, p: dict) -> str:
    _check(p)
    f = inspect(_host(p), p)
    return "\n".join([
        f"Send {p['app'].split('/')[-1]} {f['CFBundleShortVersionString']} ({f['CFBundleVersion']}) to Apple for notarization?", "",
        "Apple scans it so that Macs open it without a warning. This does not publish it.",
        f"App: {f['CFBundleIdentifier']}, signed by {f['Authority']}",
        f"Signature: {p['cdhash']}",
        f"Runs on the build Mac, with the App Store Connect key: {p['dir']}/{p['script']} notarize",
        f"Script SHA-256: {p['sha256']}"])


def perform(c: Client, p: dict) -> tuple[str, str]:
    _check(p)
    host = _host(p)
    f = inspect(host, p)
    _ensure_upload_key(c, host)
    # Over stdin, so neither id is on a command line.
    try:
        signing.ssh(host, f"""set -e
export NOTARY_KEY="$HOME/private_keys/AuthKey_{c.key_id}.p8" NOTARY_KEY_ID={shlex.quote(c.key_id)} NOTARY_ISSUER={shlex.quote(c.issuer)}
cd "$HOME"/{shlex.quote(p['dir'])}
./{shlex.quote(p['script'])} notarize </dev/null
""", timeout=5400)
    except signing.SigningError as exc:
        text = str(exc)
        for private in (c.key_id, c.issuer):
            text = text.replace(private, "[withheld]")
        raise AscError(text) from None
    return f"Notarized {p['app'].split('/')[-1]} {f['CFBundleShortVersionString']} ({f['CFBundleVersion']})", f"cdhash {p['cdhash']}"
