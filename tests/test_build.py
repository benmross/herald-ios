"""Building before asking, the check that the Mac compiled the commit, and the waits after an upload."""
import base64
import contextlib
import io
import json
import pathlib
import plistlib
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from ios_asc import notap, source, testflight, watch
from ios_asc.client import AscError

APP, SHA = "com.example.app", "b" * 64
REAL = subprocess.run


def git(repo, *args):
    return REAL(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.com",
                 "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, check=True).stdout.strip()


class Repo(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo, self.mac = self.tmp / "app", self.tmp / "mac"
        for name in ("ios/App.xcodeproj/project.pbxproj", "ios/Sources/A.swift", "web/index.html"):
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
        (self.repo / "ios/Link.swift").symlink_to("Sources/A.swift")
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "First")
        self.commit = git(self.repo, "rev-parse", "HEAD")
        REAL(["cp", "-a", str(self.repo), str(self.mac)], check=True)

    def compare(self):
        return source.compare(str(self.repo), self.commit, source.listing(str(self.mac)), "ios")


class Sources(Repo):
    def test_a_true_copy_has_no_differences(self):
        self.assertEqual(self.compare(), {"changed": [], "missing": [], "extra": []})

    def test_a_stale_file_of_the_same_size_and_time_is_found(self):
        stale = self.mac / "ios/Sources/A.swift"
        stale.write_text("ios/Sources/B.swift")
        self.assertEqual(self.compare()["changed"], ["ios/Sources/A.swift"])

    def test_missing_counts_only_in_the_apps_folder(self):
        (self.mac / "web/index.html").unlink()
        self.assertEqual(self.compare()["missing"], [])
        (self.mac / "ios/Sources/A.swift").unlink()
        self.assertEqual(self.compare()["missing"], ["ios/Sources/A.swift"])

    def test_extra_files_except_what_xcode_writes(self):
        for name in ("ios/Sources/Old.swift", "ios/App.xcodeproj/project.xcworkspace/x", "ios/.swiftpm/y", "ios/xcuserdata/z"):
            (self.mac / name).parent.mkdir(parents=True, exist_ok=True)
            (self.mac / name).write_text("x")
        self.assertEqual(self.compare()["extra"], ["ios/Sources/Old.swift"])

    def test_a_folder_the_mac_spells_differently_is_still_compared(self):
        (self.mac / "ios/Sources").rename(self.mac / "ios/sources")
        self.assertEqual(self.compare(), {"changed": [], "missing": [], "extra": []})
        (self.mac / "ios/sources/A.swift").write_text("old")
        self.assertEqual(self.compare()["changed"], ["ios/Sources/A.swift"])

    def test_files_git_stores_differently_are_compared_with_the_checkout(self):
        (self.repo / ".gitattributes").write_text("*.txt text eol=crlf\n")
        (self.repo / "ios/note.txt").write_bytes(b"a\r\nb\r\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "Second")
        self.commit = git(self.repo, "rev-parse", "HEAD")
        for name in (".gitattributes", "ios/note.txt"):
            (self.mac / name).write_bytes((self.repo / name).read_bytes())
        self.assertEqual(self.compare()["changed"], [])
        (self.mac / "ios/note.txt").write_bytes(b"a\r\nc\r\n")
        self.assertEqual(self.compare()["changed"], ["ios/note.txt"])


class Build(Repo):
    def setUp(self):
        super().setUp()
        self.info = {"CFBundleIdentifier": APP, "Links": {"Shortcut": "https://example.com/s/1"}}
        self.commands, self.after = [], lambda: None
        self.payload = {"repo": str(self.repo), "commit": self.commit, "project": "ios/App.xcodeproj", "scheme": "App",
                        "bundle_id": APP, "version": "1.4", "build": 54}
        client = Mock()
        client.app.return_value = {"id": "1", "attributes": {"name": "Example"}}
        client.get.return_value = {"data": []}
        self.client = client
        for p in (patch.object(testflight, "RUN", self.tmp / "run"), patch.object(testflight, "LOGS", self.tmp / "logs"),
                  patch.object(testflight, "setting", return_value="mac"), patch.object(testflight.signing, "ssh", return_value="/Users/x\n"),
                  patch.object(testflight.signing, "ensure", return_value={"report": [], "xcconfig": "x", "export_plist": "e",
                                                                          "targets": [{"bundle_id": APP, "entitlements": {}, "team": "T"}]}),
                  patch.object(subprocess, "run", self.run_command)):
            self.enterContext(p)

    def run_command(self, cmd, **kw):
        if cmd[0] == "git":
            return REAL(cmd, **kw)
        self.commands.append(cmd)
        out = ""
        if cmd[0] == "ssh" and "python3" in cmd[-1]:
            out = REAL([sys.executable, "-I", "-", str(self.mac)], input=kw["input"], capture_output=True, text=True, check=True).stdout
        elif cmd[0] == "ssh":
            info = base64.b64encode(plistlib.dumps(self.info)).decode()
            out = (f"bundle={APP}\nversion=1.4\nbuild=54\nsigner=Apple Distribution: Example\nencryption=false\ninfo={info}\n"
                   f"ipa=/tmp/herald-testflight/{APP}/out/App.ipa\nsha256={SHA}\n")
            self.after()
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def test_it_keeps_the_payload_and_what_was_built_from_what(self):
        p, file = testflight.prepare(self.client, self.payload)
        self.assertEqual(json.loads(file.read_text()), p)
        self.assertEqual(p["prepared"], {"ipa": f"/tmp/herald-testflight/{APP}/out/App.ipa", "sha256": SHA})
        r = testflight.record(p)
        self.assertEqual((r["branch"], r["source"]), ("main", {"extra": [], "missing": []}))
        self.assertIsNone(testflight.record(dict(p, build=55)))
        self.assertFalse(any("altool" in c[-1] for c in self.commands))
        self.client.write.assert_not_called()

    def test_the_sync_goes_by_checksum(self):
        testflight.prepare(self.client, self.payload)
        self.assertIn("--checksum", next(c for c in self.commands if c[0] == "rsync"))

    def test_a_stale_file_stops_it_before_the_archive(self):
        (self.mac / "ios/Sources/A.swift").write_text("old")
        with self.assertRaisesRegex(AscError, "after the sync, the build Mac's copy was not .*A.swift"):
            testflight.prepare(self.client, self.payload)
        self.assertFalse(any("bash" in c for c in self.commands))
        self.assertFalse((self.tmp / "run").exists())

    def test_sources_replaced_during_the_archive_leave_no_record(self):
        self.after = lambda: (self.mac / "ios/Sources/A.swift").write_text("someone else's")
        with self.assertRaisesRegex(AscError, "after the archive"):
            testflight.prepare(self.client, self.payload)
        self.assertFalse((self.tmp / "run").exists())

    def test_a_pending_tap_survives_new_commits_in_the_checkout(self):
        p, _ = testflight.prepare(self.client, self.payload)
        (self.repo / "ios/Sources/A.swift").write_text("next")
        git(self.repo, "commit", "-qam", "Second")
        with patch.object(notap, "allowed", return_value={}):
            text = testflight.render(self.client, p)
        self.assertIn(f"main at {self.commit[:7]}: First", text)
        self.assertNotIn("Why you are asked", text)

    def test_addresses_must_be_in_the_app_and_answer(self):
        p, _ = testflight.prepare(self.client, self.payload)
        with patch.object(testflight.urllib.request, "urlopen") as web:
            self.assertEqual(testflight.check_urls(p, ["https://example.com/s/1"]), [])
            [problem] = testflight.check_urls(p, ["https://example.com/s/2"])
            self.assertIn("Info.plist does not have", problem)
            web.side_effect = OSError("HTTP Error 404")
            [problem] = testflight.check_urls(p, ["https://example.com/s/1"])
            self.assertIn("does not answer", problem)


class Waits(unittest.TestCase):
    def test_every_change_is_said_once_and_failed_looks_are_tried_again(self):
        answers = iter(["WAITING_FOR_REVIEW", OSError(), "WAITING_FOR_REVIEW", "IN_REVIEW", "REJECTED"])
        said = []

        def look():
            x = next(answers)
            if isinstance(x, Exception):
                raise x
            return x

        with patch.object(watch.time, "sleep"):
            self.assertEqual(watch.follow(look, lambda s: s in watch.IN_REVIEW, every=1, say=said.append), "REJECTED")
        self.assertEqual(said, ["WAITING_FOR_REVIEW", "IN_REVIEW", "REJECTED"])

    def test_it_gives_up_after_many_failures_and_at_its_limit(self):
        look = Mock(side_effect=OSError("down"))
        with patch.object(watch.time, "sleep"), self.assertRaisesRegex(AscError, "12 checks failed"):
            watch.follow(look, lambda s: True, every=1)
        self.assertEqual(look.call_count, watch.TRIES)
        self.assertIsNone(watch.follow(lambda: "PROCESSING", lambda s: True, every=60, limit=5))

    def test_the_job_runs_on_heralds_machine_and_wakes(self):
        for settings, machine in (({"ios.herald_machine": "home"}, "home"),
                                  ({"devices.machines": {"mac": {"ssh": "m"}, "server": {"local": True}}}, "server")):
            with patch.object(watch, "setting", settings.get), patch.object(watch.subprocess, "call", return_value=0) as call:
                watch.queue("attach", ["/x/ios-attach", "a b"], "3h", "note")
            command = call.call_args.args[0]
            self.assertEqual(command[:6], ["herald", "devices", "submit", machine, "attach", "/x/ios-attach 'a b'"])
            self.assertEqual(command[-2:], ["--wake", "note"])
        with patch.object(watch, "setting", return_value=None), self.assertRaisesRegex(AscError, "ios.herald_machine"):
            watch.queue("attach", ["x"], "3h", "note")


class Script(unittest.TestCase):
    """ios-testflight: what it does after the build."""

    def run_script(self, *args, perform=None, problems=()):
        with tempfile.TemporaryDirectory() as tmp:
            file = pathlib.Path(tmp) / "p.json"
            file.write_text(json.dumps({"bundle_id": APP, "version": "1.4", "build": 54}))
            asked = subprocess.CompletedProcess([], 0, json.dumps({"state": "pending", "resume_command": "herald act resume 9"}))
            out = io.StringIO()
            with patch("ios_asc.client.Client"), patch.object(testflight, "perform", perform), \
                    patch.object(testflight, "check_urls", return_value=list(problems)), \
                    patch.object(subprocess, "run", return_value=asked) as run, patch.object(subprocess, "call", return_value=0) as call, \
                    patch.object(sys, "argv", ["ios-testflight", "--prepared", str(file), *args]), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), self.assertRaises(SystemExit) as end:
                runpy.run_path(str(ROOT / "skills/ios-apps/scripts/ios-testflight"), run_name="__main__")
        return end.exception.code, out.getvalue(), run, call

    def test_without_a_tap_it_uploads_and_queues_the_attach(self):
        code, _, run, call = self.run_script("--attach", perform=Mock(return_value=("Uploaded", "delivery x")))
        self.assertEqual(code, 0)
        run.assert_not_called()
        self.assertEqual(call.call_args.args[0][1:], [APP, "1.4", "54", "--queue"])

    def test_otherwise_it_asks_once_for_twelve_hours_and_says_what_comes_next(self):
        code, out, run, call = self.run_script("--attach", perform=Mock(side_effect=notap.NeedsTap(["the gate did not pass"])))
        self.assertEqual(code, 0)
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(command[:4], ["herald", "act", "run", "ios.testflight"])
        self.assertIn("--no-wait", command)
        self.assertEqual(command[-2:], ["--timeout", "43200"])
        for part in ("the gate did not pass", "herald act resume 9", "ios-attach com.example.app 1.4 54 --queue"):
            self.assertIn(part, out)
        call.assert_not_called()

    def test_a_failed_upload_is_not_turned_into_a_tap(self):
        code, out, run, _ = self.run_script(perform=Mock(side_effect=AscError("connection lost")))
        self.assertEqual(code, 1)
        run.assert_not_called()
        self.assertIn("--prepared", out)

    def test_a_wrong_address_stops_it(self):
        perform = Mock()
        code, out, run, _ = self.run_script("--check-url", "https://example.com", perform=perform, problems=["wrong"])
        self.assertEqual(code, 1)
        perform.assert_not_called()
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
