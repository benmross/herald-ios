"""An upload without a tap: every condition failing alone leads to one, and no payload gets round that."""
import copy
import pathlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from herald import config, db
from ios_asc import notap, testflight
from ios_asc.client import AscError, Client

APP, SHA = "com.example.app", "b" * 64
FACTS = {"bundle": [APP], "extension": []}
INTERNAL = {"id": "g1", "attributes": {"name": "Team", "isInternalGroup": True, "hasAccessToAllBuilds": True}}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.com",
                           "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, check=True).stdout.strip()


def make_origin(path):
    git(path.parent, "init", "-q", str(path))
    git(path, "config", "receive.denyCurrentBranch", "ignore")


class Fake(Client):
    """App Store Connect with one app. `assigned` is what the build is already given to."""

    def __init__(self, groups=(INTERNAL,), assigned=False):
        self.key_id, self.issuer, self.key = "KEY", "ISSUER", "k"
        self.groups, self.assigned, self.wrote = list(groups), assigned, []

    def get(self, path):
        if path.startswith("/v1/apps?"):
            return {"data": [{"id": "1", "attributes": {"name": "Example"}}]}
        if "/betaGroups" in path:
            return {"data": copy.deepcopy(self.groups)}
        if "filter[betaGroups]" in path:
            return {"data": [{"id": "b"}] if self.assigned else []}
        if path.startswith("/v1/builds?"):
            return {"data": []}
        raise AssertionError(path)

    def call(self, method, path, body=None):
        self.wrote.append((method, path))
        return {}


class NoTap(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.origin, self.repo = self.tmp / "origin.git", self.tmp / "app"
        make_origin(self.origin)
        git(self.tmp, "init", "-q", "-b", "main", str(self.repo))
        self.commit_file("Sources/A.swift", "let a = 1\n")
        git(self.repo, "remote", "add", "origin", str(self.origin))
        git(self.repo, "push", "-q", "origin", "main")
        self.passed = self.tmp / "passed"
        self.passed.touch()
        self.entry = {"gate": f"test -e '{self.passed}'", "origin": str(self.origin)}
        self.allow = {APP: self.entry}
        self.payload = {"repo": str(self.repo), "commit": git(self.repo, "rev-parse", "HEAD"), "project": "App.xcodeproj",
                        "scheme": "App", "bundle_id": APP, "version": "1.4", "build": 54,
                        "prepared": {"ipa": f"/tmp/herald-testflight/{APP}/out/App.ipa", "sha256": SHA}}
        self.record = {"sha256": SHA, "payload": testflight._bare(self.payload), "branch": "main", "targets": [],
                       "source": {"extra": [], "missing": []}}
        self.step = Mock(return_value="UPLOAD SUCCEEDED\nDelivery UUID: a-b-c")
        self.verify = Mock(side_effect=lambda c, p: ({"id": "1", "attributes": {"name": "Example"}}, "mac",
                                                     p["prepared"]["ipa"], FACTS, "log", self.step))
        patches = self.enterContext(ExitStack())
        for target, name, value in ((testflight, "RUN", self.tmp / "run"), (testflight, "prepared", self.verify),
                                    (testflight, "_ensure_upload_key", Mock()), (notap, "allowed", lambda: self.allow),
                                    (config, "DB_PATH", self.tmp / "facts.db")):
            patches.enter_context(patch.object(target, name, value))
        self.keep_record()

    def commit_file(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "Change " + name)

    def keep_record(self, **changes):
        testflight._save(testflight.RUN / f"{SHA}.built.json", dict(self.record, **changes))

    def rows(self):
        with db.session() as con:
            return [dict(r) for r in con.execute("SELECT * FROM actions")]

    def needs_tap(self, reason, client=None, payload=None):
        """Nothing is uploaded, this is the only reason given, and the tap says it."""
        client, payload = client or Fake(), payload or self.payload
        with self.assertRaises(notap.NeedsTap) as caught:
            testflight.perform(client, payload)
        self.assertEqual(len(caught.exception.reasons), 1, caught.exception.reasons)
        self.assertRegex(caught.exception.reasons[0], reason)
        self.step.assert_not_called()
        self.assertEqual(self.rows(), [])
        self.assertEqual(client.wrote, [])
        return caught.exception.reasons[0]

    def tap_says(self, reason, client=None):
        self.assertIn("Why you are asked: " + reason, testflight.render(client or Fake(), self.payload))

    # -- all conditions hold ------------------------------------------------------
    def test_uploads_and_logs_it_as_amber(self):
        summary, ref = testflight.perform(Fake(), self.payload)
        self.assertIn("Uploaded Example 1.4 (54)", summary)
        self.assertEqual(ref, "delivery a-b-c")
        self.step.assert_called_once()
        command = self.step.call_args.args[1][-1]
        self.assertLess(command.index(SHA), command.index("altool"))
        [row] = self.rows()
        self.assertEqual((row["tier"], row["kind"], row["target"], row["approval_id"]), ("amber", "ios.testflight", APP, None))
        for part in ("Uploaded Example 1.4 (54)", self.payload["commit"][:7], "test gate passed", "exit 0"):
            self.assertIn(part, row["summary"])
        self.assertIn(self.payload["commit"], row["ref"])

    def test_a_commit_that_is_no_longer_the_tip_is_still_pushed(self):
        first = self.payload["commit"]
        self.commit_file("Sources/B.swift", "let b = 2\n")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "checkout", "-q", first)
        testflight.perform(Fake(), self.payload)
        self.step.assert_called_once()

    def test_an_external_group_without_this_build_does_not_matter(self):
        quiet = {"id": "g2", "attributes": {"name": "Public", "isInternalGroup": False, "hasAccessToAllBuilds": None}}
        testflight.perform(Fake([INTERNAL, quiet]), self.payload)
        self.step.assert_called_once()

    def test_an_upload_that_is_cut_off_is_in_the_log(self):
        self.step.side_effect = AscError("connection lost")
        with self.assertRaisesRegex(AscError, "connection lost"):
            testflight.perform(Fake(), self.payload)
        [row] = self.rows()
        self.assertEqual(row["tier"], "amber")
        self.assertIn("could not confirm", row["summary"])

    def test_a_log_that_fails_afterwards_does_not_look_like_a_failed_upload(self):
        with patch.object(notap, "log_end", side_effect=RuntimeError("locked")):
            summary, _ = testflight.perform(Fake(), self.payload)
        self.assertIn("still says Uploading", summary)
        self.assertIn("Uploading Example 1.4 (54)", self.rows()[0]["summary"])

    def test_nothing_is_uploaded_when_it_cannot_be_logged(self):
        with patch.object(db, "record_action", side_effect=RuntimeError("no database")), self.assertRaises(RuntimeError):
            testflight.perform(Fake(), self.payload)
        self.step.assert_not_called()

    def test_review_testers_and_groups_stay_closed_during_it(self):
        client = Fake()

        def during(name, command):
            for kind in ("reviewSubmissions", "reviewSubmissionItems", "betaGroups", "betaTesters",
                         "betaAppReviewSubmissions", "builds"):
                with self.subTest(kind=kind), self.assertRaises(AscError):
                    client.write("POST", f"/v1/{kind}", {})
            return "UPLOAD SUCCEEDED"

        self.step.side_effect = during
        testflight.perform(client, self.payload)
        self.assertEqual(client.wrote, [])

    def test_with_an_approval_nothing_here_is_asked_and_no_amber_row_is_written(self):
        self.allow = {}
        with patch("herald.red.acting", return_value=7), patch.object(notap, "refusals") as refusals:
            testflight.perform(Fake(), self.payload)
        refusals.assert_not_called()
        self.assertEqual(self.rows(), [])

    # -- each one failing alone ---------------------------------------------------
    def test_an_app_the_owner_did_not_list(self):
        self.allow = {"com.example.other": self.entry}
        self.needs_tap("is not in ios.testflight_no_tap")
        self.tap_says("com.example.app is not in")

    def test_an_entry_that_is_not_complete(self):
        for bad in (True, "tools/gate.sh", {}, {"gate": "true"}, {"origin": str(self.origin)}, dict(self.entry, gate=" "),
                    dict(self.entry, origin="--upload-pack=x"), dict(self.entry, settings="ALL"), dict(self.entry, other=1)):
            with self.subTest(bad=bad):
                self.allow = {APP: bad}
                self.needs_tap("needs gate and origin")

    def test_a_dirty_checkout(self):
        (self.repo / "Sources/A.swift").write_text("let a = 2\n")
        self.needs_tap("uncommitted or untracked")
        self.tap_says("the checkout has uncommitted")

    def test_an_untracked_file(self):
        (self.repo / "Sources/New.swift").write_text("let n = 1\n")
        self.needs_tap("uncommitted or untracked")

    def test_a_change_hidden_from_git_status(self):
        git(self.repo, "update-index", "--assume-unchanged", "Sources/A.swift")
        (self.repo / "Sources/A.swift").write_text("let a = 2\n")
        self.needs_tap("hides changes")

    def test_a_checkout_that_moved_on(self):
        self.commit_file("Sources/B.swift", "let b = 2\n")
        self.needs_tap("the checkout is at")
        self.tap_says("the checkout is at")

    def test_a_commit_that_is_not_pushed(self):
        self.commit_file("Sources/B.swift", "let b = 2\n")
        self.payload["commit"] = git(self.repo, "rev-parse", "HEAD")
        # What the checkout itself believes about its origin doesn't count.
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.keep_record(payload=testflight._bare(self.payload))
        self.needs_tap("is not pushed to its origin")
        self.tap_says(self.payload["commit"][:7] + " is not pushed")

    def test_an_origin_that_does_not_answer(self):
        self.entry["origin"] = str(self.tmp / "gone.git")
        self.needs_tap("origin could not be read")

    def test_a_gate_that_fails(self):
        self.passed.unlink()
        self.needs_tap(r"gate did not pass \(exit 1")
        self.tap_says("the test gate did not pass (exit 1)")

    def test_a_gate_that_does_not_run(self):
        self.entry["gate"] = "tools/no-such-gate.sh --check"
        self.needs_tap(r"gate did not pass \(exit 127")

    def test_a_gate_that_never_ends(self):
        self.entry["gate"] = "sleep 20"
        with patch.object(notap, "GATE_TIMEOUT", 0.2):
            self.needs_tap("gate did not run")

    def test_a_gate_that_changes_the_checkout(self):
        self.entry["gate"] = "echo x > Sources/A.swift"
        self.needs_tap("uncommitted or untracked")

    def test_an_app_that_fails_its_checks(self):
        self.verify.side_effect = AscError("not uploaded: signed by Apple Development (log /x/y.log)")
        reason = self.needs_tap("did not pass its checks: not uploaded: signed by Apple Development")
        self.assertNotIn("/x/y", reason)
        self.tap_says("the built app did not pass its checks")

    def test_an_external_group_that_gets_every_build(self):
        for internal in (False, None):
            with self.subTest(internal=internal):
                group = {"id": "g2", "attributes": {"name": "Public", "isInternalGroup": internal, "hasAccessToAllBuilds": True}}
                self.needs_tap("external group gets every build: Public", Fake([INTERNAL, group]))

    def test_an_external_group_that_has_this_build(self):
        group = {"id": "g2", "attributes": {"name": "Public", "isInternalGroup": False, "hasAccessToAllBuilds": False}}
        self.needs_tap("assigned to an external group", Fake([group], assigned=True))

    def test_groups_that_cannot_be_read(self):
        client = Fake()
        with patch.object(notap.beta, "_groups", side_effect=TimeoutError):
            self.needs_tap(r"TestFlight groups could not be checked \(TimeoutError\)", client)

    def test_a_build_setting_or_marker_the_entry_does_not_cover(self):
        self.payload["settings"] = {"OTHER_SWIFT_FLAGS": "-DDEBUG"}
        self.keep_record(payload=testflight._bare(self.payload))
        self.needs_tap("OTHER_SWIFT_FLAGS")
        self.entry["settings"] = ["OTHER_SWIFT_FLAGS"]
        self.entry["forbid"] = ["DEBUG_MENU"]
        self.needs_tap("wasn't searched for 'DEBUG_MENU'")

    def test_sources_that_were_not_the_commit(self):
        for key, says in (("extra", "that aren't in the commit: Sources/Old.swift"), ("missing", "less than the commit has")):
            with self.subTest(key=key):
                self.keep_record(source=dict(self.record["source"], **{key: ["Sources/Old.swift"]}))
                self.needs_tap(says)

    # -- crafted payloads ---------------------------------------------------------
    def test_bytes_nobody_recorded_or_recorded_for_something_else(self):
        (testflight.RUN / f"{SHA}.built.json").unlink()
        self.needs_tap("no record that these bytes")
        for changed in ({"commit": "c" * 40}, {"build": 53}, {"scheme": "Debug"}, {"settings": {"A": "1"}}):
            with self.subTest(changed=changed):
                self.keep_record(payload=dict(testflight._bare(self.payload), **changed))
                self.needs_tap("no record that these bytes")

    def test_another_repository_with_a_gate_of_its_own(self):
        """A repository made for the purpose: its own origin, everything pushed there, a gate that always passes."""
        other, its_origin = self.tmp / "other", self.tmp / "other.git"
        make_origin(its_origin)
        git(self.tmp, "init", "-q", "-b", "main", str(other))
        self.repo = other
        self.commit_file("tools/gate.sh", "exit 0\n")
        git(other, "remote", "add", "origin", str(its_origin))
        git(other, "push", "-q", "origin", "main")
        self.entry["gate"] = "bash tools/gate.sh --check"
        self.payload.update(repo=str(other), commit=git(other, "rev-parse", "HEAD"))
        self.keep_record(payload=testflight._bare(self.payload))
        self.needs_tap("is not pushed to its origin")

    def test_a_payload_cannot_say_it_is_allowed(self):
        for extra in ({"no_tap": True}, {"gate": "true"}, {"permit": 1}, {"approval_id": 7}, {"acting": 7}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                testflight.perform(Fake(), dict(self.payload, **extra))
        self.step.assert_not_called()

    def test_an_unbuilt_payload_is_not_built_or_uploaded(self):
        payload = testflight._bare(self.payload)
        with patch.object(testflight, "build") as build, self.assertRaises(notap.NeedsTap):
            testflight.perform(Fake(), payload)
        build.assert_not_called()
        self.step.assert_not_called()

    def test_a_build_machine_the_owner_did_not_name(self):
        with patch.object(testflight, "setting", side_effect=lambda k: {"ios.build_host": "mac"}.get(k)):
            self.assertEqual(testflight._build_host({}), "mac")
            with self.assertRaisesRegex(AscError, "host must be"):
                testflight._build_host({"host": "elsewhere"})

    def test_folders_the_sync_must_not_empty(self):
        testflight._check(dict(self.payload, remote_dir="Developer/app-release"))
        for bad in (".", "Developer", "/etc/x", "~/x", "Developer/..", "Developer/", "./x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                testflight._check(dict(self.payload, remote_dir=bad))

    def test_a_private_session_uploads_nothing(self):
        with patch("herald.private.active", return_value=True), self.assertRaises(RuntimeError):
            testflight.perform(Fake(), self.payload)
        self.step.assert_not_called()


class Setting(unittest.TestCase):
    def test_it_is_read_from_disk_at_the_time_and_anything_but_a_map_is_nothing(self):
        for value, want in ((None, {}), (True, {}), ([APP], {}), ({APP: {}}, {APP: {}})):
            with self.subTest(value=value), patch.object(config, "reload") as fresh, patch.object(config, "get", return_value=value):
                self.assertEqual(notap.allowed(), want)
                fresh.assert_called_once()


if __name__ == "__main__":
    unittest.main()
