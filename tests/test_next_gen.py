from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = str(REPO_ROOT / "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import prune_caches as pc
import resolve_task as rt
import resolve_worker as rw
import run_task as runt
import upload_private_artifacts as upa
import watch_ci as wc


class TestNextGenCachingAndSkippedStatus(unittest.TestCase):
    def test_resolve_plan_cache_isolation_targets_and_artifacts(self):
        cfg = {
            "default_branch": "main",
            "job": [
                {
                    "id": "linux-clippy",
                    "name": "Linux Clippy",
                    "runs_on": "ubuntu-24.04",
                    "rust_cache": True,
                    "rust_cache_targets": False,
                    "artifacts": ["logs/*.log"],
                    "artifacts_on_failure": ["screenshots/*.png", "crash-*.dmp"],
                },
                {
                    "id": "win-build",
                    "runs_on": "windows-latest",
                    "cache_shared_key": "shared-win",
                },
            ],
        }
        plan = rw.resolve_plan(
            cfg,
            repo_hash="cafebabe",
            ref="main",
            default_branch="main",
            suite="all",
        )
        linux_job = plan["linux_jobs"][0]
        self.assertEqual(linux_job["cache_shared_key"], "cafebabe-linux-clippy")
        self.assertFalse(linux_job["rust_cache_targets"])
        self.assertEqual(linux_job["artifacts"], ["logs/*.log"])
        self.assertEqual(linux_job["artifacts_on_failure"], ["screenshots/*.png", "crash-*.dmp"])

        win_job = plan["windows_jobs"][0]
        self.assertEqual(win_job["cache_shared_key"], "cafebabe-shared-win")
        self.assertTrue(win_job["rust_cache_targets"])
        self.assertEqual(win_job["artifacts"], [])
        self.assertEqual(win_job["artifacts_on_failure"], [])

    def test_resolve_worker_main_posts_success_status_for_skipped_jobs(self):
        manifest_toml = """
default_branch = "main"

[gate]
enabled = false

[[job]]
id = "linux-core"
runs_on = "ubuntu-24.04"
paths = ["crates/core/"]

[[job]]
id = "win-gpu"
runs_on = "windows-latest"
paths = ["crates/gpu/"]
"""
        posted = []

        def fake_post_status(token, repo, sha, state, context, desc, url):
            posted.append((state, context, desc))

        with tempfile.TemporaryDirectory() as tmp:
            gh_out = os.path.join(tmp, "gh_out")
            env = {
                "TARGET_REPO": "example-org/sample-repo",
                "TARGET_TOKEN": "tok",
                "IN_SHA": "1111111111111111111111111111111111111111",
                "IN_BASE_SHA": "0000000000000000000000000000000000000000",
                "IN_REF": "feat/core-only",
                "IN_SUITE": "all",
                "RUN_URL": "https://github.com/pengjiaxusz/ci-worker/actions/runs/999",
                "GITHUB_OUTPUT": gh_out,
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(rw, "fetch_default_branch", return_value="main"), \
                 mock.patch.object(rw, "fetch_repo_text", side_effect=[manifest_toml, None]), \
                 mock.patch.object(rw, "fetch_changed_files", return_value=["crates/core/src/lib.rs"]), \
                 mock.patch.object(rw, "post_status", side_effect=fake_post_status):
                rw.main()

        self.assertIn(("pending", "ci/linux-core", "Queued in cloud CI worker"), posted)
        self.assertIn(("success", "ci/win-gpu", "Skipped (no matching path changes)"), posted)

    def test_prune_caches_governs_sccache_under_soft_cap_and_ttl(self):
        now = datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)
        iso = lambda d: (now - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ")
        gb = 1024 * 1024 * 1024

        self.assertTrue(pc.is_sccache_key("sccache-abcdef1234"))
        self.assertTrue(pc.is_sccache_key("sccache/abcd1234/obj1"))
        self.assertEqual(pc.prefix_of("sccache-abcdef1234"), "sccache")
        self.assertFalse(pc.is_sccache_key("v0-rust-abc-Linux-x86_64-111"))

        # Under 8 GiB: active sccache entries are NOT truncated to keep_per_prefix=3,
        # while >7d expired sccache entry IS evicted.
        under_cap = [
            {"id": 1, "key": "sccache-a", "size_in_bytes": 500_000_000, "last_accessed_at": iso(1)},
            {"id": 2, "key": "sccache-b", "size_in_bytes": 500_000_000, "last_accessed_at": iso(2)},
            {"id": 3, "key": "sccache-c", "size_in_bytes": 500_000_000, "last_accessed_at": iso(3)},
            {"id": 4, "key": "sccache-d", "size_in_bytes": 500_000_000, "last_accessed_at": iso(4)},
            {"id": 5, "key": "sccache-old", "size_in_bytes": 500_000_000, "last_accessed_at": iso(9)},
        ]
        evicted = pc.select_caches_to_delete(under_cap, now=now, ttl_days=7, keep_per_prefix=3, max_bytes=8 * gb)
        self.assertEqual([c["id"] for c in evicted], [5])

        # Over 8 GiB: sccache entries participate in LRU eviction alongside non-newest rust-cache.
        over_cap = [
            {"id": 10, "key": "v0-rust-1111-linux-Linux-x86_64-new", "size_in_bytes": 4 * gb, "last_accessed_at": iso(1)},
            {"id": 11, "key": "sccache-recent", "size_in_bytes": 3 * gb, "last_accessed_at": iso(2)},
            {"id": 12, "key": "sccache-older", "size_in_bytes": 3 * gb, "last_accessed_at": iso(5)},
        ]
        evicted_over = pc.select_caches_to_delete(over_cap, now=now, ttl_days=7, keep_per_prefix=3, max_bytes=8 * gb)
        self.assertEqual([c["id"] for c in evicted_over], [12])


class TestUploadPrivateArtifacts(unittest.TestCase):
    def test_archive_name_and_pattern_selection(self):
        self.assertEqual(
            upa.build_archive_name("linux-test/core", "abcdef1234567890", "42001"),
            "linux-test-core-abcdef1-42001.tar.gz",
        )
        self.assertEqual(
            upa.select_active_patterns(["logs/*.log"], ["shots/*.png"], "success"),
            ["logs/*.log"],
        )
        self.assertEqual(
            upa.select_active_patterns(["logs/*.log"], ["shots/*.png", "logs/*.log"], "failure"),
            ["logs/*.log", "shots/*.png"],
        )

    def test_collect_and_tar_gz_enforces_workspace_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "target")
            os.makedirs(os.path.join(ws, "logs"), exist_ok=True)
            os.makedirs(os.path.join(ws, "shots"), exist_ok=True)
            with open(os.path.join(ws, "logs", "run.log"), "w", encoding="utf-8") as f:
                f.write("hello log")
            with open(os.path.join(ws, "shots", "fail.png"), "wb") as f:
                f.write(b"\x89PNG")
            with open(os.path.join(ws, "shots", ".env"), "w", encoding="utf-8") as f:
                f.write("SECRET=1")

            files, missing = upa.collect_artifact_files(ws, ["logs/*.log", "shots", "none/*.dmp"])
            self.assertEqual([arc for _, arc in files], ["logs/run.log", "shots/fail.png"])
            self.assertEqual(missing, ["none/*.dmp"])

            archive = os.path.join(tmp, "out.tar.gz")
            size = upa.create_tar_gz(files, archive)
            self.assertGreater(size, 0)
            with tarfile.open(archive, "r:gz") as tf:
                self.assertEqual(sorted(tf.getnames()), ["logs/run.log", "shots/fail.png"])

            with self.assertRaises(ValueError):
                upa.collect_artifact_files(ws, ["../outside.txt"])
            with self.assertRaises(ValueError):
                upa.collect_artifact_files(ws, [".git/config"])

    def test_upload_creates_draft_release_and_prunes_beyond_20(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = os.path.join(tmp, "job-abc1234-99.tar.gz")
            with open(archive, "wb") as f:
                f.write(b"fake-gzip-bytes")

            calls = []
            # 21 existing assets + 1 newly uploaded = 22 -> prune oldest 2
            refreshed_assets = [
                {
                    "id": 100 + i,
                    "name": f"old-{i}.tar.gz",
                    "created_at": f"2026-12-01T00:{i:02d}:00Z",
                }
                for i in range(1, 22)
            ]
            refreshed_assets.append(
                {
                    "id": 999,
                    "name": "job-abc1234-99.tar.gz",
                    "created_at": "2026-12-07T00:00:00Z",
                }
            )

            def fake_api(method, url, body):
                calls.append((method, url, body))
                if method == "GET" and "/releases?" in url:
                    return []
                if method == "POST" and url.endswith("/releases"):
                    self.assertTrue(body["draft"])
                    self.assertEqual(body["tag_name"], "ci-artifacts")
                    return {
                        "id": 77,
                        "tag_name": "ci-artifacts",
                        "draft": True,
                        "upload_url": "https://uploads.github.com/repos/org/priv/releases/77/assets{?name,label}",
                    }
                if method == "GET" and "/releases/77/assets" in url:
                    # First GET before upload: empty; second GET after upload: 22 assets
                    get_count = sum(1 for m, u, _ in calls if m == "GET" and "/releases/77/assets" in u)
                    return [] if get_count == 1 else refreshed_assets
                if method == "DELETE":
                    return {}
                raise AssertionError(f"Unexpected API call: {method} {url}")

            uploaded_urls = []

            def fake_upload(url, data):
                uploaded_urls.append((url, len(data)))
                return {"id": 999, "name": "job-abc1234-99.tar.gz"}

            res = upa.upload_archive_and_prune(
                repo="org/priv",
                tag="ci-artifacts",
                archive_path=archive,
                archive_name="job-abc1234-99.tar.gz",
                max_assets=20,
                api_call=fake_api,
                upload_call=fake_upload,
            )
            self.assertEqual(res["release_id"], 77)
            self.assertEqual(res["asset_id"], 999)
            self.assertEqual(res["pruned"], ["old-2.tar.gz", "old-1.tar.gz"])
            self.assertEqual(len(uploaded_urls), 1)
            self.assertIn("?name=job-abc1234-99.tar.gz", uploaded_urls[0][0])


class TestNamedTasks(unittest.TestCase):
    SAMPLE_TASK_CFG = {
        "default_branch": "main",
        "submodules": "shallow",
        "job": [
            {
                "id": "linux-test",
                "runs_on": "ubuntu-24.04",
                "apt_packages": ["libudev-dev"],
                "cache_shared_key": "linux-shared",
                "rust_cache": True,
                "rust_cache_targets": False,
                "sccache": True,
                "nextest": True,
                "extra_cache": [{"path": ".cache/data", "key_prefix": "data-v1"}],
            }
        ],
        "task": [
            {
                "id": "bench-suite",
                "name": "Benchmark Suite",
                "env_preset": "linux-test",
                "apt_packages": ["jq"],
                "timeout_minutes": 45,
                "commands": ["cargo bench -- $TASK_PARAM_TARGET"],
                "params": {
                    "target": {"required": True, "choices": ["render", "parser"]},
                    "warm-up": {"default": "3"},
                },
                "artifacts": ["target/criterion/**/*.json"],
                "artifacts_on_failure": ["logs/*.log"],
            },
            {
                "id": "simple-list-params",
                "runs_on": "windows-latest",
                "commands": ["echo hi"],
                "params": ["mode", "tag"],
            },
        ],
    }

    def test_resolve_task_plan_inherits_preset_and_validates_params(self):
        plan = rt.resolve_task_plan(
            self.SAMPLE_TASK_CFG,
            repo_hash="deadbeef",
            task_id="bench-suite",
            params_raw='{"target": "render"}',
            has_cargo_toml=True,
        )
        self.assertEqual(plan["task_id"], "bench-suite")
        self.assertEqual(plan["runs_on"], "ubuntu-24.04")
        self.assertFalse(plan["is_windows"])
        self.assertEqual(plan["apt_packages"], "libudev-dev jq")
        self.assertEqual(plan["cache_shared_key"], "deadbeef-linux-shared")
        self.assertFalse(plan["save_cache"])
        self.assertTrue(plan["rust_cache"])
        self.assertFalse(plan["rust_cache_targets"])
        self.assertTrue(plan["sccache"])
        self.assertTrue(plan["nextest"])
        self.assertEqual(plan["timeout_minutes"], 45)
        self.assertEqual(
            plan["params_env"],
            {"TASK_PARAM_TARGET": "render", "TASK_PARAM_WARM_UP": "3"},
        )
        self.assertEqual(plan["artifacts"], ["target/criterion/**/*.json"])
        self.assertEqual(plan["artifacts_on_failure"], ["logs/*.log"])
        self.assertEqual(plan["extra_cache_0_path"], "target/.cache/data")

    def test_task_param_validation_errors(self):
        # Missing required param
        with self.assertRaises(ValueError):
            rt.resolve_task_plan(self.SAMPLE_TASK_CFG, repo_hash="1111", task_id="bench-suite", params_raw="{}")
        # Invalid choice
        with self.assertRaises(ValueError):
            rt.resolve_task_plan(
                self.SAMPLE_TASK_CFG, repo_hash="1111", task_id="bench-suite", params_raw='{"target":"other"}'
            )
        # Unknown param
        with self.assertRaises(ValueError):
            rt.resolve_task_plan(
                self.SAMPLE_TASK_CFG,
                repo_hash="1111",
                task_id="bench-suite",
                params_raw='{"target":"render","evil":"1"}',
            )
        # List-style params
        plan = rt.resolve_task_plan(
            self.SAMPLE_TASK_CFG,
            repo_hash="1111",
            task_id="simple-list-params",
            params_raw='{"mode":"fast"}',
        )
        self.assertTrue(plan["is_windows"])
        self.assertEqual(plan["params_env"], {"TASK_PARAM_MODE": "fast"})

    def test_run_task_executes_with_params_and_strips_sensitive_env(self):
        with self.assertRaises(ValueError):
            runt.load_task_params_env('{"PATH": "/evil"}')

        with tempfile.TemporaryDirectory() as tmp:
            out_file = os.path.join(tmp, "result.txt")
            task = {
                "id": "demo",
                "env": {"CUSTOM_VAR": "from-task", "TARGET_TOKEN": "should-not-override"},
                "setup_commands": [],
                "commands": [
                    f"python3 -c \"import os; open({out_file!r}, 'w').write(os.environ.get('TASK_PARAM_TARGET', '') + '|' + os.environ.get('CUSTOM_VAR', '') + '|' + os.environ.get('TARGET_TOKEN', ''))\""
                ],
            }
            env = os.environ.copy()
            env.pop("TARGET_TOKEN", None)
            rc = runt.execute_task_commands(
                task,
                env,
                params_env={"TASK_PARAM_TARGET": "alpha"},
                workspace_dir=tmp,
            )
            self.assertEqual(rc, 0)
            with open(out_file, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "alpha|from-task|")


class TestWatchCiCommentCommands(unittest.TestCase):
    def test_parse_ci_comment_commands(self):
        self.assertEqual(wc.parse_ci_comment_command("/ci all"), {"kind": "all"})
        self.assertEqual(
            wc.parse_ci_comment_command("Looks good!\n/ci run linux-test, ci/win-d3d"),
            {"kind": "run", "jobs": "linux-test,win-d3d"},
        )
        self.assertEqual(
            wc.parse_ci_comment_command("/ci filter package(core) & test(open)"),
            {"kind": "filter", "test_filter": "package(core) & test(open)"},
        )
        self.assertEqual(
            wc.parse_ci_comment_command('/ci task bench target=render note="quick check"'),
            {"kind": "task", "task": "bench", "params": {"target": "render", "note": "quick check"}},
        )
        # Quoted or fenced commands must be ignored
        self.assertIsNone(wc.parse_ci_comment_command("> /ci all"))
        self.assertIsNone(wc.parse_ci_comment_command("```\n/ci all\n```"))
        self.assertIsNone(wc.parse_ci_comment_command("/ci unknown"))

    def test_process_pr_comment_commands_auth_dedup_and_dispatch(self):
        prs = [
            {
                "number": 42,
                "draft": True,
                "head": {"sha": "headsha42", "ref": "feat/demo"},
                "base": {"sha": "basesha42"},
            }
        ]
        comments = [
            # Unauthorized commenter -> ignored
            {
                "id": 1,
                "body": "/ci all",
                "author_association": "NONE",
                "reactions": {"eyes": 0},
            },
            # Already processed (eyes > 0) -> skipped
            {
                "id": 2,
                "body": "/ci run linux-test",
                "author_association": "OWNER",
                "reactions": {"eyes": 1},
            },
            # Valid filter command by COLLABORATOR
            {
                "id": 3,
                "body": "/ci filter test(nav)",
                "author_association": "COLLABORATOR",
                "reactions": {"eyes": 0},
            },
            # Valid task command by MEMBER
            {
                "id": 4,
                "body": "/ci task bench target=render",
                "author_association": "MEMBER",
                "reactions": {"eyes": 0},
            },
        ]
        calls = []

        def fake_api(method, url, body):
            calls.append((method, url, body))
            if method == "GET" and "/issues/42/comments" in url:
                return 200, comments
            if method == "POST" and "/reactions" in url:
                return 201, {"content": "eyes"}
            if method == "POST" and "/dispatches" in url:
                return 204, {}
            raise AssertionError(f"Unexpected call: {method} {url}")

        dispatched = wc.process_pr_comment_commands(
            target_repo="org/target",
            worker_repo="org/worker",
            prs=prs,
            api_call=fake_api,
        )
        self.assertEqual(len(dispatched), 2)
        self.assertEqual(dispatched[0]["comment_id"], 3)
        self.assertEqual(dispatched[0]["workflow"], "ci-run.yml")
        self.assertEqual(dispatched[0]["inputs"]["test_filter"], "test(nav)")

        self.assertEqual(dispatched[1]["comment_id"], 4)
        self.assertEqual(dispatched[1]["workflow"], "task-run.yml")
        self.assertEqual(dispatched[1]["inputs"]["task"], "bench")
        self.assertEqual(json.loads(dispatched[1]["inputs"]["params"]), {"target": "render"})

        # Verify eyes reaction posted before dispatch for comments 3 and 4 only
        reaction_urls = [u for m, u, b in calls if m == "POST" and "/reactions" in u]
        self.assertEqual(len(reaction_urls), 2)
        self.assertIn("/comments/3/reactions", reaction_urls[0])
        self.assertIn("/comments/4/reactions", reaction_urls[1])


class TestWorkflowGuardrailsNextGen(unittest.TestCase):
    @unittest.skipUnless((REPO_ROOT / ".github" / "workflows" / "ci-run.yml").exists(), "ci-run.yml retired in favor of Live DevBox Pool")
    def test_ci_run_r2_sccache_and_private_artifacts(self):
        wf = (REPO_ROOT / ".github" / "workflows" / "ci-run.yml").read_text(encoding="utf-8")
        for needle in (
            "R2_BUCKET",
            "R2_ENDPOINT",
            "R2_REGION",
            "R2_RW_ACCESS_KEY_ID",
            "R2_RW_SECRET_ACCESS_KEY",
            "R2_RO_ACCESS_KEY_ID",
            "R2_RO_SECRET_ACCESS_KEY",
            "SCCACHE_S3_RW_MODE=READ_WRITE",
            "SCCACHE_S3_RW_MODE=READ_ONLY",
            "SCCACHE_S3_KEY_PREFIX=sccache/",
            "SCCACHE_GHA_ENABLED=true",
            "cache-targets: ${{ matrix.job.rust_cache_targets }}",
            "upload_private_artifacts.py",
        ):
            self.assertIn(needle, wf)

    @unittest.skipUnless((REPO_ROOT / ".github" / "workflows" / "task-run.yml").exists(), "task-run.yml retired in favor of Live DevBox Pool")
    def test_task_run_security_guardrails(self):
        wf = (REPO_ROOT / ".github" / "workflows" / "task-run.yml").read_text(encoding="utf-8")
        self.assertIn("permissions: {}", wf)
        self.assertIn("group: task-${{ github.run_id }}", wf)
        self.assertIn("cancel-in-progress: false", wf)
        self.assertIn("types: [run-task]", wf)
        self.assertIn("save-if: false", wf)
        self.assertIn("SCCACHE_S3_RW_MODE=READ_ONLY", wf)
        self.assertNotIn("SCCACHE_S3_RW_MODE=READ_WRITE", wf)
        self.assertNotIn("R2_RW_ACCESS_KEY_ID", wf)
        self.assertNotIn("report_status.py", wf)
        self.assertNotIn("/statuses/", wf)
        self.assertIn("upload_private_artifacts.py", wf)
        self.assertEqual(wf.count("uses: actions/checkout@v7"), wf.count("persist-credentials: false"))

    def test_sync_upstream_retired_in_favor_of_sync_forks(self):
        self.assertFalse((REPO_ROOT / ".github" / "workflows" / "sync-upstream.yml").exists())
        wf = (REPO_ROOT / ".github" / "workflows" / "sync-forks.yml").read_text(encoding="utf-8")
        self.assertIn("github.repository == 'pengjiaxusz/ci-worker'", wf)
        self.assertIn("merge-upstream", wf)


if __name__ == "__main__":
    unittest.main()
