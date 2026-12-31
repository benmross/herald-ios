import pathlib, sys, unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from ios_asc import client as cl, draft


class Offline(cl.Client):
    def __init__(self):
        self.calls = []

    def call(self, method, path, body=None):
        self.calls.append((method, path)); return {}


class WriteGate(unittest.TestCase):
    def test_review_submission_needs_an_approved_action(self):
        with self.assertRaises(cl.AscError):
            Offline().write("POST", "/v1/reviewSubmissions", {})

    def test_draft_metadata_is_allowed(self):
        c = Offline(); c.write("PATCH", "/v1/appStoreVersionLocalizations/1", {})
        self.assertEqual(c.calls, [("PATCH", "/v1/appStoreVersionLocalizations/1")])

    def test_unlisted_resources_and_deletes_are_refused(self):
        for m, p in (("POST", "/v1/apps"), ("DELETE", "/v1/appStoreVersions/1"), ("PATCH", "/v1/users/1")):
            with self.assertRaises(cl.AscError):
                Offline().write(m, p, {})


class ListingChecks(unittest.TestCase):
    def test_limits_and_em_dash(self):
        spec = {"localization": {"keywords": "x" * 101, "description": "a — b"}, "info": {"name": "n" * 31}}
        self.assertEqual(len(draft.check(spec)), 3)

    def test_clean_listing_passes(self):
        self.assertEqual(draft.check({"localization": {"keywords": "a,b"}, "info": {"name": "Thing"}}), [])

    def test_every_block_is_measured_the_way_apple_does(self):
        long = {"notes": ({"review": {"notes": "x" * 4001}}, "4001 bytes"),
                "notes in bytes": ({"review": {"notes": "é" * 2001}}, "4002 bytes"),
                "keywords in bytes": ({"localization": {"keywords": "é" * 51}}, "102 bytes"),
                "what's new": ({"localization": {"whatsNew": "x" * 4001}}, "4001 characters"),
                "short name": ({"info": {"name": "n"}}, "at least 2"),
                "address": ({"localization": {"supportUrl": "example.com"}}, "whole address"),
                "phone": ({"review": {"contactPhone": "555 0100"}}, "country code")}
        for name, (spec, says) in long.items():
            with self.subTest(name):
                self.assertEqual(len(draft.check(spec)), 1)
                self.assertIn(says, draft.check(spec)[0])
        self.assertEqual(draft.check({"version": {"copyright": "2026 Example"}, "localization": {"description": "é" * 4000},
                                      "review": {"notes": "x" * 4000, "demoAccountRequired": False}}), [])


class Listing(cl.Client):
    """One app, version 1.4 and its build 54."""

    def __init__(self, state="PREPARE_FOR_SUBMISSION", processing="VALID", detail=True):
        self.state, self.processing, self.detail, self.attached, self.wrote = state, processing, detail, None, []

    def get(self, path):
        if path.startswith("/v1/apps?"):
            return {"data": [{"id": "1"}]}
        if "/appStoreVersions?" in path:
            there = "versionString" not in path or "versionString]=1.4&" in path
            return {"data": [{"id": "v", "attributes": {"appStoreState": self.state}}] if there else []}
        if path.startswith("/v1/builds?"):
            return {"data": [{"id": "b54", "attributes": {"processingState": self.processing}}]}
        if path.endswith("/appStoreReviewDetail"):
            return {"data": {"id": "d"} if self.detail else None}
        if path == "/v1/appStoreVersions/v/build":
            return {"data": {"id": self.attached} if self.attached else None}
        raise AssertionError(path)

    def call(self, method, path, body=None):
        self.wrote.append((method, path, body["data"].get("attributes")))
        if path.endswith("/relationships/build"):
            self.attached = body["data"]["id"]
        return {}


class PartialDraft(unittest.TestCase):
    def test_only_the_review_block_is_written(self):
        c = Listing()
        self.assertEqual(draft.apply({"bundle_id": "com.example.app", "review": {"notes": "Hello"}}, c), ["review details"])
        self.assertEqual(c.wrote, [("PATCH", "/v1/appStoreReviewDetails/d", {"notes": "Hello"})])
        c = Listing(detail=False)
        draft.apply({"bundle_id": "com.example.app", "review": {"notes": "Hello"}}, c)
        self.assertEqual(c.wrote, [("POST", "/v1/appStoreReviewDetails", {"notes": "Hello"})])

    def test_notes_that_are_too_long_reach_nobody(self):
        c = Listing()
        with self.assertRaisesRegex(cl.AscError, "notes is 4001 bytes"):
            draft.apply({"bundle_id": "com.example.app", "review": {"notes": "x" * 4001}}, c)
        self.assertEqual(c.wrote, [])


class Attach(unittest.TestCase):
    def test_it_sets_the_build_once_and_nothing_else(self):
        c = Listing()
        self.assertIn("attached 1.4 (54)", draft.attach(c, "com.example.app", "1.4", 54))
        self.assertIn("already", draft.attach(c, "com.example.app", "1.4", 54))
        self.assertEqual([w[:2] for w in c.wrote], [("PATCH", "/v1/appStoreVersions/v/relationships/build")])

    def test_what_it_refuses(self):
        for c, version, says in ((Listing(state="WAITING_FOR_REVIEW"), "1.4", "can't be changed"),
                                 (Listing(processing="PROCESSING"), "1.4", "not finished processing"),
                                 (Listing(), "1.5", "has no version 1.5")):
            with self.subTest(says), self.assertRaisesRegex(cl.AscError, says):
                draft.attach(c, "com.example.app", version, 54)
            self.assertEqual(c.wrote, [])


if __name__ == "__main__":
    unittest.main()
