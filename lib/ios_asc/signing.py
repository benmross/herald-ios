"""Signing that keeps working when Xcode's own provisioning can't.

`xcodebuild -allowProvisioningUpdates` with an App Store Connect key signs an app
only while nothing it needs has to be made on the developer site. An App Group is
one such thing: on 9 Dec 2026 an archive failed with "Authentication
failed: bearer token" while Xcode tried, and once the group existed it fell back to
the wildcard team profile, which can carry neither App Groups nor Associated
Domains. The key itself is fine: the App Store Connect API creates App IDs, turns on
capabilities and makes profiles with it.

So this module does what Xcode would have: for every target a scheme builds it reads
the bundle id and entitlements on the Mac, makes sure the App ID exists with those
capabilities, keeps one profile per App ID and kind (`Herald appstore <bundle id>`,
`Herald development <bundle id>`) that covers the entitlements and the Mac's
certificate, installs them on the Mac, and writes an xcconfig and export options that
sign by hand with them. A profile is remade only when it stops covering the target
(a new capability, a new App Group, an expiring or revoked certificate, new devices).

The one thing the API cannot do is create an App Group or tick it on an App ID.
`ensure` then stops with the exact steps for developer.apple.com.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import plistlib
import re
import shlex
import subprocess
import urllib.parse

from .client import AscError

API = "https://api.appstoreconnect.apple.com/v1"

#: Entitlement keys and the App ID capability each needs. Keys absent here (keychain
#: groups, get-task-allow, the team and application identifiers) need none.
CAPABILITIES = {
    "com.apple.security.application-groups": "APP_GROUPS",
    "com.apple.developer.associated-domains": "ASSOCIATED_DOMAINS",
    "aps-environment": "PUSH_NOTIFICATIONS",
    "com.apple.developer.healthkit": "HEALTHKIT",
    "com.apple.developer.icloud-container-identifiers": "ICLOUD",
    "com.apple.developer.ubiquity-kvstore-identifier": "ICLOUD",
    "com.apple.developer.applesignin": "APPLE_ID_AUTH",
    "com.apple.developer.in-app-payments": "APPLE_PAY",
    "com.apple.developer.siri": "SIRIKIT",
    "com.apple.developer.networking.wifi-info": "ACCESS_WIFI_INFORMATION",
    "com.apple.developer.usernotifications.time-sensitive": "USERNOTIFICATIONS_TIMESENSITIVE",
    "com.apple.developer.family-controls": "FAMILY_CONTROLS",
    "com.apple.developer.weatherkit": "WEATHERKIT",
    "com.apple.developer.homekit": "HOMEKIT",
    "com.apple.developer.nfc.readersession.formats": "NFC_TAG_READING",
    "com.apple.developer.game-center": "GAME_CENTER",
}
#: Entitlements Apple grants only on request; a profile can't be made to carry them here.
REQUESTED = ("com.apple.developer.networking.multicast", "com.apple.developer.kernel.increased-memory-limit")

KINDS = {
    "appstore": ("IOS_APP_STORE", ("DISTRIBUTION", "IOS_DISTRIBUTION"), "Apple Distribution"),
    "development": ("IOS_APP_DEVELOPMENT", ("DEVELOPMENT", "IOS_DEVELOPMENT"), "Apple Development"),
}
#: Remake a profile this close to its expiry.
FRESH_DAYS = 14
KEYCHAIN = "$HOME/Library/Keychains/build.keychain-db"
PROFILE_DIRS = ('"$HOME/Library/Developer/Xcode/UserData/Provisioning Profiles"',
                '"$HOME/Library/MobileDevice/Provisioning Profiles"')


class SigningError(AscError):
    pass


# -- the Mac ---------------------------------------------------------------

def ssh(host: str, script: str, *, stdin: bytes | None = None, timeout: int = 600) -> str:
    """Run a bash script on the Mac and return its output; raise with its error output.

    With `stdin`, the script is one remote command line and `stdin` is fed to it
    (for writing files); otherwise the script itself goes in on stdin.
    """
    base = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host]
    if stdin is None:
        r = subprocess.run(base + ["bash", "-s"], input=script.encode(), capture_output=True, timeout=timeout)
    else:
        r = subprocess.run(base + [script], input=stdin, capture_output=True, timeout=timeout)
    if r.returncode != 0:
        raise SigningError(f"on {host}: {(r.stderr or r.stdout).decode(errors='replace').strip()[-1500:]}")
    return r.stdout.decode(errors="replace")


def _settings(host: str, args: str) -> list[dict]:
    out = ssh(host, f"xcodebuild {args} -showBuildSettings -json", timeout=300)
    return json.loads(out[out.index("["):])


def targets(host: str, project: str, scheme: str, configuration: str = "Release") -> list[dict]:
    """The scheme's app and every extension it embeds: name, bundle id, entitlements (dict).

    Asked for a scheme, xcodebuild lists only the app; its extensions are the project's
    other app-extension targets whose bundle ids start with the app's (Apple requires that).
    """
    q = shlex.quote
    app = next((t for t in _settings(host, f"-project {q(project)} -scheme {q(scheme)} -configuration {configuration} "
                                           "-destination generic/platform=iOS")
                if t.get("buildSettings", {}).get("WRAPPER_EXTENSION") == "app"), None)
    if app is None:
        raise SigningError(f"scheme {scheme} builds no app")
    root = app["buildSettings"]["PRODUCT_BUNDLE_IDENTIFIER"]
    found, seen = [], set()
    for t in [app] + _settings(host, f"-project {q(project)} -alltargets -configuration {configuration}"):
        s = t.get("buildSettings", {})
        bid = s.get("PRODUCT_BUNDLE_IDENTIFIER", "")
        if bid in seen or not (bid == root or (bid.startswith(root + ".") and s.get("WRAPPER_EXTENSION") == "appex")):
            continue
        seen.add(bid)
        ent = {}
        if s.get("CODE_SIGN_ENTITLEMENTS"):
            path = f'{s["SRCROOT"]}/{s["CODE_SIGN_ENTITLEMENTS"]}'
            ent = json.loads(ssh(host, f"plutil -convert json -o - {q(path)}"))
        found.append({"target": t["target"], "bundle_id": bid, "entitlements": ent,
                      "team": s.get("DEVELOPMENT_TEAM", "")})
    return found


def identities(host: str) -> set[str]:
    """SHA-1s of the signing identities in the Mac's build keychain."""
    out = ssh(host, f'security find-identity -v -p codesigning "{KEYCHAIN}"')
    return {m.upper() for m in re.findall(r"\b([0-9A-Fa-f]{40})\b", out)}


def install(host: str, raw: bytes, uuid: str) -> None:
    for d in PROFILE_DIRS:
        ssh(host, f"mkdir -p {d} && cat > {d}/{uuid}.mobileprovision", stdin=raw)


# -- Apple's side ------------------------------------------------------------

#: Identifiers only developer.apple.com can create and assign to an App ID.
PORTAL_ONLY = {"com.apple.security.application-groups": "App Groups",
               "com.apple.developer.icloud-container-identifiers": "iCloud Containers"}


def needs(entitlements: dict) -> tuple[set[str], dict[str, set[str]]]:
    """The capabilities an entitlements file needs, and the portal-only identifiers it names."""
    caps = {CAPABILITIES[k] for k in entitlements if k in CAPABILITIES}
    named = {k: set(entitlements.get(k) or []) for k in PORTAL_ONLY if entitlements.get(k)}
    return caps, named


def decode(content: str) -> dict:
    raw = base64.b64decode(content)
    return plistlib.loads(re.search(rb"<\?xml.*</plist>", raw, re.S).group(0))


def covers(profile: dict, entitlements: dict, cert_sha1s: set[str], devices: set[str] | None = None) -> list[str]:
    """Why a decoded profile falls short of these entitlements, certificates and (development)
    devices ([] = it covers)."""
    have, why = profile.get("Entitlements", {}), []
    if devices is not None:
        missing = devices - set(profile.get("ProvisionedDevices") or [])
        if missing:
            why.append(f"{len(missing)} new device{'s' * (len(missing) != 1)}")
    for key, want in entitlements.items():
        if key in ("keychain-access-groups", "get-task-allow", "com.apple.developer.team-identifier",
                   "application-identifier") or key in REQUESTED:
            continue
        if key not in have:
            why.append(f"no {key}")
        elif key in PORTAL_ONLY:
            missing = set(want or []) - set(have[key] or [])
            if missing:
                why.append(f"no {PORTAL_ONLY[key]} entry " + ", ".join(sorted(missing)))
        elif isinstance(want, list) and have[key] != "*" and "*" not in (have[key] or []):
            missing = {w for w in want if w not in (have[key] or [])}
            if missing and key != "com.apple.developer.associated-domains":
                why.append(f"{key} lacks " + ", ".join(sorted(map(str, missing))))
    certs = {hashlib.sha1(c).hexdigest().upper() for c in profile.get("DeveloperCertificates", [])}
    if not certs & cert_sha1s:
        why.append("not signed for this Mac's certificate")
    exp = profile.get("ExpirationDate")
    if exp and exp.replace(tzinfo=None) < dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(days=FRESH_DAYS):
        why.append("expires soon")
    return why


def _all(c, path):
    out, url = [], API + path
    while url:
        r = c.get(url)
        out += r.get("data", [])
        url = r.get("links", {}).get("next")
    return out


def bundle(c, identifier: str, name: str, report: list[str]) -> dict:
    d = _all(c, f"/bundleIds?filter[identifier]={identifier}&filter[platform]=IOS&include=bundleIdCapabilities&limit=200")
    d = [b for b in d if b["attributes"]["identifier"] == identifier]
    if d:
        return d[0]
    clean = re.sub(r"[^A-Za-z0-9 ]", " ", name).strip() or "App"
    b = c.write("POST", API + "/bundleIds", {"data": {"type": "bundleIds", "attributes": {
        "identifier": identifier, "name": clean[:60], "platform": "IOS"}}})["data"]
    report.append(f"registered App ID {identifier}")
    return b


def capabilities(c, b: dict, caps: set[str], report: list[str]) -> bool:
    have = {x["attributes"]["capabilityType"] for x in
            _all(c, f"/bundleIds/{b['id']}/bundleIdCapabilities")}
    added = False
    for cap in sorted(caps - have):
        c.write("POST", API + "/bundleIdCapabilities", {"data": {"type": "bundleIdCapabilities",
               "attributes": {"capabilityType": cap},
               "relationships": {"bundleId": {"data": {"type": "bundleIds", "id": b["id"]}}}}})
        report.append(f"turned on {cap} for {b['attributes']['identifier']}")
        added = True
    return added


def certificates(c, kind: str, on_mac: set[str]) -> list[dict]:
    types = KINDS[kind][1]
    found = []
    for cert in _all(c, "/certificates?limit=200&fields[certificates]=certificateType,certificateContent,name,expirationDate"):
        a = cert["attributes"]
        if a["certificateType"] in types and \
                hashlib.sha1(base64.b64decode(a["certificateContent"])).hexdigest().upper() in on_mac:
            found.append(cert)
    if not found:
        raise SigningError(f"the build Mac's keychain holds no {KINDS[kind][2]} certificate that Apple "
                           "lists for this team; make one in Xcode (Settings, Accounts, Manage Certificates) "
                           "and import it into build.keychain-db")
    return found


def profile(c, kind: str, b: dict, entitlements: dict, certs: list[dict], on_mac: set[str],
            report: list[str], force: bool = False) -> tuple[str, dict, bytes]:
    """The covering profile for this App ID and kind, made if needed: (name, decoded, raw)."""
    identifier = b["attributes"]["identifier"]
    name = f"Herald {kind} {identifier}"
    devices = None
    if kind == "development":
        listed = [d for d in _all(c, "/devices?limit=200&filter[status]=ENABLED")
                  if d["attributes"].get("platform") in ("IOS", "UNIVERSAL")]
        devices = {d["attributes"]["udid"] for d in listed}
    existing = [p for p in _all(c, f"/profiles?filter[name]={urllib.parse.quote(name)}&limit=200&fields[profiles]=name,profileState,profileContent,profileType")
                if p["attributes"]["name"] == name]
    for p in existing:
        if p["attributes"]["profileState"] == "ACTIVE" and not force:
            dec = decode(p["attributes"]["profileContent"])
            if not covers(dec, entitlements, on_mac, devices):
                return name, dec, base64.b64decode(p["attributes"]["profileContent"])
    reasons = []
    for p in existing:
        if p["attributes"]["profileState"] == "ACTIVE":
            reasons = covers(decode(p["attributes"]["profileContent"]), entitlements, on_mac, devices) or ["refreshed"]
        c.write("DELETE", f"{API}/profiles/{p['id']}")
    rel = {"bundleId": {"data": {"type": "bundleIds", "id": b["id"]}},
           "certificates": {"data": [{"type": "certificates", "id": x["id"]} for x in certs]}}
    if kind == "development":
        rel["devices"] = {"data": [{"type": "devices", "id": d["id"]} for d in listed]}
    p = c.write("POST", API + "/profiles", {"data": {"type": "profiles",
               "attributes": {"name": name, "profileType": KINDS[kind][0]}, "relationships": rel}})["data"]
    dec = decode(p["attributes"]["profileContent"])
    report.append(f"made profile {name}" + (f" ({'; '.join(reasons)})" if reasons else ""))
    return name, dec, base64.b64decode(p["attributes"]["profileContent"])


def ensure(c, host: str, project: str, scheme: str, kind: str = "appstore",
           configuration: str = "Release", workdir: str = "/tmp/herald-signing") -> dict:
    """Make the scheme's targets signable for `kind` and return how to sign with that.

    Returns {"xcconfig", "export_plist", "targets", "profiles": {bundle id: name}, "report": [...]}:
    paths on the Mac for `xcodebuild archive -xcconfig ...` and `-exportArchive
    -exportOptionsPlist ...`.
    """
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    report: list[str] = []
    ts = targets(host, project, scheme, configuration)
    team = next((t["team"] for t in ts if t["team"]), "")
    on_mac = identities(host)
    certs = certificates(c, kind, on_mac)
    names, missing = {}, {}
    for t in ts:
        caps, named = needs(t["entitlements"])
        b = bundle(c, t["bundle_id"], t["target"], report)
        changed = capabilities(c, b, caps, report)
        name, dec, raw = profile(c, kind, b, t["entitlements"], certs, on_mac, report, force=changed)
        have = dec.get("Entitlements", {})
        for key, wanted in named.items():
            lacking = wanted - set(have.get(key) or [])
            if lacking:
                missing.setdefault(PORTAL_ONLY[key], {}).setdefault(t["bundle_id"], set()).update(lacking)
        if any(t["bundle_id"] in ids for ids in missing.values()):
            continue
        install(host, raw, dec["UUID"])
        names[t["bundle_id"]] = (t["target"], name)
    if missing:
        steps = []
        for label, by_app in missing.items():
            ids = sorted({x for xs in by_app.values() for x in xs})
            steps.append(f"switch the Identifiers filter to {label}, add " + ", ".join(ids)
                         + " (skip any that exist); then open each App ID (" + ", ".join(sorted(by_app))
                         + f"), Configure next to {label}, tick it, Continue, Save")
        raise SigningError(
            "Apple's API can't create these or attach them to an App ID. On developer.apple.com, "
            "Certificates, Identifiers & Profiles: " + "; ".join(steps)
            + ". Then run this again; the profiles are remade automatically.")
    identity = KINDS[kind][2]
    lines = ["CODE_SIGN_STYLE = Manual", f"CODE_SIGN_IDENTITY = {identity}",
             "PROVISIONING_PROFILE_SPECIFIER = $(HERALD_PROFILE_$(TARGET_NAME))"]
    if team:
        lines.append(f"DEVELOPMENT_TEAM = {team}")
    lines += [f"HERALD_PROFILE_{target} = {name}" for target, name in names.values()]
    method = "app-store-connect" if kind == "appstore" else "debugging"
    plist = plistlib.dumps({"method": method, "destination": "export", "teamID": team,
                            "signingStyle": "manual", "signingCertificate": identity,
                            "manageAppVersionAndBuildNumber": False,
                            "provisioningProfiles": {bid: name for bid, (_, name) in names.items()}}).decode()
    xc, ex = f"{workdir}/{kind}.xcconfig", f"{workdir}/{kind}-export.plist"
    ssh(host, f"mkdir -p {workdir} && cat > {xc}", stdin=("\n".join(lines) + "\n").encode())
    ssh(host, f"cat > {ex}", stdin=plist.encode())
    return {"xcconfig": xc, "export_plist": ex, "team": team, "targets": ts,
            "profiles": {bid: name for bid, (_, name) in names.items()}, "report": report}


def register_device(c, udid: str, name: str) -> str:
    """Add an iPhone to the team so development builds install on it. Returns a sentence."""
    udid = udid.strip()
    if not re.fullmatch(r"[0-9A-Fa-f-]{24,40}", udid):
        raise SigningError("that doesn't look like a device UDID (Finder or Xcode shows it; 25 or 40 characters)")
    for d in _all(c, "/devices?limit=200"):
        if d["attributes"]["udid"].lower() == udid.lower():
            return f"{d['attributes']['name']} is already registered ({d['attributes']['status']})"
    c.write("POST", API + "/devices", {"data": {"type": "devices", "attributes": {
        "name": name[:50], "udid": udid, "platform": "IOS"}}})
    return f"registered {name}; development profiles pick it up on the next build"
