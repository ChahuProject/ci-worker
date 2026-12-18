import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parent.parent
WF_DIR = ROOT / ".github" / "workflows"


class ScheduledSweepWorkflowContractTest(unittest.TestCase):
    def test_scheduled_full_sweep_workflow_contracts(self) -> None:
        text = (WF_DIR / "scheduled-full-sweep.yml").read_text(encoding="utf-8")
        self.assertIn('cron: "*/30 * * * *"', text)
        self.assertIn("CI_FULL_GREEN_SHA", text)
        self.assertIn("TARGET_REPO", text)
        self.assertIn("sanitize_git_config", text)
        self.assertIn("test-part plan --dir target --force-all --format gha-matrix", text)
        self.assertIn("ci:main-red", text)
        self.assertIn("--no-install-recommends", text)
        self.assertIn("cargo metadata --locked", text)

    def test_cache_warmer_workflow_contracts(self) -> None:
        text = (WF_DIR / "cache-warmer.yml").read_text(encoding="utf-8")
        self.assertIn("CI_CACHE_WARMER_LOCK_SHA", text)
        self.assertIn("TARGET_REPO", text)
        self.assertIn("Cargo.lock", text)
        self.assertIn("sanitize_git_config", text)
        self.assertIn("Swatinem/rust-cache@v2", text)


if __name__ == "__main__":
    unittest.main()
