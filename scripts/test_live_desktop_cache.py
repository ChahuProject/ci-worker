"""Unit tests for pure-GitHub layered sccache + CARGO_INCREMENTAL caching in live-desktop."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import live_desktop_bridge  # noqa: E402
import resolve_live_desktop  # noqa: E402


class TestResolveLiveDesktopCache(unittest.TestCase):
    def test_sccache_enabled_with_cargo_incremental_and_no_orphan_key(self) -> None:
        plan_linux = resolve_live_desktop.resolve_live_desktop_plan(
            None,
            repo_hash="abcd1234",
            os_mode="linux",
            enable_incremental=True,
            has_cargo_toml=True,
        )
        self.assertTrue(plan_linux["setup_rust"])
        self.assertTrue(plan_linux["cargo_incremental"])
        self.assertTrue(plan_linux["sccache"])
        self.assertEqual(plan_linux["cache_shared_key"], "abcd1234-linux")
        self.assertNotIn("live-devbox", plan_linux["cache_shared_key"])
        self.assertEqual(plan_linux["cache_base_repo"], "")
        self.assertEqual(plan_linux["cache_base_tag"], "")

        plan_win = resolve_live_desktop.resolve_live_desktop_plan(
            None,
            repo_hash="abcd1234",
            os_mode="windows",
            enable_incremental=True,
            has_cargo_toml=True,
        )
        self.assertTrue(plan_win["sccache"])
        self.assertEqual(plan_win["cache_shared_key"], "abcd1234-windows")
        self.assertNotIn("live-devbox", plan_win["cache_shared_key"])

    def test_sccache_respects_preset_explicit_false_and_setup_rust_false(self) -> None:
        cfg = {
            "job": [
                {
                    "id": "linux-no-sccache",
                    "runs_on": "ubuntu-24.04",
                    "sccache": False,
                    "cache_shared_key": "shared-linux",
                }
            ]
        }
        plan_disabled = resolve_live_desktop.resolve_live_desktop_plan(
            cfg,
            repo_hash="deadbeef",
            env_preset="linux-no-sccache",
            enable_incremental=True,
            has_cargo_toml=True,
        )
        self.assertTrue(plan_disabled["cargo_incremental"])
        self.assertFalse(plan_disabled["sccache"])
        self.assertEqual(plan_disabled["cache_shared_key"], "deadbeef-shared-linux")

        plan_no_rust = resolve_live_desktop.resolve_live_desktop_plan(
            None,
            repo_hash="deadbeef",
            os_mode="linux",
            setup_rust="false",
            has_cargo_toml=True,
        )
        self.assertFalse(plan_no_rust["setup_rust"])
        self.assertFalse(plan_no_rust["sccache"])

    def test_cache_base_repo_and_tag_precedence(self) -> None:
        cfg = {
            "cache_base_repo": "org/top-cache",
            "cache_base_tag": "top-rolling",
            "job": [
                {
                    "id": "linux-check",
                    "runs_on": "ubuntu-24.04",
                    "cache_base_repo": "org/preset-cache",
                    "cache_base_tag": "preset-rolling",
                }
            ],
        }
        from_preset = resolve_live_desktop.resolve_live_desktop_plan(
            cfg,
            repo_hash="12345678",
            env_preset="linux-check",
            has_cargo_toml=True,
        )
        self.assertEqual(from_preset["cache_base_repo"], "org/preset-cache")
        self.assertEqual(from_preset["cache_base_tag"], "preset-rolling")

        from_input = resolve_live_desktop.resolve_live_desktop_plan(
            cfg,
            repo_hash="12345678",
            env_preset="linux-check",
            has_cargo_toml=True,
            cache_base_repo="org/input-cache",
            cache_base_tag="input-rolling",
        )
        self.assertEqual(from_input["cache_base_repo"], "org/input-cache")
        self.assertEqual(from_input["cache_base_tag"], "input-rolling")


class TestBridgeSanitizedEnvSccache(unittest.TestCase):
    def test_strips_server_secrets_and_preserves_client_allowlist(self) -> None:
        fake_env = {
            "PATH": "/usr/bin:/bin",
            "TARGET_TOKEN": "ghp_target_secret",
            "ACTIONS_RUNTIME_TOKEN": "eyJ.runtime.secret",
            "ACTIONS_CACHE_URL": "https://acghubeus1.actions.githubusercontent.com/secret/",
            "ACTIONS_RESULTS_URL": "https://results-receiver.actions.githubusercontent.com/",
            "AWS_ACCESS_KEY_ID": "AKIA_FAKE",
            "AWS_SECRET_ACCESS_KEY": "aws_secret_value",
            "R2_ACCESS_KEY_ID": "r2_secret",
            "CLOUDFLARE_API_TOKEN": "cf_secret",
            "SCCACHE_GHA_ENABLED": "true",
            "SCCACHE_BUCKET": "my-private-bucket",
            "SCCACHE_ENDPOINT": "https://r2.example.invalid",
            "SCCACHE_S3_KEY_PREFIX": "sccache/",
            "SCCACHE_S3_RW_MODE": "READ_WRITE",
            "RUSTC_WRAPPER": "sccache",
            "SCCACHE_SERVER_PORT": "4226",
            "SCCACHE_DIR": "/tmp/sccache-local",
            "CARGO_INCREMENTAL": "0",
        }
        with mock.patch.dict(os.environ, fake_env, clear=True):
            env = live_desktop_bridge.build_sanitized_env(
                extra_env={
                    "ACTIONS_RUNTIME_TOKEN": "injected_secret",
                    "SCCACHE_GHA_ENABLED": "true",
                    "CUSTOM_SAFE": "ok",
                },
                enforce_incremental=True,
            )

        for forbidden in (
            "TARGET_TOKEN",
            "ACTIONS_RUNTIME_TOKEN",
            "ACTIONS_CACHE_URL",
            "ACTIONS_RESULTS_URL",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "R2_ACCESS_KEY_ID",
            "CLOUDFLARE_API_TOKEN",
            "SCCACHE_GHA_ENABLED",
            "SCCACHE_BUCKET",
            "SCCACHE_ENDPOINT",
            "SCCACHE_S3_KEY_PREFIX",
            "SCCACHE_S3_RW_MODE",
        ):
            self.assertNotIn(forbidden, env, f"{forbidden} must be stripped from child env")

        self.assertEqual(env["RUSTC_WRAPPER"], "sccache")
        self.assertEqual(env["SCCACHE_SERVER_PORT"], "4226")
        self.assertEqual(env["SCCACHE_DIR"], "/tmp/sccache-local")
        self.assertEqual(env["CARGO_INCREMENTAL"], "1")
        self.assertEqual(env["CUSTOM_SAFE"], "ok")


class TestLiveDesktopWorkflowCacheConfig(unittest.TestCase):
    def test_workflow_yaml_and_sccache_wiring(self) -> None:
        wf_path = REPO_ROOT / ".github" / "workflows" / "live-desktop.yml"
        raw = wf_path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw)
        self.assertIsInstance(data, dict)
        self.assertIn("resolve", data["jobs"])
        self.assertIn("desktop", data["jobs"])

        # rust-cache add-job-id-key: false
        desktop_steps = data["jobs"]["desktop"]["steps"]
        rust_cache_steps = [
            s for s in desktop_steps if str(s.get("uses") or "").startswith("Swatinem/rust-cache")
        ]
        self.assertEqual(len(rust_cache_steps), 1)
        self.assertIs(rust_cache_steps[0]["with"].get("add-job-id-key"), False)

        # sccache-action pinned to v0.0.11
        sccache_steps = [
            s for s in desktop_steps if str(s.get("uses") or "") == "mozilla-actions/sccache-action@v0.0.11"
        ]
        self.assertEqual(len(sccache_steps), 1)

        # Linux CARGO_BUILD_JOBS tuning (< 12 GiB => 2, 16 GiB => 4)
        self.assertIn('"$MEM_KB" -lt 12582912', raw)
        self.assertIn("CARGO_BUILD_JOBS=4", raw)

        # sccache daemon startup, remap-path-prefix, public baseline download, stats summary
        self.assertIn("SCCACHE_GHA_ENABLED", raw)
        self.assertIn("SCCACHE_IDLE_TIMEOUT", raw)
        self.assertIn("SCCACHE_SERVER_PORT", raw)
        self.assertIn("sccache --start-server", raw)
        self.assertIn("--remap-path-prefix", raw)
        self.assertIn("gh release download", raw)
        self.assertIn("sccache --show-stats", raw)
        self.assertIn("GITHUB_STEP_SUMMARY", raw)
        self.assertNotIn("RUSTC_WRAPPER: ''", raw)


if __name__ == "__main__":
    unittest.main()
