"""Verify an approved, already-exported IPA on its build Mac. No network or upload."""
from __future__ import annotations

import datetime as dt
import fnmatch
import hashlib
import json
import pathlib
import plistlib
import stat
import subprocess
import sys
import tempfile
import zipfile


def safe_archive(z: zipfile.ZipFile) -> None:
    for entry in z.infolist():
        path = pathlib.PurePosixPath(entry.filename)
        if path.is_absolute() or ".." in path.parts or stat.S_ISLNK(entry.external_attr >> 16):
            raise ValueError("IPA contains an unsafe archive path")
    if sum(e.file_size for e in z.infolist()) > 2 * 1024**3:
        raise ValueError("IPA expands beyond the 2 GiB verification limit")


def run(args: list[str]) -> bytes:
    r = subprocess.run(args, capture_output=True, timeout=120)
    if r.returncode:
        raise ValueError("artifact verification failed: " + r.stderr.decode(errors="replace")[-1200:])
    return r.stdout


def verify(p: dict) -> dict:
    ipa = pathlib.Path(p["ipa"])
    if hashlib.sha256(ipa.read_bytes()).hexdigest() != p["sha256"]:
        raise ValueError("IPA SHA256 changed since approval")
    with zipfile.ZipFile(ipa) as z:
        safe_archive(z)
    with tempfile.TemporaryDirectory(prefix="herald-ipa-verify-") as tmp:
        run(["/usr/bin/unzip", "-q", str(ipa), "-d", tmp])
        apps = list((pathlib.Path(tmp) / "Payload").glob("*.app"))
        if len(apps) != 1:
            raise ValueError("IPA must contain exactly one app")
        app = apps[0]
        # Require an Apple trust chain, not merely a certificate with a familiar name.
        run(["codesign", "--verify", "--deep", "--strict", "-R=anchor apple generic", str(app)])
        targets = [app] + sorted((app / "PlugIns").glob("*.appex"))
        facts: dict[str, list[str]] = {"extension": [], "ipa": [str(ipa)]}
        found = set()
        for target in targets:
            run(["codesign", "--verify", "--strict", "-R=anchor apple generic", str(target)])
            info = plistlib.loads((target / "Info.plist").read_bytes())
            bundle = info["CFBundleIdentifier"]
            if bundle not in p["targets"] or bundle in found:
                raise ValueError("IPA target does not match the approved project")
            found.add(bundle)
            if info["CFBundleShortVersionString"] != p["version"] or info["CFBundleVersion"] != str(p["build"]):
                raise ValueError("IPA app/extension version does not match approval")
            ent = plistlib.loads(run(["codesign", "-d", "--entitlements", ":-", str(target)]))
            if ent.get("get-task-allow"):
                raise ValueError("IPA contains a debuggable target")
            if ent.get("com.apple.developer.team-identifier") != p["team"]:
                raise ValueError("IPA belongs to a different team")
            if ent.get("application-identifier") != p["team"] + "." + bundle:
                raise ValueError("IPA application identifier does not match its bundle")
            profile = plistlib.loads(run(["security", "cms", "-D", "-i", str(target / "embedded.mobileprovision")]))
            expiry = profile["ExpirationDate"].replace(tzinfo=dt.timezone.utc)
            if expiry <= dt.datetime.now(dt.timezone.utc) or profile.get("ProvisionedDevices") or profile.get("ProvisionsAllDevices"):
                raise ValueError("IPA needs a current App Store provisioning profile")
            if p["team"] not in profile.get("TeamIdentifier", []):
                raise ValueError("IPA profile belongs to a different team")
            allowed = profile.get("Entitlements", {})
            if allowed.get("get-task-allow") or not fnmatch.fnmatchcase(ent["application-identifier"], allowed.get("application-identifier", "")):
                raise ValueError("IPA profile does not permit this distribution application")
            for key in ("com.apple.security.application-groups", "com.apple.developer.associated-domains"):
                wanted = p["targets"][bundle].get(key, [])
                if not set(wanted) <= set(ent.get(key, [])):
                    raise ValueError("IPA is missing project entitlement " + key)
                permitted = allowed.get(key, [])
                permitted = [permitted] if isinstance(permitted, str) else permitted
                if any(not any(fnmatch.fnmatchcase(value, pattern) for pattern in permitted) for value in ent.get(key, [])):
                    raise ValueError("IPA profile does not permit signed entitlement " + key)
            if target == app:
                facts.update(bundle=[bundle], version=[info["CFBundleShortVersionString"]], build=[info["CFBundleVersion"]],
                             encryption=[str(info.get("ITSAppUsesNonExemptEncryption", "missing")).lower()])
                detail = subprocess.run(["codesign", "-dvv", str(target)], capture_output=True, text=True, check=True).stderr
                facts["signer"] = [next((s.removeprefix("Authority=") for s in detail.splitlines() if s.startswith("Authority=")), "")]
                binary = (target / info["CFBundleExecutable"]).read_bytes()
                facts["forbidden"] = [s for s in p.get("forbid", []) if s.encode() in binary]
            else:
                facts["extension"].append(f"{target.name}:{info['CFBundleShortVersionString']}:{info['CFBundleVersion']}")
        if found != set(p["targets"]):
            raise ValueError("IPA is missing a project target")
        # Detect replacement during verification, before returning control to the uploader.
        if hashlib.sha256(ipa.read_bytes()).hexdigest() != p["sha256"]:
            raise ValueError("IPA changed during verification")
        return facts


if __name__ == "__main__":
    print(json.dumps(verify(json.loads(sys.argv[1]))))
