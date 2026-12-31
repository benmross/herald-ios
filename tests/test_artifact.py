import copy
import io
import pathlib
import stat
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from ios_asc import artifact, testflight
from ios_asc.client import AscError


class Prepared(unittest.TestCase):
    payload = {"repo": "/r", "commit": "a" * 40, "project": "App.xcodeproj", "scheme": "App",
               "bundle_id": "com.example.app", "version": "1.3", "build": 37,
               "prepared": {"ipa": "/tmp/herald-testflight/com.example.app/out/App.ipa", "sha256": "a" * 64}}
    facts = {"bundle": ["com.example.app"], "version": ["1.3"], "build": ["37"],
             "signer": ["Apple Distribution: Example"], "encryption": ["false"],
             "extension": ["Widget.appex:1.3:37"]}

    def test_hash_and_path_are_required(self):
        testflight._check(self.payload)
        for bad in ({"sha256": "short"}, {"sha256": "A" * 64}, {"ipa": "/tmp/Other.ipa"},
                    {"ipa": "/tmp/herald-testflight/other.app/out/App.ipa"}, {"ipa": None},
                    {"ipa": "/tmp/herald-testflight/com.example.app/out/../App.ipa"}, {"extra": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                testflight._check(dict(self.payload, prepared=dict(self.payload["prepared"], **bad)))

    def test_existing_checks_apply_to_prepared_artifacts(self):
        testflight.verify_facts(self.payload, self.facts, "log")
        for key, value in (("bundle", ["other"]), ("build", ["36"]), ("version", ["1.2"]),
                           ("extension", ["Widget.appex:1.3:36"]), ("signer", ["Apple Development"]),
                           ("encryption", ["missing"]), ("debuggable", ["yes"]), ("forbidden", ["DEBUG"])):
            with self.subTest(key=key), self.assertRaises(AscError):
                testflight.verify_facts(self.payload, dict(self.facts, **{key: value}), "log")

    def test_changed_bytes_fail_before_signature_commands(self):
        with tempfile.NamedTemporaryFile() as f, patch.object(artifact, "run") as run:
            f.write(b"changed since approval")
            f.flush()
            with self.assertRaisesRegex(ValueError, "SHA256 changed"):
                artifact.verify(dict(self.payload["prepared"], ipa=f.name))
            run.assert_not_called()

    def test_upload_uses_verifier_and_never_rebuilds(self):
        client = Mock(key_id="test", issuer="test")
        step = Mock(return_value="UPLOAD SUCCEEDED\nDelivery UUID: a-b-c")
        ready = ({"attributes": {"name": "Example"}}, "mac", self.payload["prepared"]["ipa"], self.facts, "log", step)
        with patch.object(testflight, "prepared", return_value=ready) as verify, \
                patch("herald.red.acting", return_value=7), patch.object(testflight, "build") as build, \
                patch.object(testflight, "_ensure_upload_key"), patch.object(testflight.signing, "ssh"):
            summary, delivery = testflight.perform(client, copy.deepcopy(self.payload))
        verify.assert_called_once_with(client, self.payload)
        build.assert_not_called()
        self.assertIn(self.payload["prepared"]["ipa"], step.call_args.args[1][-1])
        self.assertIn("1.3 (37)", summary)
        self.assertEqual(delivery, "delivery a-b-c")


class Archive(unittest.TestCase):
    def test_traversal_absolute_and_symlink_paths_are_rejected(self):
        for name, mode in (("../outside", 0), ("/outside", 0), ("Payload/link", stat.S_IFLNK | 0o777)):
            with self.subTest(name=name):
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w") as z:
                    entry = zipfile.ZipInfo(name)
                    entry.external_attr = mode << 16
                    z.writestr(entry, "target")
                with zipfile.ZipFile(buf) as z, self.assertRaises(ValueError):
                    artifact.safe_archive(z)


if __name__ == "__main__":
    unittest.main()
