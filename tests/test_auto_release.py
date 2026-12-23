import base64
import datetime as dt
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check_auto_release as car  # noqa: E402


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _make_manifest(auto_toml: str) -> str:
    return f"""
version = 1
[release]
tag_prefix = "v"
{auto_toml}
"""


class FakeGitHub:
    def __init__(
        self,
        *,
        manifest_toml: str,
        default_branch: str = "main",
        head_sha: str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        head_date: str = "2026-12-18T10:00:00Z",
        active_runs: int = 0,
        releases: list[dict] | None = None,
        tag_commits: dict[str, str] | None = None,
        compare: dict | None = None,
    ) -> None:
        self.manifest_toml = manifest_toml
        self.default_branch = default_branch
        self.head_sha = head_sha
        self.head_date = head_date
        self.active_runs = active_runs
        self.releases = releases if releases is not None else []
        self.tag_commits = tag_commits or {}
        self.compare = compare or {}

    def __call__(self, path: str, token: str):
        if path == "/repos/org/app":
            return {"default_branch": self.default_branch}
        if path == f"/repos/org/app/commits/{self.default_branch}":
            return {
                "sha": self.head_sha,
                "commit": {"committer": {"date": self.head_date}},
            }
        if path.startswith("/repos/org/app/contents/.pengj-templates/ci-worker.toml"):
            return {"content": _b64(self.manifest_toml)}
        if path.startswith("/repos/org/ci-worker/actions/workflows/release-run.yml/runs"):
            return {"total_count": self.active_runs}
        if path.startswith("/repos/org/app/releases"):
            return self.releases
        if path.startswith("/repos/org/app/commits/"):
            ref = path.split("/repos/org/app/commits/", 1)[1]
            sha = self.tag_commits.get(ref, ref)
            return {"sha": sha, "commit": {"committer": {"date": self.head_date}}}
        if path.startswith("/repos/org/app/compare/"):
            return self.compare
        return None


class AutoReleasePolicyTest(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 18, 12, 0, 0, tzinfo=dt.timezone.utc)

    def _run(self, fake: FakeGitHub, **kwargs) -> car.AutoReleaseDecision:
        return car.evaluate_auto_release(
            target_repo="org/app",
            target_token="tok",
            proxy_repo="org/ci-worker",
            proxy_token="ptok",
            now=self.NOW,
            gh_api=fake,
            **kwargs,
        )

    def test_disabled_by_default(self) -> None:
        fake = FakeGitHub(manifest_toml=_make_manifest(""))
        dec = self._run(fake)
        self.assertFalse(dec.should_release)
        self.assertIn("enabled is false", dec.reason)

    def test_paused_kill_switch(self) -> None:
        fake = FakeGitHub(manifest_toml=_make_manifest("[release.auto]\nenabled = true\n"))
        dec = self._run(fake, paused=True)
        self.assertFalse(dec.should_release)
        self.assertIn("AUTO_RELEASE_PAUSED", dec.reason)

    def test_skips_when_release_run_active(self) -> None:
        fake = FakeGitHub(
            manifest_toml=_make_manifest("[release.auto]\nenabled = true\n"),
            active_runs=1,
        )
        dec = self._run(fake)
        self.assertFalse(dec.should_release)
        self.assertIn("already has", dec.reason)

    def test_skips_failed_sha_unless_forced(self) -> None:
        fake = FakeGitHub(
            manifest_toml=_make_manifest("[release.auto]\nenabled = true\n"),
            releases=[],
            head_date="2026-12-18T11:00:00Z",
        )
        dec = self._run(fake, failed_sha=fake.head_sha)
        self.assertFalse(dec.should_release)
        self.assertIn("AUTO_RELEASE_FAILED_SHA", dec.reason)

        dec_forced = self._run(fake, failed_sha=fake.head_sha, force=True)
        self.assertTrue(dec_forced.should_release)

    def test_full_sweep_gate_uses_ci_full_green_sha(self) -> None:
        green_sha = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        old_sha = "cccccccccccccccccccccccccccccccccccccccc"
        fake = FakeGitHub(
            manifest_toml=_make_manifest(
                '[release.auto]\nenabled = true\ngate = "full_sweep"\nmin_commits = 2\nquiet_minutes = 15\ncooldown_minutes = 60\n'
            ),
            releases=[
                {"tag_name": "ci-live-sessions", "draft": True},
                {"tag_name": "v0.1.10", "draft": False, "published_at": "2026-12-18T09:00:00Z"},
            ],
            tag_commits={"v0.1.10": old_sha},
            compare={
                "status": "ahead",
                "ahead_by": 2,
                "files": [{"filename": "src/main.rs"}],
                "commits": [
                    {"commit": {"committer": {"date": "2026-12-18T10:30:00Z"}}},
                    {"commit": {"committer": {"date": "2026-12-18T11:30:00Z"}}},
                ],
            },
        )
        dec_empty = self._run(fake, ci_full_green_sha="")
        self.assertFalse(dec_empty.should_release)

        dec_ok = self._run(fake, ci_full_green_sha=green_sha)
        self.assertTrue(dec_ok.should_release)
        self.assertEqual(dec_ok.candidate_sha, green_sha)
        self.assertEqual(dec_ok.commit_count, 2)

    def test_cooldown_and_quiet_window_and_ignore_paths(self) -> None:
        old_sha = "cccccccccccccccccccccccccccccccccccccccc"
        base_auto = (
            "[release.auto]\n"
            "enabled = true\n"
            'gate = "head"\n'
            "min_commits = 3\n"
            "max_wait_minutes = 90\n"
            "quiet_minutes = 15\n"
            "cooldown_minutes = 60\n"
            'ignore_paths = ["docs/**", "*.md", ".agents/**"]\n'
        )
        # 1) Cooldown blocks
        fake_cd = FakeGitHub(
            manifest_toml=_make_manifest(base_auto),
            releases=[{"tag_name": "v0.1.10", "draft": False, "published_at": "2026-12-18T11:30:00Z"}],
            tag_commits={"v0.1.10": old_sha},
        )
        dec = self._run(fake_cd)
        self.assertFalse(dec.should_release)
        self.assertIn("Cooldown", dec.reason)

        # 2) Ignore-paths only blocks
        fake_docs = FakeGitHub(
            manifest_toml=_make_manifest(base_auto),
            releases=[{"tag_name": "v0.1.10", "draft": False, "published_at": "2026-12-18T09:00:00Z"}],
            tag_commits={"v0.1.10": old_sha},
            compare={
                "status": "ahead",
                "ahead_by": 4,
                "files": [{"filename": "docs/guide.md"}, {"filename": "README.md"}],
                "commits": [
                    {"commit": {"committer": {"date": "2026-12-18T10:00:00Z"}}},
                    {"commit": {"committer": {"date": "2026-12-18T11:00:00Z"}}},
                ],
            },
        )
        dec = self._run(fake_docs)
        self.assertFalse(dec.should_release)
        self.assertIn("ignore_paths", dec.reason)

        # 3) Quiet window blocks when latest commit is 5m ago
        fake_quiet = FakeGitHub(
            manifest_toml=_make_manifest(base_auto),
            releases=[{"tag_name": "v0.1.10", "draft": False, "published_at": "2026-12-18T09:00:00Z"}],
            tag_commits={"v0.1.10": old_sha},
            compare={
                "status": "ahead",
                "ahead_by": 5,
                "files": [{"filename": "src/lib.rs"}],
                "commits": [
                    {"commit": {"committer": {"date": "2026-12-18T10:00:00Z"}}},
                    {"commit": {"committer": {"date": "2026-12-18T11:55:00Z"}}},
                ],
            },
        )
        dec = self._run(fake_quiet)
        self.assertFalse(dec.should_release)
        self.assertIn("Quiet window", dec.reason)

    def test_max_wait_triggers_single_commit(self) -> None:
        old_sha = "cccccccccccccccccccccccccccccccccccccccc"
        fake = FakeGitHub(
            manifest_toml=_make_manifest(
                "[release.auto]\nenabled = true\nmin_commits = 5\nmax_wait_minutes = 90\nquiet_minutes = 15\ncooldown_minutes = 60\n"
            ),
            releases=[{"tag_name": "v0.1.10", "draft": False, "published_at": "2026-12-18T09:00:00Z"}],
            tag_commits={"v0.1.10": old_sha},
            compare={
                "status": "ahead",
                "ahead_by": 1,
                "files": [{"filename": "src/app.rs"}],
                "commits": [
                    {"commit": {"committer": {"date": "2026-12-18T10:20:00Z"}}},
                ],
            },
        )
        dec = self._run(fake)
        self.assertTrue(dec.should_release)
        self.assertIn("Max wait reached", dec.reason)

    def test_workflow_contracts(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "scheduled-auto-release.yml").read_text(encoding="utf-8")
        self.assertIn('cron: "*/30 * * * *"', wf)
        self.assertIn(
            "pengjiaxusz/pengj-templates/.github/workflows/scheduled-auto-release-reusable.yml@main",
            wf,
        )
        self.assertIn('dispatch_mode: "ci-worker"', wf)
        self.assertIn('release_workflow: "release-run.yml"', wf)
        self.assertIn('workflow_file: "scheduled-auto-release.yml"', wf)
        self.assertIn("AUTO_RELEASE_PAUSED", wf)
        self.assertIn("AUTO_RELEASE_FAILED_SHA", wf)
        self.assertNotIn("secrets: inherit", wf)
        self.assertIn("TARGET_REPO: ${{ secrets.TARGET_REPO }}", wf)
        self.assertIn("TARGET_APP_ID: ${{ secrets.TARGET_APP_ID }}", wf)
        self.assertIn("TARGET_APP_PRIVATE_KEY: ${{ secrets.TARGET_APP_PRIVATE_KEY }}", wf)
        self.assertIn("TARGET_TOKEN: ${{ secrets.TARGET_TOKEN }}", wf)

        rr = (ROOT / ".github" / "workflows" / "release-run.yml").read_text(encoding="utf-8")
        self.assertIn("group: release-run-${{ github.repository }}", rr)
        self.assertIn("AUTO_RELEASE_FAILED_SHA", rr)
        self.assertIn("ci:auto-release-failed", rr)


if __name__ == "__main__":
    unittest.main()
