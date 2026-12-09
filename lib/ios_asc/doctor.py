"""Everything an iOS build or release depends on, checked in one pass.

Each check returns (level, sentence) with level "ok", "warn" or "fail". Run before a
release, after an Xcode or macOS update, or when a build fails for a reason that isn't
in the code. Nothing here changes anything.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import re
import subprocess
import urllib.request

from .client import Client
from . import signing

API = signing.API


def _cfg(key: str):
    out = subprocess.run(["herald", "config", "get", key], capture_output=True, text=True).stdout
    return json.loads(out or "null")


def _reach(host: str) -> bool:
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, "true"],
                          capture_output=True).returncode == 0


def _days(iso: str) -> int:
    t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return (t - dt.datetime.now(dt.timezone.utc)).days


def run(host: str | None = None) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    host = host or _cfg("ios.build_host")
    fallback = _cfg("ios.fallback_host")
    try:
        c = Client()
        c.get(API + "/apps?limit=1")
        out.append(("ok", "App Store Connect key works"))
    except Exception as e:  # noqa: BLE001
        out.append(("fail", f"App Store Connect key: {e}"))
        c = None
    if not host or not _reach(host):
        out.append(("fail", f"build Mac {host} unreachable" + (f"; fallback {fallback} " + ("reachable" if fallback and _reach(fallback) else "unreachable") if fallback else "")))
        return out
    out.append(("ok", f"build Mac {host} reachable"))
    sh = lambda s: signing.ssh(host, s)  # noqa: E731
    xv = sh("xcodebuild -version | head -2 | tr '\\n' ' '; echo; xcode-select -p").splitlines()
    beta = "beta" in " ".join(xv).lower()
    out.append(("fail" if beta else "ok", f"{xv[0].strip()} at {xv[-1].strip()}" + (" (a beta can't ship to the App Store)" if beta else "")))
    free = int(sh("df -g \"$HOME\" | awk 'NR==2{print $4}'").strip() or 0)
    dd = sh("du -sg ~/Library/Developer/Xcode/DerivedData 2>/dev/null | cut -f1 || echo 0").strip() or "0"
    out.append(("fail" if free < 8 else "warn" if free < 15 else "ok",
                f"{free} GB free on the build Mac (DerivedData {dd} GB)"))
    try:
        sh('security unlock-keychain -p "$(cat $HOME/.config/build-keychain-pw)" $HOME/Library/Keychains/build.keychain-db')
        on_mac = signing.identities(host)
        out.append(("ok", f"build keychain unlocks; {len(on_mac)} signing identities"))
    except signing.SigningError as e:
        out.append(("fail", f"build keychain: {e}"))
        on_mac = set()
    if c:
        if sh(f"test -f $HOME/private_keys/AuthKey_{c.key_id}.p8 && echo y || echo n").strip() != "y":
            out.append(("warn", "the API key file isn't on the build Mac yet; ios.testflight copies it there on first use"))
        certs = signing._all(c, "/certificates?limit=200&fields[certificates]=certificateType,certificateContent,name,expirationDate")
        for label, types in (("Apple Distribution", ("DISTRIBUTION", "IOS_DISTRIBUTION")),
                             ("Apple Development", ("DEVELOPMENT", "IOS_DEVELOPMENT")),
                             ("Developer ID Application", ("DEVELOPER_ID_APPLICATION",))):
            mine = [x for x in certs if x["attributes"]["certificateType"] in types and
                    hashlib.sha1(base64.b64decode(x["attributes"]["certificateContent"])).hexdigest().upper() in on_mac]
            if not mine:
                out.append(("warn" if label.startswith("Developer ID") else "fail",
                            f"no {label} certificate in the build keychain that Apple still lists"))
                continue
            left = max(_days(x["attributes"]["expirationDate"]) for x in mine)
            out.append(("fail" if left < 7 else "warn" if left < 45 else "ok", f"{label} certificate: {left} days left"))
        soon = []
        for p in signing._all(c, "/profiles?limit=200&fields[profiles]=name,profileState,expirationDate"):
            a = p["attributes"]
            if a["name"].startswith("Herald ") and a["profileState"] == "ACTIVE" and _days(a["expirationDate"]) < 30:
                soon.append(a["name"])
        out.append(("ok" if not soon else "warn", "Herald's profiles are current" if not soon else
                    f"{len(soon)} profiles expire within 30 days; the next build remakes them"))
        devices = [d for d in signing._all(c, "/devices?limit=200&filter[status]=ENABLED")]
        out.append(("ok" if devices else "warn", f"{len(devices)} registered test devices"))
    booted = sh("xcrun simctl list devices booted | grep -c Booted || true").strip() or "0"
    runtimes = sh("xcrun simctl list runtimes | grep -c '^iOS' || true").strip() or "0"
    out.append(("warn" if int(booted) > 2 else "ok", f"{runtimes} iOS simulator runtimes; {booted} simulators running"))
    ota = _cfg("ios.ota_url")
    if ota:
        try:
            urllib.request.urlopen(urllib.request.Request(ota, method="HEAD"), timeout=10)
            out.append(("ok", "install page server answers"))
        except Exception as e:  # noqa: BLE001
            out.append(("warn", f"install page server at {ota}: {e}"))
    return out
