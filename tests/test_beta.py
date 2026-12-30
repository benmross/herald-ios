import copy
import pathlib
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, unquote

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from ios_asc import beta
from ios_asc.client import AscError, Client

HOLDER = "holder+asc@example.com"
INTERNAL = {"op": "internal", "bundle_id": "com.example.app", "group": "Internal", "testers": [HOLDER]}
EXTERNAL = {"op": "external", "bundle_id": "com.example.app", "version": "1.0", "build": 75, "build_id": "b75",
            "locale": "en-US", "description": "A test of Example.\nIt does one thing.", "feedback_email": "beta@example.com",
            "privacy_url": "https://example.com/privacy",
            "contact": {"first_name": "Robin", "last_name": "Vale", "phone": "+1 555 010 0100", "email": "robin@example.com"},
            "notes": "Tap Try the demo.", "uses_non_exempt_encryption": False, "group": "Public beta",
            "public_link": True, "tester_limit": 200}


class Fake(Client):
    """A small App Store Connect: writes change what later reads return."""

    def __init__(self, internal=True):
        self.writes, self.link_refused, self.fail = [], False, None
        self.build = {"id": "b75", "type": "builds", "attributes": {
            "version": "75", "processingState": "VALID", "expired": False, "buildAudienceType": "APP_STORE_ELIGIBLE",
            "usesNonExemptEncryption": False, "uploadedDate": "2026-01-02T03:04:05-08:00"}}
        self.external, self.review, self.other_in_review = "READY_FOR_BETA_SUBMISSION", None, False
        self.groups, self.members, self.group_builds = {}, {}, {}
        self.testers, self.texts, self.whats = {}, {}, {}
        self.detail = dict.fromkeys(("contactFirstName", "contactLastName", "contactPhone", "contactEmail",
                                     "demoAccountName", "demoAccountPassword", "demoAccountRequired", "notes"))
        self.users = [
            {"id": "u1", "attributes": {"username": HOLDER, "firstName": "Robin", "lastName": "Vale",
                                        "roles": ["ACCOUNT_HOLDER", "ADMIN"], "allAppsVisible": True}},
            {"id": "u2", "attributes": {"username": "dev@example.com", "roles": ["DEVELOPER"], "allAppsVisible": False}},
            {"id": "u3", "attributes": {"username": "help@example.com", "roles": ["CUSTOMER_SUPPORT"], "allAppsVisible": True}}]
        if internal:
            self.add_group("Internal", isInternalGroup=True, hasAccessToAllBuilds=True)

    def add_group(self, name, **attrs):
        gid = f"g{len(self.groups) + 1}"
        self.groups[gid] = {"type": "betaGroups", "id": gid, "attributes": {"name": name, **attrs}}
        self.members[gid], self.group_builds[gid] = [], []
        return self.groups[gid]

    def get(self, path):
        return copy.deepcopy(self._get(path))

    def _get(self, path):
        url, _, query = path.partition("?")
        part, q = url.split("/")[2:], parse_qs(query)
        rows = lambda items: [{"id": k, "attributes": v} for k, v in items.items()]
        if part == ["apps"]:
            return {"data": [{"id": "1", "attributes": {"name": "Example", "bundleId": "com.example.app"}}]}
        if part == ["users"]:
            return {"data": self.users}
        if part[0] == "users":
            return {"data": [{"id": "9"}]}
        if part == ["apps", "1", "betaGroups"]:
            return {"data": list(self.groups.values())}
        if part == ["apps", "1", "betaAppLocalizations"]:
            return {"data": rows(self.texts)}
        if part == ["apps", "1", "betaAppReviewDetail"]:
            return {"data": {"id": "1", "attributes": self.detail}}
        if part[0] == "betaGroups" and len(part) == 2:
            return {"data": self.groups[part[1]]}
        if part[0] == "betaGroups" and part[2] == "betaTesters":
            ids = self.members[part[1]]
            return {"data": [{"id": i, "attributes": {"email": self.testers[i]}} for i in ids],
                    "meta": {"paging": {"total": len(ids)}}}
        if part[0] == "betaGroups" and part[2] == "builds":
            return {"data": [{"id": i} for i in self.group_builds[part[1]]]}
        if part == ["betaTesters"]:
            assert "+" not in query, "an address must be escaped in a query"
            want = unquote(query.split("filter[email]=")[1].split("&")[0])
            return {"data": [{"id": i, "attributes": {"email": e}} for i, e in self.testers.items() if e == want]}
        if part == ["builds"]:
            if "filter[betaAppReviewSubmission.betaReviewState]" in q:
                return {"data": [{"id": "other"}] if self.other_in_review else []}
            if q.get("filter[version]", ["75"]) != ["75"]:
                return {"data": []}
            inc = [{"type": "preReleaseVersions", "id": "v", "attributes": {"version": "1.0"}},
                   {"type": "buildBetaDetails", "id": "b75", "attributes": {
                       "externalBuildState": self.external, "internalBuildState": "IN_BETA_TESTING"}}]
            inc += [{"type": "betaBuildLocalizations", "id": k, "attributes": v} for k, v in self.whats.items()]
            if self.review:
                inc.append({"type": "betaAppReviewSubmissions", "id": "s", "attributes": {"betaReviewState": self.review}})
            return {"data": [self.build], "included": inc}
        raise AssertionError(f"unexpected read {path}")

    def call(self, method, path, body=None):
        part, data = path.split("/")[2:], body["data"]
        if self.fail == part[0]:
            raise AscError(f"{method} {path}: 500 bad value {EXTERNAL['contact']['phone']}")
        attrs = data.get("attributes", {}) if isinstance(data, dict) else {}
        if attrs.get("publicLinkEnabled") and self.link_refused:
            err = AscError(f'{method} {path}: 409 {{"detail" : "No approved build"}}')
            err.status = 409
            raise err
        self.writes.append((method, path, body))
        if method == "PATCH":
            {"betaAppLocalizations": self.texts.get(part[1]), "betaBuildLocalizations": self.whats.get(part[1]),
             "betaAppReviewDetails": self.detail, "builds": self.build["attributes"],
             "betaGroups": self.groups.get(part[1], {}).get("attributes")}[part[0]].update(attrs)
            if part[0] == "builds":
                self.external = "READY_FOR_BETA_SUBMISSION"
            if attrs.get("publicLinkEnabled"):
                self.groups[part[1]]["attributes"]["publicLink"] = "https://testflight.apple.com/join/abc"
            return {"data": {"id": part[1]}}
        if part[-2:] == ["relationships", "builds"]:
            self.group_builds[part[1]] += [x["id"] for x in data]
            return {}
        if part[-2:] == ["relationships", "betaTesters"]:
            self.members[part[1]] += [x["id"] for x in data]
            return {}
        if part == ["betaGroups"]:
            return {"data": self.add_group(**attrs)}
        if part == ["betaTesters"]:
            tid = f"t{len(self.testers) + 1}"
            self.testers[tid] = attrs["email"]
            self.members[data["relationships"]["betaGroups"]["data"][0]["id"]].append(tid)
            return {"data": {"id": tid}}
        if part == ["betaAppReviewSubmissions"]:
            self.review, self.external = "WAITING_FOR_REVIEW", "WAITING_FOR_BETA_REVIEW"
            return {"data": {"id": "s"}}
        {"betaAppLocalizations": self.texts, "betaBuildLocalizations": self.whats}[part[0]]["l1"] = dict(attrs)
        return {"data": {"id": "l1"}}

    def kinds(self):
        return [w[1].split("/v1/")[1] for w in self.writes]


def tapped():
    return patch("herald.red.acting", return_value=1)


def changed(**kw):
    p = copy.deepcopy(EXTERNAL)
    p.update(kw)
    return p


class Gate(unittest.TestCase):
    def test_every_type_is_closed_without_a_tap_and_never_deleted(self):
        for kind in ("betaGroups", "betaTesters", "betaAppLocalizations", "betaBuildLocalizations",
                     "betaAppReviewDetails", "betaAppReviewSubmissions", "builds"):
            c = Fake()
            with self.assertRaises(AscError):
                c.write("POST", f"/v1/{kind}", {"data": {}})
            with tapped(), self.assertRaises(AscError):
                c.write("DELETE", f"/v1/{kind}/1", {"data": {}})
            self.assertEqual(c.writes, [])

    def test_showing_and_acting_without_a_tap_write_nothing(self):
        for c, p in ((Fake(False), INTERNAL), (Fake(), EXTERNAL)):
            beta.render(c, p)
            beta.status(c, "com.example.app")
            with self.assertRaises(AscError):
                beta.perform(c, p)
            self.assertEqual(c.writes, [])


class Internal(unittest.TestCase):
    def test_makes_the_group_adds_only_the_holder_and_is_idempotent(self):
        c = Fake(False)
        self.assertEqual(beta.account_holder(c), HOLDER)
        text = beta.render(c, INTERNAL)
        self.assertIn(HOLDER, text)
        self.assertIn("new", text)
        with tapped():
            beta.perform(c, INTERNAL)
            self.assertEqual(c.kinds(), ["betaGroups", "betaTesters"])
            self.assertEqual(c.writes[0][2]["data"]["attributes"],
                             {"name": "Internal", "isInternalGroup": True, "hasAccessToAllBuilds": True})
            self.assertEqual(list(c.testers.values()), [HOLDER])
            beta.perform(c, INTERNAL)
        self.assertEqual(len(c.writes), 2)
        self.assertFalse(beta.pending(c, INTERNAL))
        with self.assertRaises(ValueError):
            beta.render(c, INTERNAL)

    def test_a_known_tester_is_added_not_made_again(self):
        c = Fake()
        c.testers["t9"] = HOLDER
        with tapped():
            beta.perform(c, INTERNAL)
        self.assertEqual(c.writes, [("POST", "/v1/betaGroups/g1/relationships/betaTesters",
                                     {"data": [{"type": "betaTesters", "id": "t9"}]})])

    def test_refuses_strangers_wrong_roles_and_users_without_the_app(self):
        for who in ("nobody@example.com", "help@example.com", "dev@example.com"):
            with self.assertRaises(AscError):
                beta.render(Fake(), {**INTERNAL, "testers": [who]})

    def test_uses_the_group_that_already_gets_every_build(self):
        c = Fake()
        self.assertEqual(beta.internal_group_name(c, "1"), "Internal")
        with self.assertRaises(AscError):
            beta.render(c, {**INTERNAL, "group": "Another"})


class External(unittest.TestCase):
    def test_the_tap_shows_every_field(self):
        text = beta.render(Fake(), EXTERNAL)
        for value in ("Example", "1.0 (75)", EXTERNAL["description"], "beta@example.com", "https://example.com/privacy",
                      "Robin Vale", "+1 555 010 0100", "robin@example.com", "Tap Try the demo.", "Public beta",
                      "up to 200 testers", "Encryption beyond what Apple exempts: no", "Sign-in needed: no"):
            self.assertIn(value, text)
        self.assertIn("Look at the menu", beta.render(Fake(), changed(what_to_test="Look at the menu")))
        c = Fake()
        c.whats["w"] = {"locale": "en-US", "whatsNew": "An older note"}
        self.assertIn("An older note", beta.render(c, EXTERNAL))

    def test_writes_in_order_with_apples_attributes(self):
        c = Fake()
        with tapped():
            summary, ref = beta.perform(c, changed(what_to_test="Look at the menu"))
        self.assertEqual(c.kinds(), ["betaAppLocalizations", "betaAppReviewDetails/1", "betaBuildLocalizations", "betaGroups",
                                     "betaGroups/g2/relationships/builds", "betaAppReviewSubmissions", "betaGroups/g2"])
        self.assertEqual(c.writes[0][2]["data"], {
            "type": "betaAppLocalizations", "relationships": {"app": {"data": {"type": "apps", "id": "1"}}},
            "attributes": {"locale": "en-US", "description": EXTERNAL["description"],
                           "feedbackEmail": "beta@example.com", "privacyPolicyUrl": "https://example.com/privacy"}})
        self.assertEqual(c.writes[1][2]["data"]["attributes"], {
            "contactFirstName": "Robin", "contactLastName": "Vale", "contactPhone": "+1 555 010 0100",
            "contactEmail": "robin@example.com", "demoAccountRequired": False, "notes": "Tap Try the demo."})
        self.assertEqual(c.writes[5][2], {"data": {"type": "betaAppReviewSubmissions", "relationships": {
            "build": {"data": {"type": "builds", "id": "b75"}}}}})
        self.assertEqual(c.writes[6][2]["data"]["attributes"],
                         {"publicLinkEnabled": True, "publicLinkLimitEnabled": True, "publicLinkLimit": 200})
        self.assertIn("https://testflight.apple.com/join/abc", summary + ref)
        self.assertNotIn("555", summary + ref)

    def test_a_rerun_writes_nothing(self):
        c = Fake()
        with tapped():
            beta.perform(c, EXTERNAL)
            n = len(c.writes)
            beta.perform(c, EXTERNAL)
        self.assertEqual(len(c.writes), n)
        self.assertFalse(beta.pending(c, EXTERNAL))

    def test_link_refused_before_approval_goes_on_with_a_rerun(self):
        c = Fake()
        c.link_refused = True
        with tapped():
            summary, _ = beta.perform(c, EXTERNAL)
        self.assertIn("run this again", summary)
        self.assertIn("No approved build", summary)
        self.assertIn("public link off", "\n".join(beta.status(c, "com.example.app")))
        c.review, c.external, c.link_refused, c.writes = "APPROVED", "BETA_APPROVED", False, []
        self.assertIn("turn on its public link?", beta.render(c, EXTERNAL).splitlines()[0])
        with tapped():
            beta.perform(c, EXTERNAL)
        self.assertEqual(c.kinds(), ["betaGroups/g2"])
        self.assertIn("https://testflight.apple.com/join/abc (limit 200)", "\n".join(beta.status(c, "com.example.app")))

    def test_link_refused_after_approval_is_an_error(self):
        c = Fake()
        c.link_refused, c.review, c.external = True, "APPROVED", "BETA_APPROVED"
        with tapped(), self.assertRaises(AscError):
            beta.perform(c, EXTERNAL)

    def test_a_failure_midway_is_finished_by_a_rerun_and_hides_the_contact(self):
        c = Fake()
        c.fail = "betaAppReviewSubmissions"
        with tapped():
            with self.assertRaises(AscError) as caught:
                beta.perform(c, EXTERNAL)
            self.assertIn("already done: beta description", str(caught.exception))
            self.assertNotIn("555", str(caught.exception))
            c.fail, c.writes = None, []
            beta.perform(c, EXTERNAL)
        self.assertEqual(c.kinds(), ["betaAppReviewSubmissions", "betaGroups/g2"])

    def test_encryption_is_answered_only_when_missing(self):
        c = Fake()
        c.build["attributes"]["usesNonExemptEncryption"], c.external = None, "MISSING_EXPORT_COMPLIANCE"
        with tapped():
            beta.perform(c, EXTERNAL)
        self.assertIn(("PATCH", "/v1/builds/b75", {"data": {"type": "builds", "id": "b75", "attributes": {
            "usesNonExemptEncryption": False}}}), c.writes)
        c = Fake()
        c.build["attributes"]["usesNonExemptEncryption"] = True
        with self.assertRaises(AscError):
            beta.render(c, EXTERNAL)

    def refused(self, c, p=EXTERNAL, why=""):
        for act in (beta.render, beta.perform):
            with tapped(), self.assertRaisesRegex((AscError, ValueError), why):
                act(c, p)
        self.assertEqual(c.writes, [])

    def test_refuses_a_build_still_processing_or_not_listed(self):
        c = Fake()
        c.build["attributes"]["processingState"] = "PROCESSING"
        self.refused(c, why="still processing")
        self.assertIn("Processing: processing", beta.status(c, "com.example.app"))
        self.refused(Fake(), changed(build=76), "does not list")

    def test_refuses_a_build_that_changed_after_the_tap(self):
        c = Fake()
        beta.render(c, EXTERNAL)
        c.build["id"] = "another"
        self.refused(c, why="not the build")

    def test_refuses_expired_internal_only_and_rejected_builds(self):
        for key, value in (("expired", True), ("buildAudienceType", "INTERNAL_ONLY"), ("processingState", "INVALID")):
            c = Fake()
            c.build["attributes"][key] = value
            self.refused(c)
        c = Fake()
        c.review = "REJECTED"
        self.refused(c, why="rejected")

    def test_refuses_what_apple_would(self):
        self.refused(Fake(internal=False), why="internal group before")
        c = Fake()
        c.other_in_review = True
        self.refused(c, why="one at a time")
        c = Fake()
        c.texts["fr"] = {"locale": "fr-FR", "description": None}
        self.refused(c, why="fr-FR")

    def test_refuses_a_stored_demo_account_the_tap_would_not_show(self):
        c = Fake()
        c.detail["demoAccountName"] = "demo"
        self.refused(c, why="demo account")

    def test_refuses_blanks_bad_values_and_a_tap_that_would_be_cut(self):
        contact = EXTERNAL["contact"]
        for p in (changed(contact={**contact, "phone": "<FILL IN: phone>"}), changed(feedback_email="<FILL IN>"),
                  changed(contact={**contact, "phone": "555 0100"}), changed(privacy_url="http://example.com"),
                  changed(description="a ``` b"), changed(notes="hidden \u202e text"), changed(tester_limit=0),
                  changed(tester_limit=True), changed(public_link=False), changed(uses_non_exempt_encryption=True),
                  changed(extra=1), changed(op="other")):
            self.refused(Fake(), p)
        with self.assertRaisesRegex(ValueError, "cut off"):
            beta.render(Fake(), changed(description="x" * 3400))


if __name__ == "__main__":
    unittest.main()
