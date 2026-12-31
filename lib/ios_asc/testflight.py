"""`ios.testflight`: build, sign and upload an exact commit to TestFlight, after one tap or none.

Until 9 Dec 2026 an upload took two taps: one for the upload and a second to lift
Herald's secrets rule, because the session itself had to read the App Store Connect
key ids and hand them to xcodebuild and altool. Here the performer reads them, inside
Herald, so the session never handles them.

`prepare` builds and signs first and uploads nothing. It leaves the finished payload and a
record of what was built from what under run/ios-testflight, so the upload, or the tap for it,
can come later, from another session, without a second build.

`perform` is the only thing that uploads. It runs for an approval inside red.execute(), and
outside one only when every condition in lib/ios_asc/notap.py holds at that moment.

The tap names exactly what goes up: the app, version and build, and the commit. The checkout
must sit on that commit with no uncommitted changes when it is built, and the Mac's copy is
compared with the commit file by file (lib/ios_asc/source.py). Signing comes from
lib/ios_asc/signing.py, so App Groups, Associated Domains and new extensions don't need
Xcode's own provisioning.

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
  host         optional build Mac: ios.build_host (the default) or ios.fallback_host
  prepared     optional {ipa, sha256}; upload exactly these already-built bytes,
               rechecking the project, signature, profiles and all targets after the tap
"""
from __future__ import annotations

import base64
import json
import os
import pathlib
import plistlib
import re
import shlex
import subprocess
import time
import urllib.request

from .client import AscError, Client, setting
from . import notap, signing, source, watch
from .notap import NeedsTap

REQUIRED = {"repo", "commit", "project", "scheme", "bundle_id", "version", "build"}
OPTIONAL = {"configuration", "settings", "remote_dir", "excludes", "forbid", "host", "prepared"}
EXCLUDES = [".git", ".build", "build", "DerivedData", "node_modules", ".claude", "dist", "xcuserdata"]
HOME = pathlib.Path(os.environ.get("HERALD_HOME", pathlib.Path.home() / ".herald"))
LOGS = HOME / "logs" / "ios-testflight"
RUN = HOME / "run" / "ios-testflight"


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
    if not p["project"].endswith(".xcodeproj") or ".." in p["project"] or re.search(r'["$`\\\n]', p["project"]):
        raise ValueError("project must be a .xcodeproj inside the repo")
    # The sync deletes what the checkout doesn't have, so never a top-level folder of the Mac's home.
    if "remote_dir" in p and (".." in p["remote_dir"] or not re.fullmatch(r"[\w-][\w. -]*(/[\w-][\w. -]*)+", p["remote_dir"])):
        raise ValueError("remote_dir must be a folder inside another one under ~, like Developer/app-release")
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


_git = source.git


def _at_commit(p: dict) -> str:
    """The commit's subject, after checking the checkout is exactly that commit."""
    head = _git(p["repo"], "rev-parse", "HEAD")
    if head != p["commit"]:
        raise ValueError(f"{p['repo']} is at {head[:7]}, not {p['commit'][:7]}")
    if _git(p["repo"], "status", "--porcelain", "--untracked-files=no"):
        raise ValueError(f"{p['repo']} has uncommitted changes; commit them first")
    return _git(p["repo"], "log", "-1", "--format=%s")


def _subject(p: dict) -> str:
    """The commit's subject. Bytes recorded as built from the commit no longer depend on where
    the checkout is, so work can go on in it while a tap is waited for."""
    if record(p):
        return _git(p["repo"], "log", "-1", "--format=%s", p["commit"])
    return _at_commit(p)


def _host(p: dict) -> str:
    host = p.get("host") or setting("ios.build_host")
    if not host:
        raise AscError("set ios.build_host")
    return host


def _build_host(p: dict) -> str:
    # The upload copies the App Store Connect key to this machine, so only one the owner named.
    host = _host(p)
    if host not in (setting("ios.build_host"), setting("ios.fallback_host")):
        raise AscError("host must be ios.build_host or ios.fallback_host")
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
    subject, built = _subject(p), record(p)
    app = c.app(p["bundle_id"])
    if _taken(c, app["id"], p["version"], p["build"]):
        raise ValueError(f"build {p['build']} of {p['version']} is already in App Store Connect; use a higher build")
    groups = [g["attributes"]["name"] for g in c.get(f"/v1/apps/{app['id']}/betaGroups?limit=50")["data"]
              if g["attributes"].get("isInternalGroup") and g["attributes"].get("hasAccessToAllBuilds")]
    branch = built["branch"] if built else _git(p["repo"], "rev-parse", "--abbrev-ref", "HEAD")
    try:
        origin = re.sub(r"(\.git)?$", "", _git(p["repo"], "remote", "get-url", "origin")).split("github.com")[-1].lstrip(":/")
    except subprocess.CalledProcessError:
        origin = pathlib.Path(p["repo"]).name
    lines = [f"Upload {app['attributes']['name']} {p['version']} ({p['build']}) to TestFlight?", "",
             f"From {origin}, {branch} at {p['commit'][:7]}: {subject}"]
    if p.get("prepared"):
        lines.append("Upload the already-built IPA after rechecking its hash, Apple signature, profiles and every target.")
    else:
        lines.append("Built, signed and uploaded on the build Mac with the App Store Connect key, in one go.")
    if p.get("configuration", "Release") != "Release":
        lines.append(f"Build configuration: {p['configuration']}.")
    if groups:
        lines.append("Testers who get it straight away: " + ", ".join(groups) + ".")
    if p.get("prepared"):
        lines.append("Exact IPA SHA256: " + p["prepared"]["sha256"])
    if notap.allowed():
        # Worked out here, not passed in: the tap never shows a caller's own words.
        try:
            _without_tap(c, p)
            lines.append("Why you are asked: an earlier check failed. All of them pass now.")
        except NeedsTap as exc:
            lines.append("Why you are asked: " + "; ".join(exc.reasons).replace("`", "'")[:1500] + ".")
    lines.append("Not submitted for review.")
    return "\n".join(lines)


def _without_tap(c: Client, p: dict) -> tuple[tuple, str]:
    """(the verified build, the gate that passed), or NeedsTap with everything that failed."""
    if p["bundle_id"] not in notap.allowed():
        raise NeedsTap([f"{p['bundle_id']} is not in ios.testflight_no_tap"])
    ready, reasons = None, []
    if not p.get("prepared"):
        reasons.append("nothing was built beforehand")
    else:
        try:
            ready = prepared(c, p)
        except Exception as exc:  # noqa: BLE001  (whatever went wrong, it was not checked)
            said = re.sub(r"\s*\(log [^)]*\)|`", "", str(exc)).strip().splitlines() or [type(exc).__name__]
            reasons.append(f"the built app did not pass its checks: {said[-1][:300]}")
    more, gate = notap.refusals(c, p, record(p))
    if reasons + more:
        raise NeedsTap(reasons + more)
    return ready, gate


def perform(c: Client, p: dict) -> tuple[str, str]:
    """Upload. The only path to altool, for an approval and for an upload that needs none.

    red.acting() says whether red.execute() is carrying out an approval in this very call. If it
    isn't, the conditions in notap.py are checked here, now, and NeedsTap is raised unless they
    all hold. Neither answer can come from the caller or the payload.
    """
    _check(p)
    notap.herald()
    from herald import private, red
    private.refuse("A TestFlight upload")
    gate = None
    if red.acting() is None:
        ready, gate = _without_tap(c, p)
    else:
        ready = prepared(c, p) if p.get("prepared") else build(c, p)
    app, host, ipa, facts, log, step = ready
    sha = p["prepared"]["sha256"] if p.get("prepared") else facts["sha256"][0]
    name = app["attributes"]["name"]
    _ensure_upload_key(c, host)
    q = shlex.quote
    row = notap.log_start(name, p, gate) if gate else None
    try:
        # The hash once more, in the same breath: these bytes and no others.
        up = step("upload", ["ssh", "-o", "BatchMode=yes", host,
                             f"echo {q(sha + '  ' + ipa)} | shasum -a 256 -c - 2>&1 && "
                             f"xcrun altool --upload-app --type ios -f {q(ipa)} --apiKey {c.key_id} --apiIssuer {c.issuer} 2>&1"])
        if "UPLOAD SUCCEEDED" not in up:
            raise AscError("upload failed: " + "\n".join(l for l in up.splitlines() if "ERROR" in l or "error" in l)[-1500:])
    except BaseException:
        if gate:
            notap.log_end(row, "Tried and could not confirm uploading", name, p, gate, f"commit {p['commit']}")
        raise
    delivery = (re.search(r"Delivery UUID: ([0-9a-f-]+)", up) or [None, "?"])[1]
    unlogged = ""
    if gate:
        try:
            notap.log_end(row, "Uploaded", name, p, gate, f"delivery {delivery}, commit {p['commit']}")
        except Exception as exc:  # noqa: BLE001  (it is uploaded; saying it failed would send it twice)
            unlogged = f" (action {row} in the log still says Uploading: {exc})"
    exts = len(facts.get("extension", []))
    summary = (f"Uploaded {name} {p['version']} ({p['build']}) to App Store Connect "
               f"from {p['commit'][:7]}" + (f", with {exts} extension{'s' * (exts != 1)}" if exts else ""))
    summary += unlogged
    return summary, f"delivery {delivery}"


# -- what was built from what ---------------------------------------------------
def _save(path: pathlib.Path, value: dict) -> pathlib.Path:
    RUN.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    part.write_text(json.dumps(value, indent=1))
    part.chmod(0o600)
    part.replace(path)
    return path


def _bare(p: dict) -> dict:
    return {k: v for k, v in p.items() if k != "prepared"}


def record(p: dict) -> dict | None:
    """What `build` wrote down about exactly these bytes, if it built them from exactly this payload."""
    if not p.get("prepared"):
        return None
    try:
        r = json.loads((RUN / f"{p['prepared']['sha256']}.built.json").read_text())
    except (OSError, ValueError):
        return None
    return r if r.get("payload") == _bare(p) and r.get("sha256") == p["prepared"]["sha256"] else None


def prepare(c: Client, p: dict) -> tuple[dict, pathlib.Path]:
    """Build and sign now, upload nothing. Returns the payload to upload with and where it is kept."""
    p = _bare(p)
    ready = build(c, p)
    p = dict(p, prepared={"ipa": ready[2], "sha256": ready[3]["sha256"][0]})
    _check(p)
    return p, _save(RUN / f"{p['bundle_id']}-{p['version']}-{p['build']}.json", p)


def check_urls(p: dict, urls: list[str]) -> list[str]:
    """What is wrong with the addresses the app should have been built with ([] = nothing)."""
    r = record(p)
    if not r:
        return ["there is no record of this build to look for addresses in"]
    held = set()

    def walk(v) -> None:
        if isinstance(v, str):
            held.add(v)
        for x in v.values() if isinstance(v, dict) else v if isinstance(v, list) else ():
            walk(x)

    walk(plistlib.loads(base64.b64decode(r["info"])))
    problems = []
    for url in urls:
        if url not in held:
            problems.append(f"the built app's Info.plist does not have {url}")
        try:
            if not url.startswith(("https://", "http://")):
                raise ValueError("not a web address")
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            urllib.request.urlopen(request, timeout=30).close()
        except (OSError, ValueError) as exc:
            problems.append(f"{url} does not answer: {exc}")
    return problems


def _ensure_upload_key(c: Client, host: str) -> None:
    # Keep credentials inside Herald's performer, never in the approval or caller.
    keyfile = f"$HOME/private_keys/AuthKey_{c.key_id}.p8"
    if signing.ssh(host, f"test -f {keyfile} && echo yes || echo no").strip() != "yes":
        signing.ssh(host, f"mkdir -p $HOME/private_keys && umask 077 && cat > {keyfile}", stdin=c.key.encode())


def _remote(p: dict) -> str:
    return p.get("remote_dir") or f"Developer/{pathlib.Path(p['repo']).name}-release"


def sync(repo: str, host: str, remote: str, excludes: list[str] | None) -> list[str]:
    """The command that makes the Mac's copy the checkout's. By checksum: by size and time, a file
    that changed without changing either stays old on the Mac."""
    return ["rsync", "-az", "--checksum", "--delete", *[f"--exclude={e}" for e in EXCLUDES + list(excludes or [])],
            repo.rstrip("/") + "/", f"{host}:{remote}/"]


def prepared(c: Client, p: dict):
    """Verify an exported IPA without rebuilding or calling the certificates API."""
    _check(p)
    _subject(p)
    app, host, built = c.app(p["bundle_id"]), _build_host(p), record(p)
    if _taken(c, app["id"], p["version"], p["build"]):
        raise AscError("the prepared build is already in App Store Connect")
    if built:
        targets = built["targets"]
    else:
        home = signing.ssh(host, "echo $HOME").strip()
        targets = signing.targets(host, f"{home}/{_remote(p)}/{p['project']}", p["scheme"], p.get("configuration", "Release"))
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
    host = _build_host(p)
    LOGS.mkdir(parents=True, exist_ok=True)
    log = LOGS / f"{p['bundle_id']}-{p['version']}-{p['build']}-{int(time.time())}.log"
    remote, branch = _remote(p), _git(p["repo"], "rev-parse", "--abbrev-ref", "HEAD")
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

    def compared(when: str) -> dict:
        found = json.loads(step(f"compare the sources {when}",
                                ["ssh", "-o", "BatchMode=yes", host, "python3 -I - " + q(remote)],
                                input=pathlib.Path(source.__file__).read_text()))
        result = source.compare(p["repo"], p["commit"], found, str(pathlib.PurePosixPath(p["project"]).parent))
        with log.open("a") as f:
            f.write(json.dumps(result) + "\n")
        if result["changed"]:
            raise AscError(f"{when}, the build Mac's copy was not {p['commit'][:7]}: " + ", ".join(result["changed"][:5])
                           + (f" and {len(result['changed']) - 5} more" if len(result["changed"]) > 5 else "") + f" (log {log})")
        return result

    step("sync", sync(p["repo"], host, remote, p.get("excludes")))
    _at_commit(p)
    before = compared("after the sync")
    project = f"$HOME/{remote}/{p['project']}"
    home = signing.ssh(host, "echo $HOME").strip()
    sign = signing.ensure(c, host, project.replace("$HOME", home), p["scheme"], "appstore", p.get("configuration", "Release"))
    with log.open("a") as f:
        f.write("\n== signing\n" + "\n".join(sign["report"] or ["profiles already cover every target"]) + "\n")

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
{forbid_loop}echo "info=$(plutil -convert xml1 -o - "$A/Info.plist" | base64 | tr -d '\\n')"
I=$(ls $W/out/*.ipa | head -1); echo "ipa=$I"; echo "sha256=$(shasum -a 256 "$I" | cut -d' ' -f1)"
# The archive is a few hundred MB that nothing needs once the IPA is exported.
rm -rf $W/app.xcarchive $W/out/chk
"""
    out = step("archive and export", ["ssh", "-o", "BatchMode=yes", host, "bash", "-s"], input=script)
    facts = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            facts.setdefault(k, []).append(v)
    verify_facts(p, facts, log)
    # Again: another sync into the same folder during the build would have changed what was compiled.
    after = compared("after the archive")
    _save(RUN / f"{facts['sha256'][0]}.built.json", {
        "sha256": facts["sha256"][0], "payload": _bare(p), "branch": branch, "targets": sign["targets"],
        "source": {k: sorted(set(before[k]) | set(after[k])) for k in ("extra", "missing")},
        "info": facts["info"][0], "built": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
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
    def state() -> str:
        d = c.get(f"/v1/builds?filter[app]={c.app(bundle_id)['id']}&filter[version]={build}"
                  f"&filter[preReleaseVersion.version]={version}&limit=1")["data"]
        return d[0]["attributes"]["processingState"] if d else "NOT_LISTED"

    return watch.follow(state, lambda s: s not in ("VALID", "FAILED", "INVALID"), every=30, limit=wait) or "STILL_PROCESSING"
