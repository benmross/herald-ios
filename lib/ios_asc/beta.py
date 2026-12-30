"""`ios.beta`: who may test an uploaded build, through an approved red action.

`ios.testflight` puts a build in App Store Connect. This does the rest, in two operations.

internal: a group that gets every build, and named App Store Connect users in it.
  {"op": "internal", "bundle_id", "group": "Internal", "testers": ["account-holder@example.com"]}
  Nothing here is reviewed by Apple. `ios-beta internal` fills in the account holder.

external: the texts testers and Apple's reviewers read, an external group, the build in
it, submission to Beta App Review, and the public link.
  {"op": "external", "bundle_id", "version": "1.0", "build": 75,
   "build_id":       App Store Connect's id for that build, so another one is refused
   "locale":         "en-US",
   "description":    what testers read about the beta
   "feedback_email": where testers' feedback and replies go; testers see it
   "privacy_url":    https address of the privacy policy
   "contact":        {"first_name", "last_name", "phone", "email"}, for Apple's reviewers only
   "notes":          for Apple's reviewers only
   "uses_non_exempt_encryption": false,
   "group":          "Public beta",
   "public_link":    true,
   "tester_limit":   optional, 1 to 10000, how many may join through the link
   "what_to_test":   optional, testers read it beside the build}

Both are safe to run again: what App Store Connect already holds is left alone and only
the rest is done. That is also how the public link is turned on later, if Apple refuses it
before the build is approved: run the same payload again.

Types and attributes are from Apple's OpenAPI specification 4.6.1. Apple wants an internal
group before an external one, a description in every beta localization, and one build per
version in review at a time (App Store Connect Help, "Invite external testers").
"""
from __future__ import annotations

import re
import time
import unicodedata
from urllib.parse import quote

from .client import AscError, Client

INTERNAL = {"op", "bundle_id", "group", "testers"}
EXTERNAL = {"op", "bundle_id", "version", "build", "build_id", "locale", "description", "feedback_email",
            "privacy_url", "contact", "notes", "uses_non_exempt_encryption", "group", "public_link"}
EXTERNAL_OPTIONAL = {"tester_limit", "what_to_test"}
CONTACT = {"first_name", "last_name", "phone", "email"}
#: App Store Connect roles that can be internal testers.
TESTER_ROLES = {"ACCOUNT_HOLDER", "ADMIN", "APP_MANAGER", "DEVELOPER", "MARKETING"}
EMAIL = r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+"
#: One Telegram message holds 4096 UTF-16 units; the tap must never be cut off.
TAP_LIMIT = 3500
PASSED = ("READY_FOR_BETA_TESTING", "IN_BETA_TESTING", "BETA_APPROVED")


# -- payload --------------------------------------------------------------
def _text(name: str, value, limit: int = 4000, lines: bool = False) -> None:
    """Refuse anything the tap could not show literally."""
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{name} must be text, with no space around it")
    if "FILL IN" in value:
        raise ValueError(f"{name} is still blank; fill it in first")
    if len(value) > limit:
        raise ValueError(f"{name} is {len(value)} characters, limit {limit}")
    if "`" in value or any(unicodedata.category(ch)[0] == "C" and ch != "\u200d" and not (lines and ch == "\n")
                           for ch in value):
        raise ValueError(f"{name} has a character the approval cannot show exactly")


def _email(name: str, value) -> None:
    _text(name, value, 254)
    if not re.fullmatch(EMAIL, value):
        raise ValueError(f"{name} is not an email address")


def _check(p: dict) -> None:
    op = p.get("op")
    need, extra = {"internal": (INTERNAL, set()), "external": (EXTERNAL, EXTERNAL_OPTIONAL)}.get(op, (None, None))
    if need is None:
        raise ValueError("ios.beta needs op internal or external")
    if not need <= set(p) or set(p) - need - extra:
        raise ValueError(f"ios.beta {op} needs exactly " + ", ".join(sorted(need)) +
                         (" (optional: " + ", ".join(sorted(extra)) + ")" if extra else ""))
    if not isinstance(p["bundle_id"], str) or not re.fullmatch(r"[A-Za-z0-9.\-]+", p["bundle_id"]):
        raise ValueError("bad bundle_id")
    _text("group", p["group"], 50)
    if op == "internal":
        if not isinstance(p["testers"], list) or not p["testers"]:
            raise ValueError("testers must name at least one App Store Connect user")
        for t in p["testers"]:
            _email("tester", t)
        if len({t.lower() for t in p["testers"]}) != len(p["testers"]):
            raise ValueError("a tester is named twice")
        return
    if not isinstance(p["version"], str) or not re.fullmatch(r"\d+(\.\d+){0,2}", p["version"]):
        raise ValueError("bad version")
    if type(p["build"]) is not int or p["build"] < 1:
        raise ValueError("build must be a positive whole number")
    if not isinstance(p["build_id"], str) or not re.fullmatch(r"[A-Za-z0-9-]+", p["build_id"]):
        raise ValueError("bad build_id")
    if not isinstance(p["locale"], str) or not re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z]+)?", p["locale"]):
        raise ValueError("bad locale")
    _text("description", p["description"], lines=True)
    _text("notes", p["notes"], lines=True)
    if "what_to_test" in p:
        _text("what_to_test", p["what_to_test"], lines=True)
    _email("feedback_email", p["feedback_email"])
    _text("privacy_url", p["privacy_url"], 255)
    if not re.fullmatch(r"https://[^\s/]+\.[^\s/]+(/\S*)?", p["privacy_url"]):
        raise ValueError("privacy_url must be an https address")
    who = p["contact"]
    if not isinstance(who, dict) or set(who) != CONTACT:
        raise ValueError("contact needs exactly " + ", ".join(sorted(CONTACT)))
    _text("contact first_name", who["first_name"], 100)
    _text("contact last_name", who["last_name"], 100)
    _text("contact phone", who["phone"], 30)
    if not re.fullmatch(r"\+[0-9][0-9 ().-]{6,}", who["phone"]):
        raise ValueError("contact phone needs its country code, like +1 555 010 0100")
    _email("contact email", who["email"])
    if p["uses_non_exempt_encryption"] is not False:
        raise ValueError("only the answer false is supported; an app with its own encryption needs its documents "
                         "added in App Store Connect")
    if type(p["public_link"]) is not bool:
        raise ValueError("public_link must be true or false")
    if "tester_limit" in p:
        if type(p["tester_limit"]) is not int or not 1 <= p["tester_limit"] <= 10000:
            raise ValueError("tester_limit must be 1 to 10000")
        if not p["public_link"]:
            raise ValueError("tester_limit only applies to a public link")


# -- what App Store Connect holds now ---------------------------------------
def _all(c: Client, path: str) -> list[dict]:
    out: list[dict] = []
    while path:
        r = c.get(path)
        out += r["data"]
        path = (r.get("links") or {}).get("next")
    return out


def _groups(c: Client, app_id: str) -> list[dict]:
    return _all(c, f"/v1/apps/{app_id}/betaGroups?limit=200")


def _named(groups: list[dict], name: str, internal: bool) -> dict | None:
    found = [g for g in groups if g["attributes"]["name"].lower() == name.lower()]
    if len(found) > 1:
        raise AscError(f"more than one group is called {name}; rename one in App Store Connect")
    if found and bool(found[0]["attributes"].get("isInternalGroup")) != internal:
        raise AscError(f"{name} is an {'external' if internal else 'internal'} group; use another name")
    return found[0] if found else None


def _count(c: Client, group: dict) -> int:
    r = c.get(f"/v1/betaGroups/{group['id']}/betaTesters?limit=1")
    return ((r.get("meta") or {}).get("paging") or {}).get("total", len(r["data"]))


def find_build(c: Client, app_id: str, version: str | None = None, build: int | None = None) -> dict | None:
    """The build with its beta detail, review and texts, or None if Apple doesn't list it. Newest by default."""
    path = f"/v1/builds?filter[app]={app_id}&filter[preReleaseVersion.platform]=IOS"
    if version:
        path += f"&filter[preReleaseVersion.version]={version}"
    if build:
        path += f"&filter[version]={build}"
    r = c.get(path + "&sort=-uploadedDate&limit=1"
              "&include=preReleaseVersion,buildBetaDetail,betaAppReviewSubmission,betaBuildLocalizations")
    if not r["data"]:
        return None
    b, inc = r["data"][0], r.get("included", [])
    # Only one build was asked for, so everything included belongs to it.
    one = lambda kind: next((i["attributes"] for i in inc if i["type"] == kind), {})
    return {"id": b["id"], "attributes": b["attributes"], "version": one("preReleaseVersions").get("version"),
            "external": one("buildBetaDetails").get("externalBuildState"),
            "internal": one("buildBetaDetails").get("internalBuildState"),
            "review": one("betaAppReviewSubmissions").get("betaReviewState"),
            "texts": [i for i in inc if i["type"] == "betaBuildLocalizations"]}


def account_holder(c: Client) -> str:
    found = [u["attributes"]["username"] for u in _all(c, "/v1/users?limit=200")
             if "ACCOUNT_HOLDER" in u["attributes"]["roles"]]
    if len(found) != 1:
        raise AscError("App Store Connect does not say who the account holder is; name the testers")
    return found[0]


def internal_group_name(c: Client, app_id: str) -> str:
    """The internal group that already gets every build, or the name for a new one."""
    return next((g["attributes"]["name"] for g in _groups(c, app_id)
                 if g["attributes"].get("isInternalGroup") and g["attributes"].get("hasAccessToAllBuilds")), "Internal")


def _internal(c: Client, p: dict) -> dict:
    app = c.app(p["bundle_id"])
    groups = _groups(c, app["id"])
    group = _named(groups, p["group"], internal=True)
    if group and not group["attributes"].get("hasAccessToAllBuilds"):
        raise AscError(f"{p['group']} does not get every build, and Apple does not let that be changed; use another name")
    if not group:
        other = internal_group_name(c, app["id"]) if any(
            g["attributes"].get("isInternalGroup") and g["attributes"].get("hasAccessToAllBuilds") for g in groups) else None
        if other:
            raise AscError(f"the internal group {other} already gets every build; use it")
    inside = {(t["attributes"].get("email") or "").lower() for t in
              _all(c, f"/v1/betaGroups/{group['id']}/betaTesters?limit=200")} if group else set()
    users = {u["attributes"]["username"].lower(): u for u in _all(c, "/v1/users?limit=200")}
    add, already = [], []
    for email in p["testers"]:
        u = users.get(email.lower())
        if not u:
            raise AscError(f"{email} is not a user of this App Store Connect account, so cannot test internally")
        a = u["attributes"]
        if not TESTER_ROLES & set(a["roles"]):
            raise AscError(f"{email}'s App Store Connect role cannot test internally")
        if not a.get("allAppsVisible") and app["id"] not in {
                x["id"] for x in _all(c, f"/v1/users/{u['id']}/visibleApps?limit=200")}:
            raise AscError(f"{email} has no access to this app in App Store Connect")
        (already if email.lower() in inside else add).append(a)
    return {"app": app, "group": group, "add": add, "already": already, "inside": len(inside),
            "todo": bool(add) or not group}


def _external(c: Client, p: dict) -> dict:
    app = c.app(p["bundle_id"])
    label = f"{p['version']} ({p['build']})"
    b = find_build(c, app["id"], p["version"], p["build"])
    if not b:
        raise AscError(f"App Store Connect does not list build {label} yet")
    if b["id"] != p["build_id"]:
        raise AscError(f"build {label} is not the build this names; ask again")
    a = b["attributes"]
    if a["processingState"] == "PROCESSING" or b["external"] == "PROCESSING":
        raise AscError(f"Apple is still processing build {label}; try again when it has finished")
    if a["processingState"] != "VALID" or b["external"] == "PROCESSING_EXCEPTION":
        raise AscError(f"Apple could not process build {label} ({a['processingState']})")
    if a.get("expired") or b["external"] == "EXPIRED":
        raise AscError(f"build {label} has expired")
    if a.get("buildAudienceType") == "INTERNAL_ONLY":
        raise AscError(f"build {label} was uploaded for internal testing only")
    if a.get("usesNonExemptEncryption"):
        raise AscError(f"build {label} says it uses its own encryption, which is not the answer given here")
    if b["external"] == "IN_EXPORT_COMPLIANCE_REVIEW":
        raise AscError(f"Apple is reviewing the encryption answer for build {label}")
    if b["review"] == "REJECTED" or b["external"] == "BETA_REJECTED":
        raise AscError(f"Beta App Review rejected build {label}; see why in App Store Connect")
    submit = not b["review"] and b["external"] not in PASSED + ("WAITING_FOR_BETA_REVIEW", "IN_BETA_REVIEW")
    if submit and c.get(f"/v1/builds?filter[app]={app['id']}&filter[preReleaseVersion.version]={p['version']}"
                        "&filter[preReleaseVersion.platform]=IOS&filter[betaAppReviewSubmission.betaReviewState]="
                        "WAITING_FOR_REVIEW,IN_REVIEW&limit=1")["data"]:
        raise AscError(f"another build of {p['version']} is already in Beta App Review, and Apple takes one at a time")

    groups = _groups(c, app["id"])
    if not any(g["attributes"].get("isInternalGroup") for g in groups):
        raise AscError("Apple wants an internal group before an external one; run the internal operation first")
    group = _named(groups, p["group"], internal=False)
    attached = bool(group) and any(x["id"] == b["id"] for x in
                                   _all(c, f"/v1/betaGroups/{group['id']}/builds?limit=200&fields[builds]=version"))

    texts = _all(c, f"/v1/apps/{app['id']}/betaAppLocalizations?limit=200")
    empty = [t["attributes"]["locale"] for t in texts
             if t["attributes"]["locale"] != p["locale"] and not t["attributes"].get("description")]
    if empty:
        raise AscError(f"the beta description for {', '.join(empty)} is empty, and Apple wants every one filled in")
    detail = c.get(f"/v1/apps/{app['id']}/betaAppReviewDetail")["data"]
    if detail["attributes"].get("demoAccountName") or detail["attributes"].get("demoAccountRequired"):
        raise AscError("App Store Connect holds a demo account for Beta App Review that this approval would not show; "
                       "remove it there, or submit there")

    who = p["contact"]
    want = {
        "text": {"description": p["description"], "feedbackEmail": p["feedback_email"],
                 "privacyPolicyUrl": p["privacy_url"]},
        "detail": {"contactFirstName": who["first_name"], "contactLastName": who["last_name"],
                   "contactPhone": who["phone"], "contactEmail": who["email"],
                   "demoAccountRequired": False, "notes": p["notes"]},
        "whats": {"whatsNew": p["what_to_test"]} if "what_to_test" in p else {},
        "link": {"publicLinkEnabled": True, "publicLinkLimitEnabled": "tester_limit" in p,
                 **({"publicLinkLimit": p["tester_limit"]} if "tester_limit" in p else {})} if p["public_link"] else {},
    }
    text = next((t for t in texts if t["attributes"]["locale"] == p["locale"]), None)
    whats = next((t for t in b["texts"] if t["attributes"]["locale"] == p["locale"]), None)

    def differs(have: dict | None, attrs: dict) -> bool:
        have = have["attributes"] if have else {}
        return any(have.get(k) != v and not (v is False and have.get(k) is None) for k, v in attrs.items())

    todo = {"text": differs(text, want["text"]), "detail": differs(detail, want["detail"]),
            "whats": differs(whats, want["whats"]), "encryption": a.get("usesNonExemptEncryption") is None,
            "group": not group, "attach": not attached, "submit": submit, "link": differs(group, want["link"])}
    return {"app": app, "build": b, "label": label, "group": group, "text": text, "detail": detail, "whats": whats,
            "want": want, "todo": todo, "others": [t["attributes"]["locale"] for t in texts if t is not text]}


def pending(c: Client, p: dict) -> bool:
    """Whether anything is left to do for this payload. Reads only."""
    _check(p)
    s = _internal(c, p) if p["op"] == "internal" else _external(c, p)
    return s["todo"] if p["op"] == "internal" else any(s["todo"].values())


# -- the tap ----------------------------------------------------------------
def _q(v) -> str:
    """Shown literally: Telegram would otherwise read markup in it."""
    return f"`{str(v).replace('`', chr(39))}`"


def _block(v: str) -> str:
    return f"```\n{v}\n```"


def render(c: Client, p: dict) -> str:
    if not pending(c, p):
        raise ValueError("nothing left to do; App Store Connect already holds all of this")
    text = "\n".join(_render_internal(c, p) if p["op"] == "internal" else _render_external(c, p))
    if len(text.encode("utf-16-le")) // 2 > TAP_LIMIT:
        raise ValueError("this approval would be cut off in Telegram; shorten the description or notes")
    return text


def _person(a: dict) -> str:
    return _q(f"{a.get('firstName') or ''} {a.get('lastName') or ''} <{a['username']}>".strip())


def _render_internal(c: Client, p: dict) -> list[str]:
    s = _internal(c, p)
    lines = [f"Set up internal TestFlight testing of {_q(s['app']['attributes']['name'])}?", "",
             f"Group: {_q(p['group'])}, " + (f"already there with {s['inside']} in it" if s["group"] else "new") +
             ". It gets every build automatically."]
    lines += [f"Add: {_person(a)}" for a in s["add"]] + [f"Already in it: {_person(a)}" for a in s["already"]]
    if s["add"]:
        lines.append("Apple emails each person added an invitation.")
    return lines + ["Nothing goes to App Review and nothing becomes public."]


def _render_external(c: Client, p: dict) -> list[str]:
    s = _external(c, p)
    todo, b, who = s["todo"], s["build"], p["contact"]
    name = _q(s["app"]["attributes"]["name"])
    steps = [label for key, label in (("submit", "submit it to Beta App Review"), ("link", "turn on its public link"))
             if todo[key]]
    title = f"TestFlight, {name} {s['label']}: " + (" and ".join(steps) or "update its testing details") + "?"
    if s["group"]:
        n = _count(c, s["group"])
        group = f"already there, with {n} tester{'s' * (n != 1)}" + (" who get this build once approved" if n else "")
    else:
        group = "new"
    review = "sent with this approval" if todo["submit"] else (b["review"] or b["external"] or "done").replace("_", " ").lower()
    if p["public_link"]:
        limit = f"up to {p['tester_limit']} testers" if "tester_limit" in p else "no limit set, Apple's is 10000"
        link = f"on, anyone who has it can join ({limit})"
        if b["review"] != "APPROVED":
            link += ". If Apple refuses this before the build is approved, it takes another approval later"
    else:
        link = "on already, left as it is" if s["group"] and s["group"]["attributes"].get("publicLinkEnabled") else "not turned on"
    lines = [title, "", f"Build uploaded: {b['attributes'].get('uploadedDate')}", f"Beta App Review: {review}",
             f"Group: {_q(p['group'])}, {group}", f"Public link: {link}", "",
             f"**Testers see** ({p['locale']})", "Description:", _block(p["description"])]
    if "what_to_test" in p:
        lines += ["What to test:", _block(p["what_to_test"])]
    elif s["whats"] and s["whats"]["attributes"].get("whatsNew"):
        lines += ["What to test, already on the build:", _block(s["whats"]["attributes"]["whatsNew"].replace("`", "'"))]
    lines += [f"Feedback email: {_q(p['feedback_email'])}", f"Privacy policy: {_q(p['privacy_url'])}"]
    if s["others"]:
        lines.append(f"Other languages stay as they are: {', '.join(s['others'])}")
    return lines + ["", "**Only Apple sees**", f"Contact: {_q(who['first_name'] + ' ' + who['last_name'])}",
                    f"Phone: {_q(who['phone'])}", f"Email: {_q(who['email'])}", "Sign-in needed: no",
                    "Encryption beyond what Apple exempts: no", "Review notes:", _block(p["notes"])]


# -- after the tap ------------------------------------------------------------
def _ref(kind: str, id_: str) -> dict:
    return {"data": {"type": kind, "id": id_}}


def _patch(c: Client, kind: str, id_: str, attrs: dict) -> dict:
    return c.write("PATCH", f"/v1/{kind}/{id_}", {"data": {"type": kind, "id": id_, "attributes": attrs}})


def _create(c: Client, kind: str, attrs: dict, relationships: dict) -> dict:
    data = {"type": kind, "relationships": relationships}
    if attrs:
        data["attributes"] = attrs
    return c.write("POST", f"/v1/{kind}", {"data": data})["data"]


def perform(c: Client, p: dict) -> tuple[str, str]:
    _check(p)
    done: list[str] = []
    try:
        return (_perform_internal if p["op"] == "internal" else _perform_external)(c, p, done)
    except AscError as exc:
        text = str(exc)
        for private in p.get("contact", {}).values():
            text = text.replace(private, "[withheld]")
        if done:
            text += f" (already done: {', '.join(done)}; run it again for the rest)"
        err = AscError(text)
        err.status = exc.status
        raise err from None


def _perform_internal(c: Client, p: dict, done: list[str]) -> tuple[str, str]:
    s = _internal(c, p)
    group = s["group"]
    if not group:
        group = _create(c, "betaGroups", {"name": p["group"], "isInternalGroup": True, "hasAccessToAllBuilds": True},
                        {"app": _ref("apps", s["app"]["id"])})
        done.append(f"made the group {p['group']}")
    for a in s["add"]:
        email = a["username"]
        known = next((t for t in c.get(f"/v1/betaTesters?filter[email]={quote(email, safe='')}&limit=200")["data"]
                      if (t["attributes"].get("email") or "").lower() == email.lower()), None)
        if known:
            c.write("POST", f"/v1/betaGroups/{group['id']}/relationships/betaTesters",
                    {"data": [{"type": "betaTesters", "id": known["id"]}]})
        else:
            names = {k: a[k] for k in ("firstName", "lastName") if a.get(k)}
            _create(c, "betaTesters", {"email": email, **names},
                    {"betaGroups": {"data": [{"type": "betaGroups", "id": group["id"]}]}})
        done.append(f"added {email}")
    return (f"Internal testing of {s['app']['attributes']['name']}: " + (", ".join(done) or "already set up"),
            f"betaGroup {group['id']}")


def _perform_external(c: Client, p: dict, done: list[str], poll: float = 5, polls: int = 24) -> tuple[str, str]:
    s = _external(c, p)
    todo, want, app_id, build_id = s["todo"], s["want"], s["app"]["id"], p["build_id"]
    if todo["text"]:
        if s["text"]:
            _patch(c, "betaAppLocalizations", s["text"]["id"], want["text"])
        else:
            _create(c, "betaAppLocalizations", {"locale": p["locale"], **want["text"]}, {"app": _ref("apps", app_id)})
        done.append("beta description")
    if todo["detail"]:
        _patch(c, "betaAppReviewDetails", s["detail"]["id"], want["detail"])
        done.append("review contact and notes")
    if todo["whats"]:
        if s["whats"]:
            _patch(c, "betaBuildLocalizations", s["whats"]["id"], want["whats"])
        else:
            _create(c, "betaBuildLocalizations", {"locale": p["locale"], **want["whats"]},
                    {"build": _ref("builds", build_id)})
        done.append("what to test")
    if todo["encryption"]:
        _patch(c, "builds", build_id, {"usesNonExemptEncryption": False})
        done.append("encryption answer")
        # Apple holds the build at Missing Compliance until it has taken the answer in.
        for _ in range(polls):
            if find_build(c, app_id, p["version"], p["build"])["external"] not in ("MISSING_EXPORT_COMPLIANCE", "PROCESSING"):
                break
            time.sleep(poll)
        else:
            raise AscError("Apple has not taken in the encryption answer yet")
    group = s["group"]
    if todo["group"]:
        group = _create(c, "betaGroups", {"name": p["group"], "isInternalGroup": False}, {"app": _ref("apps", app_id)})
        done.append(f"group {p['group']}")
    if todo["attach"]:
        c.write("POST", f"/v1/betaGroups/{group['id']}/relationships/builds",
                {"data": [{"type": "builds", "id": build_id}]})
        done.append("build added to the group")
    # Read again: the build must still be the one approved, and must not be submitted twice.
    now = _external(c, p)
    if now["todo"]["submit"]:
        _create(c, "betaAppReviewSubmissions", {}, {"build": _ref("builds", build_id)})
        done.append("submitted to Beta App Review")
    out, ref = f"{s['app']['attributes']['name']} {s['label']}: ", f"betaGroup {group['id']}"
    note = ""
    if todo["link"]:
        try:
            _patch(c, "betaGroups", group["id"], want["link"])
        except AscError as exc:
            # A refusal is expected before approval, and only then.
            if exc.status not in (409, 422) or now["build"]["review"] == "APPROVED":
                raise
            why = re.search(r'"detail"\s*:\s*"([^"]{1,200})', str(exc))
            note = (". Apple did not turn the public link on yet; run this again once the build is approved" +
                    (f" (Apple: {why[1]})" if why else ""))
        else:
            done.append("public link on")
    link = c.get(f"/v1/betaGroups/{group['id']}")["data"]["attributes"]
    if link.get("publicLinkEnabled") and link.get("publicLink"):
        note, ref = f". Public link: {link['publicLink']}", f"{ref}, {link['publicLink']}"
    return out + (", ".join(done) or "already set up") + note, ref


# -- status ---------------------------------------------------------------------
def status(c: Client, bundle_id: str, version: str | None = None, build: int | None = None) -> list[str]:
    """Processing, review state, groups and links, as text. Reads only."""
    app = c.app(bundle_id)
    say = lambda v: (v or "none").replace("_", " ").lower()
    lines = [f"{app['attributes']['name']} ({bundle_id})"]
    b = find_build(c, app["id"], version, build)
    if b:
        lines += [f"Build {b['version']} ({b['attributes']['version']}), id {b['id']}",
                  f"Processing: {say(b['attributes']['processingState'])}" + (", expired" if b["attributes"].get("expired") else ""),
                  f"Internal testing: {say(b['internal'])}", f"External testing: {say(b['external'])}",
                  f"Beta App Review: {say(b['review']) if b['review'] else 'not submitted'}"]
    else:
        lines.append("Build: not listed by App Store Connect yet")
    groups = _groups(c, app["id"])
    for g in groups:
        a, n = g["attributes"], _count(c, g)
        text = f"Group {a['name']}: {'internal' if a.get('isInternalGroup') else 'external'}, {n} tester{'s' * (n != 1)}"
        if not a.get("isInternalGroup"):
            limit = f" (limit {a['publicLinkLimit']})" if a.get("publicLinkLimitEnabled") else ""
            text += f", public link {a.get('publicLink')}{limit}" if a.get("publicLinkEnabled") else ", public link off"
        lines.append(text)
    return lines + ([] if groups else ["Groups: none"])
