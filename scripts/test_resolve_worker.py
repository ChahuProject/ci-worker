import unittest
import resolve_worker as rw


class TestResolveWorker(unittest.TestCase):
    def test_match_path_pattern(self):
        self.assertTrue(rw.match_path_pattern("backend/d3d11/src/lib.rs", "backend/d3d11/"))
        self.assertTrue(rw.match_path_pattern("backend/d3d11/src/lib.rs", "backend/d3d11"))
        self.assertFalse(rw.match_path_pattern("backend/d3d12/src/lib.rs", "backend/d3d11/"))
        self.assertTrue(rw.match_path_pattern("Cargo.lock", "Cargo.lock"))
        self.assertTrue(rw.match_path_pattern("tests/e2e/run.ps1", "tests/e2e/*.ps1"))

    def test_should_skip_job_for_paths(self):
        changed = ["launcher/src/app.rs"]
        self.assertTrue(rw.should_skip_job_for_paths(["backend/d3d11/"], changed, force_full=False))
        self.assertFalse(rw.should_skip_job_for_paths(["launcher/"], changed, force_full=False))
        self.assertFalse(rw.should_skip_job_for_paths(["backend/d3d11/"], changed, force_full=True))
        self.assertFalse(rw.should_skip_job_for_paths([], changed, force_full=False))
        self.assertFalse(rw.should_skip_job_for_paths(["backend/d3d11/"], None, force_full=False))

    def test_resolve_cache_shared_key(self):
        self.assertEqual(rw.resolve_cache_shared_key("abcd1234", "win-d3d", "windows"), "abcd1234-windows")
        self.assertEqual(rw.resolve_cache_shared_key("abcd1234", "win-d3d", ""), "abcd1234-win-d3d")

    def test_resolve_save_cache(self):
        self.assertTrue(rw.resolve_save_cache("dev", "dev", None))
        self.assertTrue(rw.resolve_save_cache("refs/heads/dev", "dev", None))
        self.assertFalse(rw.resolve_save_cache("feat/ci", "dev", None))
        self.assertTrue(rw.resolve_save_cache("feat/ci", "dev", ["dev", "feat/ci"]))
        self.assertTrue(rw.resolve_save_cache("feat/ci", "dev", None, job_override=True))
        self.assertFalse(rw.resolve_save_cache("dev", "dev", None, job_override=False))


if __name__ == "__main__":
    unittest.main()
