import os
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = str(REPO_ROOT / "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import resolve_adhoc as ra
import resolve_worker as rw
import run_adhoc as runa
import stage_adhoc_artifacts as saa
import watch_ci as wc


SAMPLE_CFG = {
    "default_branch": "main",
    "submodules": "shallow",
    "job": [
        {
            "id": "linux-test",
            "name": "Linux Tests",
            "runs_on": "ubuntu-24.04",
            "apt_packages": ["libudev-dev", "pkg-config"],
            "cache_shared_key": "shared-linux",
            "rust_cache": True,
            "sccache": True,
            "nextest": True,
            "extra_cache": [
                {"path": ".cache/assets", "key_prefix": "assets-v1"},
                {"path": "~/.cargo/advisory-db", "key_prefix": "advisory-v1"},
                {"path": "vendor/bin", "key_prefix": "vendor-v1"},
            ],
        },
        {
            "id": "win-d3d",
            "name": "Windows D3D",
            "runs_on": "windows-latest",
            "cache_shared_key": "shared-win",
            "rust_cache": True,
            "extra_cache": [
                {"path": "C:\\cache\\sdk", "key_prefix": "sdk-v1"},
            ],
        },
    ],
}


class TestResolveWorkerMultiExtraCache(unittest.TestCase):
    def test_resolve_extra_caches_up_to_four_slots_and_compat(self):
        caches = [
            {"path": ".cache/a", "key_prefix": "k0"},
            {"path": "/var/tmp/b", "key_prefix": "k1"},
            {"path": "~/.cache/c", "key_prefix": "k2"},
            {"path": "C:\\Tools\\d", "key_prefix": "k3"},
            {"path": "ignored/e", "key_prefix": "k4"},
        ]
        res = rw.resolve_extra_caches(caches)
        self.assertEqual(res["extra_cache_0_path"], "target/.cache/a")
        self.assertEqual(res["extra_cache_0_key"], "k0")
        self.assertEqual(res["extra_cache_1_path"], "/var/tmp/b")
        self.assertEqual(res["extra_cache_1_key"], "k1")
        self.assertEqual(res["extra_cache_2_path"], "~/.cache/c")
        self.assertEqual(res["extra_cache_2_key"], "k2")
        self.assertEqual(res["extra_cache_3_path"], "C:\\Tools\\d")
        self.assertEqual(res["extra_cache_3_key"], "k3")
        self.assertNotIn("extra_cache_4_path", res)
        # Backward-compatible aliases
        self.assertEqual(res["extra_cache_path"], "target/.cache/a")
        self.assertEqual(res["extra_cache_key"], "k0")

    def test_resolve_plan_exposes_all_extra_cache_slots(self):
        plan = rw.resolve_plan(
            SAMPLE_CFG,
            repo_hash="abcd1234",
            ref="main",
            default_branch="main",
            suite="all",
        )
        linux_job = plan["linux_jobs"][0]
        self.assertEqual(linux_job["extra_cache_0_path"], "target/.cache/assets")
        self.assertEqual(linux_job["extra_cache_0_key"], "assets-v1")
        self.assertEqual(linux_job["extra_cache_1_path"], "~/.cargo/advisory-db")
        self.assertEqual(linux_job["extra_cache_1_key"], "advisory-v1")
        self.assertEqual(linux_job["extra_cache_2_path"], "target/vendor/bin")
        self.assertEqual(linux_job["extra_cache_2_key"], "vendor-v1")
        self.assertEqual(linux_job["extra_cache_3_path"], "")
        self.assertEqual(linux_job["extra_cache_3_key"], "")


class TestResolveAdhoc(unittest.TestCase):
    def test_defaults_without_preset(self):
        plan = ra.resolve_adhoc_plan(
            None,
            repo_hash="deadbeef",
            cmd="echo hello",
            has_cargo_toml=True,
        )
        self.assertEqual(plan["runs_on"], "ubuntu-24.04")
        self.assertFalse(plan["is_windows"])
        self.assertTrue(plan["setup_rust"])
        self.assertTrue(plan["rust_cache"])
        self.assertEqual(plan["cache_shared_key"], "deadbeef-adhoc")
        self.assertEqual(plan["timeout_minutes"], 20)
        self.assertEqual(plan["submodules"], "false")

    def test_setup_rust_modes(self):
        plan_auto_no_cargo = ra.resolve_adhoc_plan(
            None, repo_hash="1111", cmd="python3 -V", setup_rust="auto", has_cargo_toml=False
        )
        self.assertFalse(plan_auto_no_cargo["setup_rust"])
        self.assertFalse(plan_auto_no_cargo["rust_cache"])

        plan_force_true = ra.resolve_adhoc_plan(
            None, repo_hash="1111", cmd="rustc -V", setup_rust="true", has_cargo_toml=False
        )
        self.assertTrue(plan_force_true["setup_rust"])

        plan_force_false = ra.resolve_adhoc_plan(
            SAMPLE_CFG,
            repo_hash="1111",
            cmd="ls",
            env_preset="linux-test",
            setup_rust="false",
            has_cargo_toml=True,
        )
        self.assertFalse(plan_force_false["setup_rust"])
        self.assertFalse(plan_force_false["rust_cache"])

    def test_reuses_linux_preset_and_merges_apt_packages(self):
        plan = ra.resolve_adhoc_plan(
            SAMPLE_CFG,
            repo_hash="abcd1234",
            cmd="cargo check",
            env_preset="linux-test",
            extra_apt_packages="pkg-config, jq curl",
            upload_paths="logs/*.txt\nreport.json",
            timeout_minutes="35",
        )
        self.assertEqual(plan["runs_on"], "ubuntu-24.04")
        self.assertFalse(plan["is_windows"])
        self.assertEqual(plan["apt_packages"], "libudev-dev pkg-config jq curl")
        self.assertEqual(plan["cache_shared_key"], "abcd1234-shared-linux")
        self.assertTrue(plan["sccache"])
        self.assertTrue(plan["nextest"])
        self.assertEqual(plan["extra_cache_0_path"], "target/.cache/assets")
        self.assertEqual(plan["extra_cache_1_path"], "~/.cargo/advisory-db")
        self.assertEqual(plan["extra_cache_2_path"], "target/vendor/bin")
        self.assertEqual(plan["upload_paths"], "logs/*.txt,report.json")
        self.assertEqual(plan["timeout_minutes"], 35)
        self.assertEqual(plan["submodules"], "true")

    def test_windows_preset_overrides_default_runner_but_respects_explicit_runner(self):
        plan_win = ra.resolve_adhoc_plan(
            SAMPLE_CFG,
            repo_hash="abcd1234",
            cmd="cargo check",
            env_preset="win-d3d",
            runner="ubuntu-24.04",
        )
        self.assertEqual(plan_win["runs_on"], "windows-latest")
        self.assertTrue(plan_win["is_windows"])
        self.assertEqual(plan_win["extra_cache_0_path"], "C:\\cache\\sdk")

        plan_explicit = ra.resolve_adhoc_plan(
            SAMPLE_CFG,
            repo_hash="abcd1234",
            cmd="cargo check",
            env_preset="win-d3d",
            runner="windows-2022",
        )
        self.assertEqual(plan_explicit["runs_on"], "windows-2022")
        self.assertTrue(plan_explicit["is_windows"])

    def test_validation_errors(self):
        with self.assertRaises(ValueError):
            ra.resolve_adhoc_plan(None, repo_hash="1111", cmd="   ")
        with self.assertRaises(ValueError):
            ra.resolve_adhoc_plan(SAMPLE_CFG, repo_hash="1111", cmd="ls", env_preset="nonexistent")
        with self.assertRaises(ValueError):
            ra.resolve_adhoc_plan(None, repo_hash="1111", cmd="ls", timeout_minutes="0")
        with self.assertRaises(ValueError):
            ra.resolve_adhoc_plan(None, repo_hash="1111", cmd="ls", setup_rust="maybe")


class TestRunAdhocHelpers(unittest.TestCase):
    def test_sanitize_git_config_strips_extraheader_and_url_creds(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(
                    '[core]\n'
                    '\trepositoryformatversion = 0\n'
                    '[remote "origin"]\n'
                    '\turl = https://x-access-token:ghs_secret123@github.com/org/repo.git\n'
                    '[http "https://github.com/"]\n'
                    '\textraheader = AUTHORIZATION: basic dGVzdDp0b2tlbg==\n'
                )
            changed = runa.sanitize_git_config(cfg_path)
            self.assertTrue(changed)
            with open(cfg_path, "r", encoding="utf-8") as f:
                cleaned = f.read()
            self.assertNotIn("extraheader", cleaned)
            self.assertNotIn("ghs_secret123", cleaned)
            self.assertIn("url = https://github.com/org/repo.git", cleaned)

    def test_build_adhoc_command_argv_strict_modes(self):
        linux_argv = runa.build_adhoc_command_argv("echo ok", is_windows=False)
        self.assertEqual(linux_argv, ["bash", "-euo", "pipefail", "-c", "echo ok"])

        win_argv = runa.build_adhoc_command_argv("Write-Output ok", is_windows=True)
        self.assertEqual(win_argv[:3], ["pwsh", "-NoProfile", "-Command"])
        self.assertIn("$ErrorActionPreference = 'Stop'", win_argv[3])
        self.assertIn("Write-Output ok", win_argv[3])

    def test_format_step_summary(self):
        md = runa.format_step_summary(
            exit_code=2,
            duration_sec=12.345,
            cmd="cargo test -p foo",
            sha="0123456789abcdef",
            ref="feat/demo",
            runner="ubuntu-24.04",
            env_preset="linux-test",
        )
        self.assertIn("`failure`", md)
        self.assertIn("`2`", md)
        self.assertIn("`12.35s`", md)
        self.assertIn("`0123456789ab`", md)
        self.assertIn("`linux-test`", md)
        self.assertIn("cargo test -p foo", md)


class TestStageAdhocArtifacts(unittest.TestCase):
    def test_stages_valid_files_globs_and_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "target")
            stage = os.path.join(tmp, "stage")
            os.makedirs(os.path.join(ws, "logs"), exist_ok=True)
            os.makedirs(os.path.join(ws, "out", "sub"), exist_ok=True)
            with open(os.path.join(ws, "logs", "a.log"), "w", encoding="utf-8") as f:
                f.write("log-a")
            with open(os.path.join(ws, "out", "sub", "data.json"), "w", encoding="utf-8") as f:
                f.write("{}")
            # Hidden sensitive file inside dir should not be copied
            with open(os.path.join(ws, "out", ".env"), "w", encoding="utf-8") as f:
                f.write("SECRET=1")

            res = saa.stage_artifacts(ws, stage, "logs/*.log, out, missing.txt")
            self.assertEqual(res["staged_count"], 2)
            self.assertEqual(res["staged_files"], ["logs/a.log", "out/sub/data.json"])
            self.assertEqual(res["missing"], ["missing.txt"])
            self.assertTrue(os.path.isfile(os.path.join(stage, "logs", "a.log")))
            self.assertTrue(os.path.isfile(os.path.join(stage, "out", "sub", "data.json")))
            self.assertFalse(os.path.exists(os.path.join(stage, "out", ".env")))

    def test_rejects_absolute_traversal_and_sensitive_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "target")
            stage = os.path.join(tmp, "stage")
            os.makedirs(ws, exist_ok=True)
            forbidden = [
                "/etc/passwd",
                "C:\\Windows\\System32\\drivers\\etc\\hosts",
                "~/.ssh/id_rsa",
                "../outside.txt",
                "logs/../../outside.txt",
                ".git/config",
                "sub/.git/HEAD",
                ".env",
                ".env.local",
                "config/.env.production",
            ]
            for bad in forbidden:
                with self.subTest(path=bad):
                    with self.assertRaises(ValueError):
                        saa.stage_artifacts(ws, stage, bad)

    def test_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "target")
            stage = os.path.join(tmp, "stage")
            os.makedirs(ws, exist_ok=True)
            outside = os.path.join(tmp, "secret.txt")
            with open(outside, "w", encoding="utf-8") as f:
                f.write("top-secret")
            link_path = os.path.join(ws, "escape.txt")
            os.symlink(outside, link_path)

            with self.assertRaises(ValueError):
                saa.stage_artifacts(ws, stage, "escape.txt")

            # Symlink inside a subdirectory should also be rejected
            sub = os.path.join(ws, "dir")
            os.makedirs(sub, exist_ok=True)
            os.symlink(outside, os.path.join(sub, "nested_escape.txt"))
            with self.assertRaises(ValueError):
                saa.stage_artifacts(ws, stage, "dir")


class TestWatchCiFiltering(unittest.TestCase):
    def _pr(self, number: int, ref: str, *, draft: bool = False, labels=None):
        return {
            "number": number,
            "draft": draft,
            "head": {"sha": f"sha{number}", "ref": ref},
            "base": {"sha": f"base{number}"},
            "labels": [{"name": lbl} for lbl in (labels or [])],
        }

    def test_filters_draft_prefix_and_skip_ci_label(self):
        prs = [
            self._pr(1, "feat/ready"),
            self._pr(2, "feat/wip", draft=True),
            self._pr(3, "proto/spike-v1"),
            self._pr(4, "experiment/new-renderer"),
            self._pr(5, "fix/docs", labels=["documentation", "skip-ci"]),
            self._pr(6, "fix/case-label", labels=["SKIP-CI"]),
            self._pr(7, "fix/normal", labels=["bug"]),
        ]
        candidates, skipped = wc.filter_pr_candidates(prs)
        self.assertEqual([c["pr_number"] for c in candidates], ["1", "7"])
        self.assertEqual([s[0] for s in skipped], ["2", "3", "4", "5", "6"])
        reasons = {num: reason for num, _, reason in skipped}
        self.assertIn("draft", reasons["2"])
        self.assertIn("proto/", reasons["3"])
        self.assertIn("experiment/", reasons["4"])
        self.assertIn("skip-ci", reasons["5"])
        self.assertIn("skip-ci", reasons["6"])


class TestAdhocWorkflowGuardrails(unittest.TestCase):
    @unittest.skipUnless((REPO_ROOT / ".github" / "workflows" / "adhoc-run.yml").exists(), "adhoc-run.yml retired in favor of Live DevBox Pool")
    def test_adhoc_workflow_static_security_guardrails(self):
        wf = (REPO_ROOT / ".github" / "workflows" / "adhoc-run.yml").read_text(encoding="utf-8")
        self.assertIn("permissions: {}", wf)
        self.assertIn("group: adhoc-${{ github.run_id }}", wf)
        self.assertIn("cancel-in-progress: false", wf)
        self.assertNotIn("report_status.py", wf)
        self.assertNotIn("/statuses/", wf)
        self.assertIn("save-if: false", wf)
        self.assertIn("include-hidden-files: false", wf)
        self.assertIn("retention-days: 1", wf)
        self.assertIn("actions/upload-artifact@v7", wf)
        # Every actions/checkout@v7 must have persist-credentials: false
        self.assertEqual(wf.count("uses: actions/checkout@v7"), wf.count("persist-credentials: false"))
        # Never interpolate inputs.cmd directly into a run: line
        for line in wf.splitlines():
            if "run:" in line:
                self.assertNotIn("inputs.cmd", line)


if __name__ == "__main__":
    unittest.main()
