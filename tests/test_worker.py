from datetime import datetime, timedelta, timezone
import os
import sys
import unittest

SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import prune_caches as pc
import resolve_worker as rw
import run_worker_job as rwj


SAMPLE_MANIFEST = {
    "default_branch": "main",
    "submodules": "shallow",
    "gate": {"enabled": True, "rustfmt": True},
    "dep_guard": "python3 scripts/check_deps.py",
    "job": [
        {
            "id": "linux-test",
            "name": "Linux Tests",
            "runs_on": "ubuntu-latest",
            "suite": ["all", "linux", "fast"],
            "use_test_partitions": True,
            "nextest": True,
            "paths": ["crates/"],
        },
        {
            "id": "win-d3d",
            "name": "Windows D3D",
            "runs_on": "windows-latest",
            "suite": ["all", "windows"],
            "paths": ["backend/d3d11/"],
        },
        {
            "id": "nightly-bench",
            "name": "Nightly Bench",
            "runs_on": "ubuntu-latest",
            "suite": ["nightly"],
        },
    ],
}

SAMPLE_PARTITIONS = {
    "partition": [
        {"name": "shell-and-backend", "apt_packages": ["libudev-dev"]},
        {"name": "ui-core"},
    ]
}


class TestResolveWorkerHelpers(unittest.TestCase):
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

    def test_parse_optional_bool_and_selectors(self):
        self.assertIsNone(rw.parse_optional_bool(""))
        self.assertIsNone(rw.parse_optional_bool(None))
        self.assertTrue(rw.parse_optional_bool("true"))
        self.assertTrue(rw.parse_optional_bool("TRUE"))
        self.assertTrue(rw.parse_optional_bool(True))
        self.assertFalse(rw.parse_optional_bool("false"))
        self.assertFalse(rw.parse_optional_bool("0"))
        self.assertFalse(rw.parse_optional_bool(False))
        self.assertEqual(
            rw.parse_job_selectors(" shell-and-backend , ci/win-d3d , shell-and-backend "),
            ["shell-and-backend", "win-d3d"],
        )


class TestResolvePlanTargetedAndAdhoc(unittest.TestCase):
    def _resolve(self, **kwargs):
        defaults = dict(
            repo_hash="deadbeef",
            ref="feat/test",
            default_branch="main",
            suite="all",
            changed_files=["crates/app/src/main.rs"],
            has_base_sha=True,
            partitions_loader=lambda: SAMPLE_PARTITIONS,
        )
        defaults.update(kwargs)
        return rw.resolve_plan(SAMPLE_MANIFEST, **defaults)

    def test_normal_run_preserves_suite_paths_and_status(self):
        plan = self._resolve()
        self.assertFalse(plan["is_adhoc"])
        self.assertTrue(plan["gate_enabled"])
        self.assertTrue(plan["has_dep_guard"])
        self.assertTrue(plan["report_status"])
        self.assertEqual(
            [j["id"] for j in plan["linux_jobs"]],
            ["linux-test-shell-and-backend", "linux-test-ui-core"],
        )
        self.assertEqual(plan["windows_jobs"], [])
        self.assertEqual(plan["skipped_contexts"], ["ci/win-d3d"])
        self.assertIn("ci/gate", plan["pending_contexts"])
        self.assertIn("ci/dep-guard", plan["pending_contexts"])

    def test_targeted_partition_enters_adhoc_skips_gate_and_status(self):
        plan = self._resolve(jobs_raw="shell-and-backend", changed_files=["README.md"])
        self.assertTrue(plan["is_adhoc"])
        self.assertTrue(plan["skip_gate"])
        self.assertFalse(plan["gate_enabled"])
        self.assertFalse(plan["has_dep_guard"])
        self.assertFalse(plan["report_status"])
        self.assertEqual([j["id"] for j in plan["linux_jobs"]], ["linux-test-shell-and-backend"])
        self.assertEqual(plan["windows_jobs"], [])
        self.assertEqual(plan["pending_contexts"], [])
        self.assertEqual(plan["skipped_contexts"], [])

    def test_targeted_multiple_jobs_bypass_paths_and_custom_suite(self):
        plan = self._resolve(
            jobs_raw="win-d3d,nightly-bench",
            changed_files=["README.md"],
        )
        self.assertEqual([j["id"] for j in plan["windows_jobs"]], ["win-d3d"])
        self.assertEqual([j["id"] for j in plan["linux_jobs"]], ["nightly-bench"])

    def test_targeted_jobs_with_explicit_overrides(self):
        plan = self._resolve(
            jobs_raw="win-d3d",
            skip_gate_raw="false",
            report_status_raw="true",
            changed_files=["README.md"],
        )
        self.assertTrue(plan["is_adhoc"])
        self.assertFalse(plan["skip_gate"])
        self.assertTrue(plan["gate_enabled"])
        self.assertTrue(plan["has_dep_guard"])
        self.assertTrue(plan["report_status"])
        self.assertEqual(plan["pending_contexts"], ["ci/gate", "ci/dep-guard", "ci/win-d3d"])

    def test_test_filter_alone_triggers_adhoc_but_keeps_suite_and_paths(self):
        plan = self._resolve(test_filter="test(nav)", changed_files=["crates/app/src/main.rs"])
        self.assertTrue(plan["is_adhoc"])
        self.assertFalse(plan["gate_enabled"])
        self.assertFalse(plan["has_dep_guard"])
        self.assertFalse(plan["report_status"])
        self.assertEqual(plan["test_filter"], "test(nav)")
        self.assertEqual(len(plan["linux_jobs"]), 2)
        self.assertEqual(len(plan["windows_jobs"]), 0)
        self.assertEqual(plan["pending_contexts"], [])
        self.assertEqual(plan["skipped_contexts"], [])

    def test_explicit_skip_gate_on_normal_run_keeps_report_status(self):
        plan = self._resolve(skip_gate_raw="true")
        self.assertFalse(plan["is_adhoc"])
        self.assertFalse(plan["gate_enabled"])
        self.assertFalse(plan["has_dep_guard"])
        self.assertTrue(plan["report_status"])
        self.assertNotIn("ci/gate", plan["pending_contexts"])
        self.assertNotIn("ci/dep-guard", plan["pending_contexts"])


class TestRunWorkerJobFiltering(unittest.TestCase):
    def test_no_filter_keeps_all_commands(self):
        cmds = [
            "cargo clippy --workspace -- -D warnings",
            "cargo nextest run --workspace --profile ci",
            "./scripts/smoke.sh",
        ]
        self.assertEqual(rwj.select_commands_for_job(cmds, ""), cmds)

    def test_filter_skips_non_test_commands_and_injects_nextest_and_cargo_test(self):
        cmds = [
            "cargo fmt --check",
            "cargo clippy --workspace --all-targets -- -D warnings",
            "cargo bench --no-run",
            "./scripts/smoke.sh",
            "cargo test --workspace --no-run",
            "cargo nextest run --workspace --profile ci",
            "cargo nextest run -p core -- --nocapture",
            "cargo test -p app",
            "cargo test -p app -- --nocapture",
            "pengj-templates-cli test-part run --dir . --partition core --profile ci --with-doc",
        ]
        selected = rwj.select_commands_for_job(cmds, "test(nav)")
        self.assertEqual(
            selected,
            [
                'cargo nextest run --workspace --profile ci -E "test(nav)"',
                'cargo nextest run -p core -E "test(nav)" -- --nocapture',
                'cargo test -p app "test(nav)"',
                'cargo test -p app "test(nav)" -- --nocapture',
                'pengj-templates-cli test-part run --dir . --partition core --profile ci -- -E "test(nav)"',
            ],
        )

    def test_build_partition_command(self):
        self.assertEqual(
            rwj.build_partition_command("shell-and-backend", with_doc=True, test_filter=""),
            "pengj-templates-cli test-part run --dir . --partition shell-and-backend --profile ci --with-doc",
        )
        self.assertEqual(
            rwj.build_partition_command("shell-and-backend", with_doc=True, test_filter="package(shell) & test(open)"),
            'pengj-templates-cli test-part run --dir . --partition shell-and-backend --profile ci -- -E "package(shell) & test(open)"',
        )


class TestPruneCachesTTL(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 4, 0, 0, 0, tzinfo=timezone.utc)

    def _iso(self, days_ago: float) -> str:
        dt = self.now - timedelta(days=days_ago)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_evicts_abandoned_single_entry_prefix_older_than_7_days(self):
        caches = [
            {
                "id": 1,
                "key": "v0-rust-abcd1234-linux-shell-and-core-Linux-x86_64-oldhash",
                "size_in_bytes": 1_500_000_000,
                "last_accessed_at": self._iso(8),
                "created_at": self._iso(20),
            },
            {
                "id": 2,
                "key": "v0-rust-abcd1234-linux-shell-and-backend-Linux-x86_64-newhash",
                "size_in_bytes": 1_500_000_000,
                "last_accessed_at": self._iso(2),
                "created_at": self._iso(10),
            },
        ]
        to_delete = pc.select_caches_to_delete(caches, now=self.now, ttl_days=7)
        self.assertEqual([c["id"] for c in to_delete], [1])

    def test_fallback_to_created_at_when_last_accessed_missing(self):
        caches = [
            {
                "id": 10,
                "key": "v0-rust-abcd1234-legacy-Linux-x86_64-aaa",
                "size_in_bytes": 100,
                "created_at": self._iso(7.5),
            },
            {
                "id": 11,
                "key": "v0-rust-abcd1234-fresh-Linux-x86_64-bbb",
                "size_in_bytes": 100,
                "created_at": self._iso(6.5),
            },
        ]
        to_delete = pc.select_caches_to_delete(caches, now=self.now, ttl_days=7)
        self.assertEqual([c["id"] for c in to_delete], [10])

    def test_per_prefix_cap_and_soft_byte_cap(self):
        gb = 1024 * 1024 * 1024
        caches = [
            # Active prefix A with 4 entries -> id 4 deleted by keep_per_prefix=3
            {"id": 1, "key": "v0-rust-1111-a-Linux-x86_64-1", "size_in_bytes": 3 * gb, "last_accessed_at": self._iso(1)},
            {"id": 2, "key": "v0-rust-1111-a-Linux-x86_64-2", "size_in_bytes": 3 * gb, "last_accessed_at": self._iso(2)},
            {"id": 3, "key": "v0-rust-1111-a-Linux-x86_64-3", "size_in_bytes": 3 * gb, "last_accessed_at": self._iso(3)},
            {"id": 4, "key": "v0-rust-1111-a-Linux-x86_64-4", "size_in_bytes": 3 * gb, "last_accessed_at": self._iso(4)},
            # Active prefix B with 1 entry -> never trimmed by soft cap (newest of prefix)
            {"id": 5, "key": "v0-rust-1111-b-Linux-x86_64-1", "size_in_bytes": 3 * gb, "last_accessed_at": self._iso(5)},
        ]
        # After keep_per_prefix=3: kept=[1,2,3,5] = 12 GiB > 8 GiB soft cap.
        # Trimmable oldest-first: id 3 (3d ago -> 9 GiB), id 2 (2d ago -> 6 GiB <= 8 GiB).
        to_delete = pc.select_caches_to_delete(
            caches,
            now=self.now,
            ttl_days=7,
            keep_per_prefix=3,
            max_bytes=8 * gb,
        )
        self.assertEqual([c["id"] for c in to_delete], [4, 3, 2])


if __name__ == "__main__":
    unittest.main()
