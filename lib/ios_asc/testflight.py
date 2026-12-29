"""`ios.testflight`: one tap builds, signs and uploads an exact commit to TestFlight.

Until 9 Dec 2026 an upload took two taps: one for the upload and a second to lift
Herald's secrets rule, because the session itself had to read the App Store Connect
key ids and hand them to xcodebuild and altool. Here the performer reads them, inside
Herald, after the user's tap, so the session never handles them and one tap is enough.

The tap names exactly what goes up: the app, version and build, and the commit (the
checkout must sit on that commit with no uncommitted changes, checked again just before
building). Signing comes from lib/ios_asc/signing.py, so App Groups, Associated
Domains and new extensions don't need Xcode's own provisioning.

Payload:
  repo         absolute path of the git checkout on this machine
  commit       the full commit hash the tap covers
  project      the .xcodeproj, relative to repo
  scheme       the scheme to archive
  bundle_id    the app's bundle id (checked against the built app)
  version      its marketing version (checked against the built app)
  build        the build number, unused so far for that version
  configuration optional build configuration to archive (default Release)
  settings     optional {BUILD_SETTING: value} passed to xcodebuild
  remote_dir   optional folder on the Mac, under ~ (default Developer/<repo name>-release)
  excludes     optional extra rsync excludes
  forbid       optional strings that must not appear in the app's binary (debug-only markers)
  host         optional build Mac (default ios.build_host)
  prepared     optional {ipa, sha256}; upload exactly these already-built bytes,
               rechecking the project, signature, profiles and all targets after the tap
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import subprocess
import time

from .client import AscError, Client
from . import signing

REQUIRED = {"repo", "commit", "project", "scheme", "bundle_id", "version", "build"}
OPTIONAL = {"configuration", "settings", "remote_dir", "excludes", "forbid", "host", "prepared"}
EXCLUDES = [".git", ".build", "build", "DerivedData", "node_modules", ".claude", "dist", "xcuserdata"]
LOGS = pathlib.Path(os.environ.get("HERALD_HOME", pathlib.Path.home() / ".herald")) / "logs" / "ios-testflight"


def _check(p: dict) -> None:
    if not REQUIRED <= set(p) or set(p) - REQUIRED - OPTIONAL:
        raise ValueError("ios.testflight needs " + ", ".join(sorted(REQUIRED)) +
                         " (optional: " + ", ".join(sorted(OPTIONAL)) + ")")
    if not re.fullmatch(r"[0-9a-f]{40}", p["commit"]):
        raise ValueError("commit must be a full 40-character hash")
    if not (isinstance(p["build"], int) and p["build"] > 0):
        raise ValueError("build must be a positive whole number")
    if not re.fullmatch(r"[A-Za-z0-9.\-]+", p["bundle_id"]) or not re.fullmatch(r"\d+(\.\d+){0,2}", p["version"]):
        raise ValueError("bad bundle_id or version")
    for k, v in (p.get("settings") or {}).items():
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", k) or not isinstance(v, str) or "\n" in v:
            raise ValueError(f"bad build setting {k!r}")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", p.get("configuration", "Release")):
        raise ValueError("bad configuration")
    if not p["project"].endswith(".xcodeproj") or ".." in p["project"] or ".." in p.get("remote_dir", ""):
        raise ValueError("project must be a .xcodeproj inside the repo")
    if "prepared" in p:
        ready = p["prepared"]
        if not isinstance(ready, dict) or set(ready) != {"ipa", "sha256"}:
            raise ValueError("prepared needs exactly ipa and sha256")
        if not isinstance(ready["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", ready["sha256"]):
            raise ValueError("prepared sha256 must be a full lowercase SHA256")
        if not isinstance(ready["ipa"], str):
            raise ValueError("prepared ipa must be a path")
        path = pathlib.PurePosixPath(ready["ipa"])
        expected = pathlib.PurePosixPath("/tmp/herald-testflight") / p["bundle_id"] / "out"
        if path.parent != expected or ".." in path.parts or not re.fullmatch(r"[A-Za-z0-9_. -]+\.ipa", path.name):
            raise ValueError("prepared IPA must be in this app's TestFlight export directory")


def _git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout.strip()


def _at_commit(p: dict) -> str:
    """The commit's subject, after checking the checkout is exactly that commit."""
    head = _git(p["repo"], "rev-parse", "HEAD")
    if head != p["commit"]:
        raise ValueError(f"{p['repo']} is at {head[:7]}, not {p['commit'][:7]}")
    if _git(p["repo"], "status", "--porcelain", "--untracked-files=no"):
        raise ValueError(f"{p['repo']} has uncommitted changes; commit them first")
    return _git(p["repo"], "log", "-1", "--format=%s")


def _host(p: dict) -> str:
    if p.get("host"):
        return p["host"]
    out = subprocess.run(["herald", "config", "get", "ios.build_host"], capture_output=True, text=True).stdout
    host = json.loads(out or "null")
    if not host:
        raise AscError("set ios.build_host")
    return host


def _taken(c: Client, app_id: str, version: str, build: int) -> bool:
    d = c.get(f"/v1/builds?filter[app]={app_id}&filter[version]={build}"
              f"&filter[preReleaseVersion.version]={version}&limit=5")["data"]
    return bool(d)


def latest_build(c: Client, app_id: str) -> int:
    d = c.get(f"/v1/builds?filter[app]={app_id}&sort=-uploadedDate&limit=50&fields[builds]=version")["data"]
    return max((int(b["attributes"]["version"]) for b in d if b["attributes"]["version"].isdigit()), default=0)


def render(c: Client, p: dict) -> str:
    _check(p)
    subject = _at_commit(p)
    app = c.app(p["bundle_id"])
    if _taken(c, app["id"], p["version"], p["build"]):
        raise ValueError(f"build {p['build']} of {p['version']} is already in App Store Connect; use a higher build")
    groups = [g["attributes"]["name"] for g in c.get(f"/v1/apps/{app['id']}/betaGroups?limit=50")["data"]
              if g["attributes"].get("isInternalGroup") and g["attributes"].get("hasAccessToAllBuilds")]
    branch = _git(p["repo"], "rev-parse", "--abbrev-ref", "HEAD")
    try:
        origin = re.sub(r"(\.git)?$", "", _git(p["repo"], "remote", "get-url", "origin")).split("github.com")[-1].lstrip(":/")
    except subprocess.CalledProcessError:
        origin = pathlib.Path(p["repo"]).name
    lines = [f"Upload {app['attributes']['name']} {p['version']} ({p['build']}) to TestFlight?", "",
             f"From {origin}, {branch} at {p['commit'][:7]}: {subject}",
             "Built, signed and uploaded on the build Mac with the App Store Connect key, in one go."]
    if p.get("configuration", "Release") != "Release":
        lines.append(f"Build configuration: {p['configuration']}.")
    if groups:
        lines.append("Testers who get it straight away: " + ", ".join(groups) + ".")
    if p.get("prepared"):
        lines[3] = "Upload the already-built IPA after rechecking its hash, Apple signature, profiles and every target."
        lines.append("Exact IPA SHA256: " + p["prepared"]["sha256"])
    lines.append("Not submitted for review.")
    return "\n".join(lines)


def perform(c: Client, p: dict) -> tuple[str, str]:
    app, host, ipa, facts, log, step = prepared(c, p) if p.get("prepared") else build(c, p)
    _ensure_upload_key(c, host)
    q = shlex.quote
    up = step("upload", ["ssh", "-o", "BatchMode=yes", host,
                         f"xcrun altool --upload-app --type ios -f {q(ipa)} --apiKey {c.key_id} --apiIssuer {c.issuer} 2>&1"])
    if "UPLOAD SUCCEEDED" not in up:
        raise AscError("upload failed: " + "\n".join(l for l in up.splitlines() if "ERROR" in l or "error" in l)[-1500:])
    delivery = (re.search(r"Delivery UUID: ([0-9a-f-]+)", up) or [None, "?"])[1]
    # The archive is a few hundred MB the Mac doesn't need once Apple has the build.
    signing.ssh(host, f"rm -rf /tmp/herald-testflight/{p['bundle_id']}/app.xcarchive /tmp/herald-testflight/{p['bundle_id']}/out/chk")
    exts = len(facts.get("extension", []))
    summary = (f"Uploaded {app['attributes']['name']} {p['version']} ({p['build']}) to App Store Connect "
               f"from {p['commit'][:7]}" + (f", with {exts} extension{'s' * (exts != 1)}" if exts else ""))
    return summary, f"delivery {delivery}"


def _ensure_upload_key(c: Client, host: str) -> None:
    # Keep credentials inside Herald's performer, never in the approval or caller.
    keyfile = f"$HOME/private_keys/AuthKey_{c.key_id}.p8"
    if signing.ssh(host, f"test -f {keyfile} && echo yes || echo no").strip() != "yes":
        signing.ssh(host, f"mkdir -p $HOME/private_keys && umask 077 && cat > {keyfile}", stdin=c.key.encode())


def prepared(c: Client, p: dict):
    """Verify an exported IPA without rebuilding or calling the certificates API."""
    _check(p)
    _at_commit(p)
    app, host = c.app(p["bundle_id"]), _host(p)
    if _taken(c, app["id"], p["version"], p["build"]):
        raise AscError("the prepared build is already in App Store Connect")
    remote = p.get("remote_dir") or f"Developer/{pathlib.Path(p['repo']).name}-release"
    home = signing.ssh(host, "echo $HOME").strip()
    targets = signing.targets(host, f"{home}/{remote}/{p['project']}", p["scheme"], p.get("configuration", "Release"))
    teams = {t["team"] for t in targets if t["team"]}
    if len(teams) != 1:
        raise AscError("the project needs exactly one signing team")
    spec = dict(p["prepared"], version=p["version"], build=p["build"], team=teams.pop(),
                targets={t["bundle_id"]: t["entitlements"] for t in targets}, forbid=p.get("forbid", []))
    LOGS.mkdir(parents=True, exist_ok=True)
    log = LOGS / f"{p['bundle_id']}-{p['version']}-{p['build']}-prepared-{int(time.time())}.log"

    def step(name: str, cmd: list[str], **kw) -> str:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=kw.pop("timeout", 600), **kw)
        with log.open("a") as f:
            f.write(f"\n== {name}\n" + r.stdout[-20000:] + r.stderr[-20000:])
        if r.returncode:
            raise AscError(f"{name} failed: {(r.stdout + r.stderr)[-1500:]} (log {log})")
        return r.stdout

    script = pathlib.Path(__file__).with_name("artifact.py").read_text()
    facts = json.loads(step("verify prepared IPA", ["ssh", "-o", "BatchMode=yes", host,
                                                    "python3 - " + shlex.quote(json.dumps(spec))], input=script))
    verify_facts(p, facts, log)
    return app, host, p["prepared"]["ipa"], facts, log, step


def build(c: Client, p: dict):
    """Sync, sign, archive, export and check, uploading nothing. Safe to run without a tap.

    Returns (app record, host, ipa path on the Mac, facts, log path, step function).
    """
    _check(p)
    _at_commit(p)
    app = c.app(p["bundle_id"])
    if _taken(c, app["id"], p["version"], p["build"]):
        raise AscError(f"build {p['build']} of {p['version']} is already in App Store Connect")
    host = _host(p)
    LOGS.mkdir(parents=True, exist_ok=True)
    log = LOGS / f"{p['bundle_id']}-{p['version']}-{p['build']}-{int(time.time())}.log"
    remote = p.get("remote_dir") or f"Developer/{pathlib.Path(p['repo']).name}-release"
    q = shlex.quote

    def step(name: str, cmd: list[str], **kw) -> str:
        with log.open("a") as f:
            f.write(f"\n== {name}\n")
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=kw.pop("timeout", 3600), **kw)
        with log.open("a") as f:
            f.write(r.stdout[-20000:] + r.stderr[-20000:])
        if r.returncode != 0:
            tail = "\n".join(l for l in (r.stdout + r.stderr).splitlines() if "error" in l.lower())[-1500:]
            raise AscError(f"{name} failed: {tail or (r.stdout + r.stderr)[-800:]} (log {log})")
        return r.stdout

    excludes = EXCLUDES + list(p.get("excludes") or [])
    step("sync", ["rsync", "-az", "--delete", *[f"--exclude={e}" for e in excludes],
                  p["repo"].rstrip("/") + "/", f"{host}:{remote}/"])
    project = f"$HOME/{remote}/{p['project']}"
    home = signing.ssh(host, "echo $HOME").strip()
    sign = signing.ensure(c, host, project.replace("$HOME", home), p["scheme"], "appstore", p.get("configuration", "Release"))
    with log.open("a") as f:
        f.write("\n== signing\n" + "\n".join(sign["report"] or ["profiles already cover every target"]) + "\n")

    # The key file xcodebuild and altool look for; written from Herald's copy when missing.
    _ensure_upload_key(c, host)

    work = f"/tmp/herald-testflight/{p['bundle_id']}"
    settings = " ".join(f"{k}={q(v)}" for k, v in (p.get("settings") or {}).items())
    forbid = " ".join(q(s) for s in (p.get("forbid") or []))
    forbid_loop = (f'for s in {forbid}; do grep -a -q -- "$s" "$A/$(basename "$A" .app)" && echo "forbidden=$s"; done\n'
                   if forbid else "")
    script = f"""set -eo pipefail
security unlock-keychain -p "$(cat $HOME/.config/build-keychain-pw)" $HOME/Library/Keychains/build.keychain-db
security set-keychain-settings -t 3600 $HOME/Library/Keychains/build.keychain-db
FREE=$(df -g "$HOME" | awk 'NR==2{{print $4}}')
[ "${{FREE:-0}}" -ge 8 ] || {{ echo "error: only ${{FREE}} GB free on the build Mac; an App Store archive needs about 8 (clear ~/Library/Developer/Xcode/DerivedData or old simulators)"; exit 1; }}
find /tmp/herald-testflight -mindepth 1 -maxdepth 1 -mtime +2 -exec rm -rf {{}} + 2>/dev/null || true
W={work}; rm -rf $W && mkdir -p $W
xcodebuild -project "{project}" -scheme {q(p['scheme'])} -configuration {p.get('configuration', 'Release')} -destination generic/platform=iOS \\
  -archivePath $W/app.xcarchive -xcconfig {sign['xcconfig']} CURRENT_PROJECT_VERSION={p['build']} {settings} archive > $W/archive.log 2>&1 \\
  || {{ grep -E "error:" $W/archive.log | sort -u | head -15; exit 1; }}
xcodebuild -exportArchive -archivePath $W/app.xcarchive -exportPath $W/out -exportOptionsPlist {sign['export_plist']} > $W/export.log 2>&1 \\
  || {{ grep -E "error" $W/export.log | head -15; exit 1; }}
cd $W/out && rm -rf chk && mkdir chk && cd chk && unzip -q ../*.ipa
A=$(ls -d Payload/*.app); P=/usr/libexec/PlistBuddy
echo "bundle=$($P -c 'Print CFBundleIdentifier' "$A/Info.plist")"
echo "version=$($P -c 'Print CFBundleShortVersionString' "$A/Info.plist")"
echo "build=$($P -c 'Print CFBundleVersion' "$A/Info.plist")"
for x in "$A"/PlugIns/*.appex; do [ -e "$x" ] && echo "extension=$(basename "$x"):$($P -c 'Print CFBundleShortVersionString' "$x/Info.plist"):$($P -c 'Print CFBundleVersion' "$x/Info.plist")"; done
echo "signer=$(codesign -dvv "$A" 2>&1 | grep -m1 'Authority=' | cut -d= -f2)"
echo "encryption=$($P -c 'Print ITSAppUsesNonExemptEncryption' "$A/Info.plist" 2>/dev/null || echo missing)"
codesign -d --entitlements :- "$A" 2>/dev/null | grep -q '<key>get-task-allow</key><true/>' && echo "debuggable=yes" || true
{forbid_loop}ls $W/out/*.ipa | head -1 | sed 's/^/ipa=/'
"""
    out = step("archive and export", ["ssh", "-o", "BatchMode=yes", host, "bash", "-s"], input=script)
    facts = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            facts.setdefault(k, []).append(v)
    verify_facts(p, facts, log)
    return app, host, facts["ipa"][0], facts, log, step


def verify_facts(p: dict, facts: dict, log) -> None:
    one = lambda k: (facts.get(k) or [""])[0]
    problems = []
    if one("bundle") != p["bundle_id"]:
        problems.append(f"built {one('bundle')}, not {p['bundle_id']}")
    if one("version") != p["version"] or one("build") != str(p["build"]):
        problems.append(f"built {one('version')} ({one('build')}), not {p['version']} ({p['build']})")
    for x in facts.get("extension", []):
        name, ver, bld = x.split(":")
        if ver != p["version"] or bld != str(p["build"]):
            problems.append(f"{name} is {ver} ({bld})")
    if not one("signer").startswith("Apple Distribution"):
        problems.append(f"signed by {one('signer') or 'nothing'}")
    if one("encryption") == "missing":
        problems.append("Info.plist has no ITSAppUsesNonExemptEncryption, so TestFlight would hold the build at "
                        "Missing Compliance; add INFOPLIST_KEY_ITSAppUsesNonExemptEncryption = NO (or YES with "
                        "the documents Apple asks for) to the app target")
    if facts.get("debuggable"):
        problems.append("the app is debuggable")
    for s in facts.get("forbidden", []):
        problems.append(f"the binary contains {s!r}")
    if problems:
        raise AscError("not uploaded: " + "; ".join(problems) + f" (log {log})")

def processed(c: Client, bundle_id: str, version: str, build: int, wait: int = 1800) -> str:
    """Wait for App Store Connect to finish processing a build; returns its state."""
    app = c.app(bundle_id)
    end = time.time() + wait
    while time.time() < end:
        d = c.get(f"/v1/builds?filter[app]={app['id']}&filter[version]={build}"
                  f"&filter[preReleaseVersion.version]={version}&limit=1")["data"]
        state = d[0]["attributes"]["processingState"] if d else "NOT_LISTED"
        if state in ("VALID", "FAILED", "INVALID"):
            return state
        time.sleep(30)
    return "STILL_PROCESSING"
