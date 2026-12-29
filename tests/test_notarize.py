import pathlib
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from ios_asc import notarize, signing
from ios_asc.client import AscError

GOOD = {"dir": "Developer/App", "app": "dist/My App.app", "cdhash": "a" * 40, "script": "scripts/release.sh", "sha256": "b" * 64, "host": "mac"}
SAID = ("CDHash=" + "a" * 40 + "\nAuthority=Developer ID Application: Someone (TEAM)\nAuthority=Developer ID Certification Authority\n"
        "CFBundleIdentifier=com.example.app\nCFBundleShortVersionString=1.0\nCFBundleVersion=7\nsha256=" + "b" * 64 + "\n")
CLIENT = types.SimpleNamespace(key_id="KEYID", issuer="ISSUER", key="k")


class Notarize(unittest.TestCase):
    def test_the_tap_shows_the_app_and_no_key(self):
        with mock.patch.object(signing, "ssh", return_value=SAID):
            text = notarize.render(CLIENT, GOOD)
        self.assertIn("My App.app 1.0 (7)", text)
        self.assertIn("a" * 40, text)
        self.assertNotIn("KEYID", text)

    def test_paths_and_hashes_are_checked(self):
        for bad in ({"dir": "../x"}, {"dir": "/etc"}, {"app": "x.txt"}, {"script": "a.sh; rm"}, {"script": "a/../b"}, {"cdhash": "z"}, {"extra": "1"}):
            with self.assertRaises(ValueError, msg=bad):
                notarize.render(CLIENT, {**GOOD, **bad})

    def test_a_different_app_or_script_is_refused_after_the_tap(self):
        for old, new in (("a" * 40, "c" * 40), ("b" * 64, "d" * 64), ("Developer ID Application", "Apple Development")):
            with mock.patch.object(signing, "ssh", return_value=SAID.replace(old, new)) as ssh, self.assertRaises(ValueError):
                notarize.perform(CLIENT, GOOD)
            self.assertEqual(ssh.call_count, 1, "nothing ran")

    def test_an_error_does_not_carry_the_ids(self):
        def ssh(host, script, **kw):
            if "NOTARY_KEY" in script:
                raise signing.SigningError("failed with KEYID and ISSUER")
            return "yes" if "private_keys" in script else SAID
        with mock.patch.object(signing, "ssh", side_effect=ssh), self.assertRaises(AscError) as caught:
            notarize.perform(CLIENT, GOOD)
        self.assertNotRegex(str(caught.exception), "KEYID|ISSUER")


if __name__ == "__main__":
    unittest.main()
