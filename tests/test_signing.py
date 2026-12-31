import datetime as dt
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from ios_asc import signing, testflight

CERT = b"certificate bytes"
SHA = __import__("hashlib").sha1(CERT).hexdigest().upper()
LATER = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(days=200)


def profile(**ent):
    return {"Entitlements": ent, "DeveloperCertificates": [CERT], "ExpirationDate": LATER,
            "ProvisionedDevices": ["A"]}


class Needs(unittest.TestCase):
    def test_capabilities_and_portal_identifiers(self):
        caps, named = signing.needs({"com.apple.security.application-groups": ["group.x"],
                                     "com.apple.developer.associated-domains": ["applinks:x.com"],
                                     "keychain-access-groups": ["T.shared"]})
        self.assertEqual(caps, {"APP_GROUPS", "ASSOCIATED_DOMAINS"})
        self.assertEqual(named, {"com.apple.security.application-groups": {"group.x"}})

    def test_no_entitlements_need_nothing(self):
        self.assertEqual(signing.needs({}), (set(), {}))


class Covers(unittest.TestCase):
    want = {"com.apple.security.application-groups": ["group.x"],
            "com.apple.developer.associated-domains": ["applinks:x.com"], "keychain-access-groups": ["T.a"]}

    def test_a_matching_profile_covers(self):
        p = profile(**{"com.apple.security.application-groups": ["group.x"],
                       "com.apple.developer.associated-domains": "*"})
        self.assertEqual(signing.covers(p, self.want, {SHA}), [])

    def test_the_wildcard_team_profile_does_not(self):
        why = signing.covers(profile(), self.want, {SHA})
        self.assertIn("no com.apple.security.application-groups", why)
        self.assertIn("no com.apple.developer.associated-domains", why)

    def test_a_missing_group_is_named(self):
        p = profile(**{"com.apple.security.application-groups": [],
                       "com.apple.developer.associated-domains": "*"})
        self.assertEqual(signing.covers(p, self.want, {SHA}), ["no App Groups entry group.x"])

    def test_another_certificate_or_expiry_or_new_device_means_remake(self):
        p = profile(**{"com.apple.security.application-groups": ["group.x"],
                       "com.apple.developer.associated-domains": "*"})
        self.assertEqual(signing.covers(p, self.want, {"OTHER"}), ["not signed for this Mac's certificate"])
        p["ExpirationDate"] = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(days=3)
        self.assertIn("expires soon", signing.covers(p, self.want, {SHA}))
        p["ExpirationDate"] = LATER
        self.assertEqual(signing.covers(p, self.want, {SHA}, {"A", "B"}), ["1 new device"])


class Payload(unittest.TestCase):
    ok = {"repo": "/r", "commit": "a" * 40, "project": "ios/App.xcodeproj", "scheme": "App",
          "bundle_id": "com.example.app", "version": "1.3", "build": 33}

    def test_a_good_payload_passes(self):
        testflight._check(dict(self.ok, settings={"APP_URL": "https://x"}, forbid=["DEBUG"]))

    def test_bad_payloads_are_refused(self):
        for bad in ({"commit": "abc"}, {"build": 0}, {"build": "33"}, {"version": "1.3 beta"},
                    {"project": "../other.xcodeproj"}, {"settings": {"lower": "x"}},
                    {"settings": {"OK": "two\nlines"}}, {"surprise": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                testflight._check(dict(self.ok, **bad))
        with self.assertRaises(ValueError):
            testflight._check({k: v for k, v in self.ok.items() if k != "scheme"})


class Kinds(unittest.TestCase):
    def test_testflight_is_a_red_kind(self):
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
        import red
        self.assertIn("ios.testflight", red.KINDS)


if __name__ == "__main__":
    unittest.main()
