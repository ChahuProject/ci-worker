"""Comprehensive isolated unit & integration tests for the Federated Multi-Org Warm DevBox Pool."""
from __future__ import annotations

import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from collections import namedtuple
from contextlib import redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import gh_app_token  # noqa: E402
import live_desktop_bridge as bridge  # noqa: E402
import live_desktop_client as client  # noqa: E402

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "QA Tester",
        "GIT_AUTHOR_EMAIL": "qa@example.com",
        "GIT_COMMITTER_NAME": "QA Tester",
        "GIT_COMMITTER_EMAIL": "qa@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    }


def _create_local_git_repo(path: str, marker: str, extra_branch: str = "") -> dict[str, str]:
    """Create a real local git repository with optional extra branch and return branch->sha map."""
    os.makedirs(path, exist_ok=True)
    env = _git_env()
    subprocess.run(["git", "init", "-b", "main"], cwd=path, env=env, check=True, capture_output=True)
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as fh:
        fh.write(f"repo={marker}\n")
    with open(os.path.join(path, ".gitignore"), "w", encoding="utf-8") as fh:
        fh.write("target/\n")
    subprocess.run(["git", "add", "."], cwd=path, env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", f"init {marker}"], cwd=path, env=env, check=True, capture_output=True)
    main_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, env=env, text=True).strip()
    shas = {"main": main_sha}

    if extra_branch:
        subprocess.run(["git", "checkout", "-b", extra_branch], cwd=path, env=env, check=True, capture_output=True)
        with open(os.path.join(path, "feature.txt"), "w", encoding="utf-8") as fh:
            fh.write(f"branch={extra_branch}\n")
        subprocess.run(["git", "add", "feature.txt"], cwd=path, env=env, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", f"add {extra_branch}"], cwd=path, env=env, check=True, capture_output=True
        )
        shas[extra_branch] = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=path, env=env, text=True
        ).strip()
        subprocess.run(["git", "checkout", "main"], cwd=path, env=env, check=True, capture_output=True)
    return shas


class TestTokenProviderMultiOrg(unittest.TestCase):
    FAKE_PEM = "-----BEGIN RSA PRIVATE KEY-----\nfake\n-----END RSA PRIVATE KEY-----"

    def test_same_owner_and_malformed_repo_delegate_to_home_get_token(self) -> None:
        with mock.patch.object(gh_app_token, "mint_installation_token", side_effect=["ghs_home_1", "ghs_home_2"]) as m:
            tp = gh_app_token.TokenProvider(
                app_id="1001",
                private_key_pem=self.FAKE_PEM,
                target_repo="OrgAlpha/app-one",
                refresh_interval_sec=300,
            )
            self.assertTrue(tp.has_app_credentials)
            # Same owner (different case & different repo) -> delegates to get_token()
            self.assertEqual(tp.get_token_for_repo("orgalpha/app-two"), "ghs_home_1")
            self.assertEqual(tp.get_token_for_repo("ORGALPHA/app-three"), "ghs_home_1")
            # Empty or no-slash slug -> delegates to get_token()
            self.assertEqual(tp.get_token_for_repo(""), "ghs_home_1")
            self.assertEqual(tp.get_token_for_repo("invalid_no_slash"), "ghs_home_1")
            self.assertEqual(m.call_count, 1)
            self.assertEqual(tp._owner_tokens, {})

            # force_refresh propagates through same-owner delegation
            self.assertEqual(tp.get_token_for_repo("orgalpha/app-two", force_refresh=True), "ghs_home_2")
            self.assertEqual(m.call_count, 2)

    def test_cross_owner_caching_ttl_expiry_and_force_refresh(self) -> None:
        clock = [1000.0]

        def fake_monotonic() -> float:
            return clock[0]

        with (
            mock.patch.object(gh_app_token.time, "monotonic", side_effect=fake_monotonic),
            mock.patch.object(
                gh_app_token,
                "mint_installation_token",
                side_effect=["ghs_beta_1", "ghs_gamma_1", "ghs_beta_2", "ghs_beta_3"],
            ) as m,
        ):
            tp = gh_app_token.TokenProvider(
                app_id="1001",
                private_key_pem=self.FAKE_PEM,
                target_repo="OrgAlpha/app",
                refresh_interval_sec=100,
            )
            # Cold mint for OrgBeta
            self.assertEqual(tp.get_token_for_repo("OrgBeta/repo-1"), "ghs_beta_1")
            # Different repo under same OrgBeta (case-insensitive) hits per-owner cache
            clock[0] = 1050.0
            self.assertEqual(tp.get_token_for_repo("orgbeta/repo-2"), "ghs_beta_1")
            self.assertEqual(m.call_count, 1)

            # Separate org OrgGamma mints its own token
            self.assertEqual(tp.get_token_for_repo("OrgGamma/repo-x"), "ghs_gamma_1")
            self.assertEqual(m.call_count, 2)

            # Advance past TTL -> OrgBeta refreshes
            clock[0] = 1101.0
            self.assertEqual(tp.get_token_for_repo("OrgBeta/repo-1"), "ghs_beta_2")
            self.assertEqual(m.call_count, 3)

            # force_refresh within TTL forces new mint
            clock[0] = 1110.0
            self.assertEqual(tp.get_token_for_repo("OrgBeta/repo-1", force_refresh=True), "ghs_beta_3")
            self.assertEqual(m.call_count, 4)

    def test_fallback_to_static_token_and_cached_token_on_mint_failure(self) -> None:
        # 1. No app credentials -> returns static_token directly
        tp_static = gh_app_token.TokenProvider(static_token="ghp_static_only", target_repo="OrgAlpha/app")
        self.assertFalse(tp_static.has_app_credentials)
        self.assertEqual(tp_static.get_token_for_repo("OrgBeta/other"), "ghp_static_only")

        # 2. App mint fails on cold miss -> falls back to static_token
        with mock.patch.object(gh_app_token, "mint_installation_token", side_effect=RuntimeError("App not installed")):
            tp_fb = gh_app_token.TokenProvider(
                app_id="1001",
                private_key_pem=self.FAKE_PEM,
                target_repo="OrgAlpha/app",
                static_token="ghp_fallback",
            )
            self.assertEqual(tp_fb.get_token_for_repo("OrgBeta/other"), "ghp_fallback")

        # 3. App mint succeeds once, then fails on force_refresh -> falls back to cached per-owner token
        with mock.patch.object(
            gh_app_token, "mint_installation_token", side_effect=["ghs_beta_cached", RuntimeError("transient 502")]
        ):
            tp_cached = gh_app_token.TokenProvider(
                app_id="1001",
                private_key_pem=self.FAKE_PEM,
                target_repo="OrgAlpha/app",
                static_token="ghp_fallback",
            )
            self.assertEqual(tp_cached.get_token_for_repo("OrgBeta/other"), "ghs_beta_cached")
            self.assertEqual(tp_cached.get_token_for_repo("OrgBeta/other", force_refresh=True), "ghs_beta_cached")

    def test_known_secrets_includes_all_per_owner_tokens_deduplicated(self) -> None:
        with mock.patch.object(
            gh_app_token, "mint_installation_token", side_effect=["ghs_home", "ghs_beta", "ghs_gamma"]
        ):
            tp = gh_app_token.TokenProvider(
                app_id="1001",
                private_key_pem=self.FAKE_PEM,
                target_repo="OrgAlpha/app",
                static_token="ghp_init",
                refresh_interval_sec=60,
            )
            tp.get_token(force_refresh=True)
            tp.get_token_for_repo("OrgBeta/repo")
            tp.get_token_for_repo("OrgGamma/repo")
            secrets_list = tp.known_secrets()
            self.assertEqual(secrets_list, ["ghp_init", "ghs_home", "ghs_beta", "ghs_gamma"])

    def test_raises_when_neither_app_nor_static_token_works(self) -> None:
        with mock.patch.object(gh_app_token, "mint_installation_token", side_effect=RuntimeError("404 Not Found")):
            tp = gh_app_token.TokenProvider(
                app_id="1001",
                private_key_pem=self.FAKE_PEM,
                target_repo="OrgAlpha/app",
                static_token="",
            )
            with self.assertRaisesRegex(RuntimeError, "404 Not Found"):
                tp.get_token_for_repo("OrgUninstalled/repo")


class TestValidateRepoSlug(unittest.TestCase):
    def test_valid_slugs(self) -> None:
        for slug in [
            "DuntingProject/dunting",
            "pengjiaxusz/pengj-cloud-agent",
            "org_1/repo.rs",
            "  Org-A/Repo_B-2.0  ",
        ]:
            self.assertEqual(bridge.validate_repo_slug(slug), slug.strip())

    def test_rejects_path_traversal_shell_injection_and_malformed(self) -> None:
        bad_slugs = [
            "",
            "   ",
            "noslash",
            "/repo",
            "owner/",
            "a/b/c",
            "../evil",
            "org/..",
            "./repo",
            "org/.",
            "org/foo..bar",
            "org/repo;rm -rf /",
            "$(whoami)/repo",
            "org/`id`",
            "org/repo && echo hi",
            "org/repo|cat",
            "org/repo name",
            "org/repo\nevil",
        ]
        for bad in bad_slugs:
            with self.subTest(slug=bad):
                with self.assertRaises(ValueError):
                    bridge.validate_repo_slug(bad)


class TestBridgeFederatedPool(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="test_fed_bridge_")
        self.home_ws = os.path.join(self.tmp.name, "home_repo")
        self.workspaces_root = os.path.join(self.tmp.name, "workspaces")
        self.home_shas = _create_local_git_repo(self.home_ws, "home")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_state(self, **kwargs) -> bridge.BridgeState:
        defaults = dict(
            workspace_dir=self.home_ws,
            bearer_token="test-bearer-secret",
            idle_timeout_sec=1200,
            max_duration_sec=3600,
            target_repo="OrgA/repo-a",
            target_token="",
            os_mode="linux",
            enable_desktop=False,
            runner_label="ubuntu-24.04",
            run_id="9001",
            worker_repo="OrgA/ci-worker",
            registry_repo="CentralOrg/pool-registry",
            workspaces_root=self.workspaces_root,
            min_free_disk_bytes=0,
        )
        defaults.update(kwargs)
        return bridge.BridgeState(**defaults)

    def test_capabilities_and_status_snapshot_federated_metadata(self) -> None:
        state = self._make_state()
        caps = state.capabilities()
        self.assertEqual(caps["repo"], "OrgA/repo-a")
        self.assertEqual(caps["home_repo"], "OrgA/repo-a")
        self.assertEqual(caps["worker_repo"], "OrgA/ci-worker")
        self.assertEqual(caps["registry_repo"], "CentralOrg/pool-registry")
        self.assertEqual(caps["warm_repos"], ["OrgA/repo-a"])
        self.assertTrue(caps["federated"])
        self.assertEqual(caps["os"], "linux")
        self.assertFalse(caps["desktop"])

        snap = state.status_snapshot()
        self.assertEqual(snap["active_repo"], "OrgA/repo-a")
        self.assertEqual(snap["home_repo"], "OrgA/repo-a")
        self.assertEqual(snap["worker_repo"], "OrgA/ci-worker")
        self.assertEqual(snap["registry_repo"], "CentralOrg/pool-registry")
        self.assertEqual(snap["warm_repos"], ["OrgA/repo-a"])

    def test_pool_acquire_strict_repo_and_os_desktop_enforcement(self) -> None:
        state = self._make_state()

        # 1. os mismatch strictly rejected even when strict_repo=False
        with self.assertRaises(bridge.PoolConflictError):
            state.pool_acquire({"owner": "agent-1", "capabilities": {"os": "windows"}, "strict_repo": False})

        # 2. desktop mismatch strictly rejected even when strict_repo=False
        with self.assertRaises(bridge.PoolConflictError):
            state.pool_acquire({"owner": "agent-1", "capabilities": {"desktop": True}, "strict_repo": False})

        # 3. strict_repo=True rejects repo not in warm_repos
        with self.assertRaises(bridge.PoolConflictError):
            state.pool_acquire(
                {"owner": "agent-1", "capabilities": {"repo": "OrgB/repo-b", "os": "linux"}, "strict_repo": True}
            )

        # 4. strict_repo=False allows cross-org borrowing
        res = state.pool_acquire(
            {"owner": "agent-1", "capabilities": {"repo": "OrgB/repo-b", "os": "linux"}, "strict_repo": False}
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["lease_owner"], "agent-1")
        state.pool_release({"owner": "agent-1", "clean": False})

        # 5. strict_repo=True accepts repo that IS in warm_repos (even if not currently active)
        state.repo_workspaces["OrgB/repo-b"] = {"path": self.home_ws, "last_used": time.time(), "is_home": False}
        res2 = state.pool_acquire(
            {"owner": "agent-2", "capabilities": {"repo": "OrgB/repo-b", "os": "linux"}, "strict_repo": True}
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["lease_owner"], "agent-2")

    def test_switch_repo_real_git_preserves_target_and_supports_ref_and_sync_and_http(self) -> None:
        remote_b = os.path.join(self.tmp.name, "remote_repo_b")
        shas_b = _create_local_git_repo(remote_b, "repo-b", extra_branch="feat/demo")

        meta_events: list[dict] = []
        state = self._make_state(on_metadata_change=lambda m: meta_events.append(m))

        # Place a build artifact in home workspace target/
        home_target = os.path.join(self.home_ws, "target", "home_artifact.o")
        os.makedirs(os.path.dirname(home_target), exist_ok=True)
        with open(home_target, "w", encoding="utf-8") as fh:
            fh.write("home-compiled-bytes")

        # 1. Cold clone OrgB/repo-b into workspaces/OrgB__repo-b
        res1 = state.switch_repo("OrgB/repo-b", remote_url=remote_b)
        self.assertTrue(res1["ok"])
        self.assertTrue(res1["switched"])
        self.assertFalse(res1["warm_hit"])
        self.assertEqual(res1["active_repo"], "OrgB/repo-b")
        expected_b_dir = os.path.join(self.workspaces_root, "OrgB__repo-b")
        self.assertEqual(res1["workspace_dir"], expected_b_dir)
        self.assertEqual(res1["head"], shas_b["main"])
        self.assertEqual(res1["warm_repos"], ["OrgA/repo-a", "OrgB/repo-b"])
        self.assertTrue(os.path.isfile(os.path.join(expected_b_dir, "README.md")))
        self.assertGreaterEqual(len(meta_events), 1)

        # Place a build artifact in OrgB/repo-b target/
        b_target = os.path.join(expected_b_dir, "target", "b_artifact.o")
        os.makedirs(os.path.dirname(b_target), exist_ok=True)
        with open(b_target, "w", encoding="utf-8") as fh:
            fh.write("b-compiled-bytes")

        # 2. Switch back to home repo -> warm hit, preserves home target/
        res2 = state.switch_repo("OrgA/repo-a")
        self.assertTrue(res2["switched"])
        self.assertTrue(res2["warm_hit"])
        self.assertEqual(res2["workspace_dir"], self.home_ws)
        self.assertEqual(Path(home_target).read_text(encoding="utf-8"), "home-compiled-bytes")

        # 3. Switch back to OrgB/repo-b with ref checkout -> warm hit (no re-clone!), preserves b target/, checks out branch
        res3 = state.switch_repo("OrgB/repo-b", ref="feat/demo", remote_url=remote_b)
        self.assertTrue(res3["switched"])
        self.assertTrue(res3["warm_hit"])
        self.assertEqual(res3["head"], shas_b["feat/demo"])
        self.assertEqual(Path(b_target).read_text(encoding="utf-8"), "b-compiled-bytes")
        self.assertTrue(os.path.isfile(os.path.join(expected_b_dir, "feature.txt")))

        # 4. Calling switch_repo on already active repo -> switched=False, warm_hit=True
        res4 = state.switch_repo("OrgB/repo-b")
        self.assertFalse(res4["switched"])
        self.assertTrue(res4["warm_hit"])

        # 5. run_sync with repo switches workspace first and checks out main
        sync_res = state.run_sync(
            {"action": "git_ref", "repo": "OrgB/repo-b", "remote_url": remote_b, "remote": remote_b, "ref": "main"}
        )
        self.assertTrue(sync_res["ok"])
        self.assertEqual(sync_res["head"], shas_b["main"])
        self.assertEqual(sync_res["active_repo"], "OrgB/repo-b")
        self.assertEqual(sync_res["warm_repos"], ["OrgA/repo-a", "OrgB/repo-b"])

        # 6. HTTP POST /repo/switch endpoint works end-to-end
        server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.make_handler(state))
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            body = json.dumps({"repo": "OrgA/repo-a"}).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/repo/switch",
                data=body,
                headers={"Authorization": "Bearer test-bearer-secret", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertTrue(data["switched"])
            self.assertTrue(data["warm_hit"])
            self.assertEqual(data["active_repo"], "OrgA/repo-a")

            # Invalid slug returns HTTP 400
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/repo/switch",
                data=json.dumps({"repo": "../escape"}).encode("utf-8"),
                headers={"Authorization": "Bearer test-bearer-secret", "Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=10)
            self.assertEqual(ctx.exception.code, 400)
        finally:
            server.shutdown()
            server.server_close()

    def test_switch_repo_redacts_token_and_basic_auth_on_clone_failure(self) -> None:
        secret_tok = "ghs_SUPER_SECRET_CROSS_ORG_TOKEN_999"
        expected_basic = base64.b64encode(f"x-access-token:{secret_tok}".encode("utf-8")).decode("ascii")
        state = self._make_state(token_getter=lambda repo: secret_tok)

        fake_fail = subprocess.CompletedProcess(
            args=["git", "clone"],
            returncode=128,
            stdout="",
            stderr=f"fatal: auth failed with token {secret_tok} and header basic {expected_basic}",
        )
        with mock.patch.object(bridge.subprocess, "run", return_value=fake_fail):
            with self.assertRaises(RuntimeError) as ctx:
                state.switch_repo("OrgPrivate/secret-repo")
        msg = str(ctx.exception)
        self.assertNotIn(secret_tok, msg)
        self.assertNotIn(expected_basic, msg)
        self.assertIn("***REDACTED***", msg)

    def test_evict_lru_workspaces_prioritizes_non_home_and_protects_active_and_keep(self) -> None:
        gib = 1024 * 1024 * 1024
        state = self._make_state(min_free_disk_bytes=6 * gib)

        # Create 3 workspaces: home (oldest), non-home-1 (older), non-home-2 (newer), active (non-home-3)
        ws_b = os.path.join(self.workspaces_root, "OrgB__r1")
        ws_c = os.path.join(self.workspaces_root, "OrgC__r2")
        ws_d = os.path.join(self.workspaces_root, "OrgD__r3")
        for p in (ws_b, ws_c, ws_d):
            os.makedirs(p, exist_ok=True)
            Path(os.path.join(p, "dummy.txt")).write_text("x", encoding="utf-8")

        state.repo_workspaces = {
            "OrgA/repo-a": {"path": self.home_ws, "last_used": 100.0, "is_home": True},
            "OrgB/r1": {"path": ws_b, "last_used": 200.0, "is_home": False},
            "OrgC/r2": {"path": ws_c, "last_used": 300.0, "is_home": False},
            "OrgD/r3": {"path": ws_d, "last_used": 400.0, "is_home": False},
        }
        state.active_repo = "OrgD/r3"

        # Scenario 1: First call reports 2 GiB free (evicts OrgB/r1, NOT home even though home is older!),
        # second call reports 7 GiB free (stops). OrgC/r2 is protected via keep_repo.
        usage_seq = [
            _DiskUsage(100 * gib, 98 * gib, 2 * gib),
            _DiskUsage(100 * gib, 93 * gib, 7 * gib),
        ]
        with mock.patch.object(bridge.shutil, "disk_usage", side_effect=usage_seq):
            evicted = state._evict_lru_workspaces_if_needed(keep_repo="OrgC/r2")
        self.assertEqual(evicted, ["OrgB/r1"])
        self.assertFalse(os.path.exists(ws_b))
        self.assertIn("OrgA/repo-a", state.repo_workspaces)
        self.assertIn("OrgC/r2", state.repo_workspaces)
        self.assertIn("OrgD/r3", state.repo_workspaces)

        # Scenario 2: Disk stays at 1 GiB free forever -> evicts home (since OrgC/r2 is keep_repo and OrgD/r3 is active),
        # then terminates cleanly without evicting active_repo or keep_repo.
        with mock.patch.object(
            bridge.shutil, "disk_usage", return_value=_DiskUsage(100 * gib, 99 * gib, 1 * gib)
        ):
            evicted2 = state._evict_lru_workspaces_if_needed(keep_repo="OrgC/r2")
        self.assertEqual(evicted2, ["OrgA/repo-a"])
        self.assertEqual(sorted(state.repo_workspaces.keys()), ["OrgC/r2", "OrgD/r3"])
        self.assertTrue(os.path.isdir(ws_c))
        self.assertTrue(os.path.isdir(ws_d))

    def test_prune_stale_session_assets_shared_registry_vs_private_registry(self) -> None:
        release_obj = {
            "id": 55,
            "assets": [
                {"id": 101, "name": "session-111.json"},  # completed -> prune
                {"id": 102, "name": "cmd-111-1.json"},    # belongs to completed run 111 -> prune
                {"id": 103, "name": "session-222.json"},  # 404 -> keep if shared_registry, prune if not
                {"id": 104, "name": "session-333.json"},  # in_progress -> keep
                {"id": 105, "name": "session-999.json"},  # current_run_id -> never query/prune
            ],
        }

        def run_prune(shared: bool) -> tuple[list[str], list[str], list[int]]:
            queried_urls: list[str] = []
            deleted_asset_ids: list[int] = []

            def fake_gh_api(method: str, url: str, token: str, **kwargs):
                if method == "GET" and "/releases/55/assets" in url:
                    return release_obj["assets"]
                if method == "GET" and "/actions/runs/" in url:
                    queried_urls.append(url)
                    if url.endswith("/111"):
                        return {"id": 111, "status": "completed"}
                    if url.endswith("/222"):
                        raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
                    if url.endswith("/333"):
                        return {"id": 333, "status": "in_progress"}
                return None

            with (
                mock.patch.object(bridge, "ensure_session_draft_release", return_value=release_obj),
                mock.patch.object(bridge, "_gh_api", side_effect=fake_gh_api),
                mock.patch.object(
                    bridge, "delete_handshake_asset", side_effect=lambda r, t, aid: deleted_asset_ids.append(aid)
                ),
            ):
                pruned = bridge.prune_stale_session_assets(
                    "CentralOrg/pool-registry",
                    "tok",
                    worker_repo="OrgA/ci-worker",
                    shared_registry=shared,
                    current_run_id="999",
                )
            return pruned, queried_urls, deleted_asset_ids

        # shared_registry=True: queries worker_repo, prunes completed (111), protects 404 (222)
        pruned_shared, queried_shared, deleted_shared = run_prune(shared=True)
        self.assertEqual(len(queried_shared), 3)
        self.assertTrue(all("/repos/OrgA/ci-worker/actions/runs/" in u for u in queried_shared))
        self.assertFalse(any(u.endswith("/999") for u in queried_shared))
        self.assertEqual(sorted(pruned_shared), ["111"])
        self.assertEqual(sorted(deleted_shared), [101, 102])

        # shared_registry=False: prunes both completed (111) AND 404 (222)
        pruned_priv, _, deleted_priv = run_prune(shared=False)
        self.assertEqual(sorted(pruned_priv), ["111", "222"])
        self.assertEqual(sorted(deleted_priv), [101, 102, 103])


class TestFederatedClient(unittest.TestCase):
    def test_load_federation_config_block_inline_and_ci_workers_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test_fed_cfg_") as td:
            # 1. Block list format with custom soft limit
            p1 = os.path.join(td, "repos_block.yaml")
            Path(p1).write_text(
                """
ci_workers:
  org_a: OrgA/ci-worker
  org_b: OrgB/ci-worker

federation_pool:
  per_org_soft_limit: 12
  registry_repos:
    - OrgA/repo-a  # primary
    - "OrgB/repo-b"
    - OrgA/repo-a
  worker_repos:
    - 'OrgA/ci-worker'
    - OrgC/ci-worker
""",
                encoding="utf-8",
            )
            cfg1 = client.load_federation_config(p1)
            self.assertEqual(cfg1["config_path"], p1)
            self.assertEqual(cfg1["per_org_soft_limit"], 12)
            self.assertEqual(cfg1["registry_repos"], ["OrgA/repo-a", "OrgB/repo-b"])
            self.assertEqual(cfg1["worker_repos"], ["OrgA/ci-worker", "OrgC/ci-worker"])

            # 2. Inline [...] format & fallback to ci_workers when worker_repos omitted
            p2 = os.path.join(td, "repos_inline.yaml")
            Path(p2).write_text(
                """
ci_workers:
  org_a: OrgA/ci-worker
  org_b: OrgB/ci-worker

federation_pool:
  registry_repos: [OrgA/repo-a, 'OrgB/repo-b']
  per_org_soft_limit: 15
""",
                encoding="utf-8",
            )
            cfg2 = client.load_federation_config(p2)
            self.assertEqual(cfg2["per_org_soft_limit"], 15)
            self.assertEqual(cfg2["registry_repos"], ["OrgA/repo-a", "OrgB/repo-b"])
            self.assertEqual(cfg2["worker_repos"], ["OrgA/ci-worker", "OrgB/ci-worker"])

            # 3. Non-existent file -> defaults
            with mock.patch.dict(os.environ, {"PENGJ_REPOS_YAML": ""}, clear=False):
                with mock.patch.object(os.path, "isfile", return_value=False):
                    cfg3 = client.load_federation_config(os.path.join(td, "missing.yaml"))
            self.assertEqual(cfg3["config_path"], "")
            self.assertEqual(cfg3["registry_repos"], [])
            self.assertEqual(cfg3["worker_repos"], [])
            self.assertEqual(cfg3["per_org_soft_limit"], client.DEFAULT_PER_ORG_SOFT_LIMIT)

    def test_list_federated_pool_sessions_aggregation_dedup_and_fault_tolerance(self) -> None:
        def fake_list_pool(repo: str, token: str) -> list[dict]:
            if repo == "OrgA/repo-a":
                return [
                    {
                        "run_id": "10",
                        "created_at": 1000,
                        "updated_at": 1010,
                        "capabilities": {"worker_repo": "OrgA/ci-worker", "repo": "OrgA/repo-a"},
                    },
                    {
                        "run_id": "20",
                        "created_at": 2000,
                        "updated_at": 2010,
                        "capabilities": {"worker_repo": "OrgA/ci-worker", "repo": "OrgA/repo-a"},
                    },
                ]
            if repo == "OrgBroken/repo-err":
                raise RuntimeError("HTTP 500 Internal Server Error")
            if repo == "OrgB/repo-b":
                return [
                    # Duplicate of (OrgA/ci-worker, 10) with NEWER updated_at -> should win
                    {
                        "run_id": "10",
                        "created_at": 1000,
                        "updated_at": 1099,
                        "pool_state": "leased",
                        "capabilities": {"worker_repo": "orga/ci-worker", "repo": "OrgB/repo-b"},
                    },
                    {
                        "run_id": "30",
                        "created_at": 3000,
                        "updated_at": 3000,
                        "capabilities": {"worker_repo": "OrgB/ci-worker", "repo": "OrgB/repo-b"},
                    },
                ]
            return []

        stderr_buf = io.StringIO()
        with (
            mock.patch.object(client, "list_pool_sessions", side_effect=fake_list_pool),
            redirect_stderr(stderr_buf),
        ):
            sessions = client.list_federated_pool_sessions(
                ["OrgA/repo-a", "OrgBroken/repo-err", "OrgB/repo-b", "OrgA/repo-a"], "tok"
            )

        self.assertIn("Warn: failed to list pool sessions from OrgBroken/repo-err", stderr_buf.getvalue())
        self.assertEqual([s["run_id"] for s in sessions], ["30", "20", "10"])
        by_id = {s["run_id"]: s for s in sessions}
        # Newer updated_at won for run 10
        self.assertEqual(by_id["10"]["updated_at"], 1099)
        self.assertEqual(by_id["10"]["pool_state"], "leased")
        self.assertEqual(by_id["10"]["registry_repo"], "OrgB/repo-b")

    def test_rank_acquire_candidates_ordering_strict_and_filters(self) -> None:
        base_ts = int(time.time()) - 1000
        sessions = [
            # Eligible cross-org borrow (newest)
            {
                "run_id": "borrow-new",
                "pool_state": "idle",
                "created_at": base_ts + 500,
                "capabilities": {"os": "linux", "desktop": False, "repo": "OrgC/other", "warm_repos": ["OrgC/other"]},
            },
            # Eligible warm hit (via warm_repos)
            {
                "run_id": "warm-1",
                "pool_state": "idle",
                "created_at": base_ts + 300,
                "capabilities": {
                    "os": "linux",
                    "desktop": False,
                    "repo": "OrgB/other",
                    "warm_repos": ["OrgB/other", "OrgA/target"],
                },
            },
            # Eligible active hit (older)
            {
                "run_id": "active-old",
                "pool_state": "idle",
                "created_at": base_ts + 100,
                "capabilities": {"os": "linux", "desktop": False, "repo": "OrgA/target"},
            },
            # Eligible active hit (newer)
            {
                "run_id": "active-new",
                "pool_state": "idle",
                "created_at": base_ts + 200,
                "capabilities": {"os": "linux", "desktop": False, "repo": "orga/target"},
            },
            # Excluded: leased
            {
                "run_id": "leased-1",
                "pool_state": "leased",
                "created_at": base_ts + 900,
                "capabilities": {"os": "linux", "desktop": False, "repo": "OrgA/target"},
            },
            # Excluded: draining
            {
                "run_id": "draining-1",
                "pool_state": "draining",
                "created_at": base_ts + 900,
                "capabilities": {"os": "linux", "desktop": False, "repo": "OrgA/target"},
            },
            # Excluded: max_duration_reached
            {
                "run_id": "maxed-1",
                "pool_state": "idle",
                "max_duration_reached": True,
                "created_at": base_ts + 900,
                "capabilities": {"os": "linux", "desktop": False, "repo": "OrgA/target"},
            },
            # Excluded: wrong os
            {
                "run_id": "win-1",
                "pool_state": "idle",
                "created_at": base_ts + 900,
                "capabilities": {"os": "windows", "desktop": False, "repo": "OrgA/target"},
            },
            # Excluded: wrong desktop
            {
                "run_id": "desk-1",
                "pool_state": "idle",
                "created_at": base_ts + 900,
                "capabilities": {"os": "linux", "desktop": True, "repo": "OrgA/target"},
            },
        ]

        ranked = client.rank_acquire_candidates(
            sessions, target_repo="OrgA/target", os_mode="linux", desktop="false", strict_repo=False
        )
        self.assertEqual(
            [(tier, name, s["run_id"]) for tier, name, s in ranked],
            [
                (0, "active_hit", "active-new"),
                (0, "active_hit", "active-old"),
                (1, "warm_hit", "warm-1"),
                (2, "cross_org_borrow", "borrow-new"),
            ],
        )

        # strict_repo=True filters out cross_org_borrow
        ranked_strict = client.rank_acquire_candidates(
            sessions, target_repo="OrgA/target", os_mode="linux", desktop="false", strict_repo=True
        )
        self.assertEqual(
            [s["run_id"] for _, _, s in ranked_strict],
            ["active-new", "active-old", "warm-1"],
        )

    def test_select_dispatch_worker_load_balancing_ties_soft_limit_and_errors(self) -> None:
        # 1. Picks lowest active_total under soft_limit, skipping ok=False
        loads = [
            {"worker_repo": "OrgBroken/ci-worker", "active_total": 0, "ok": False},
            {"worker_repo": "OrgA/ci-worker", "active_total": 5, "ok": True},
            {"worker_repo": "OrgB/ci-worker", "active_total": 2, "ok": True},
        ]
        chosen = client.select_dispatch_worker(loads, target_repo="OrgA/app", soft_limit=18)
        self.assertEqual(chosen["worker_repo"], "OrgB/ci-worker")

        # 2. Breaks ties in favor of target_repo's org (case-insensitive)
        tied = [
            {"worker_repo": "OrgA/ci-worker", "active_total": 3, "ok": True},
            {"worker_repo": "OrgB/ci-worker", "active_total": 3, "ok": True},
        ]
        self.assertEqual(
            client.select_dispatch_worker(tied, target_repo="orgb/my-app", soft_limit=18)["worker_repo"],
            "OrgB/ci-worker",
        )

        # 3. Falls back to lowest load when all healthy workers >= soft_limit
        over_limit = [
            {"worker_repo": "OrgA/ci-worker", "active_total": 20, "ok": True},
            {"worker_repo": "OrgB/ci-worker", "active_total": 18, "ok": True},
        ]
        self.assertEqual(
            client.select_dispatch_worker(over_limit, target_repo="OrgA/app", soft_limit=18)["worker_repo"],
            "OrgB/ci-worker",
        )

        # 4. Raises when no healthy workers exist
        with self.assertRaisesRegex(RuntimeError, "No healthy ci-worker"):
            client.select_dispatch_worker([{"worker_repo": "OrgA/ci-worker", "ok": False}], target_repo="OrgA/app")

    def test_cli_pool_list_and_acquire_federated(self) -> None:
        base_ts = int(time.time()) - 1000
        sessions_by_repo = {
            "OrgA/repo-a": [
                {
                    "run_id": "101",
                    "session_id": "s-101",
                    "pool_state": "idle",
                    "created_at": base_ts + 100,
                    "capabilities": {
                        "os": "linux",
                        "desktop": False,
                        "repo": "OrgA/repo-a",
                        "home_repo": "OrgA/repo-a",
                        "worker_repo": "OrgA/ci-worker",
                        "warm_repos": ["OrgA/repo-a"],
                    },
                }
            ],
            "OrgB/repo-b": [
                {
                    "run_id": "202",
                    "session_id": "s-202",
                    "pool_state": "idle",
                    "created_at": base_ts + 200,
                    "capabilities": {
                        "os": "linux",
                        "desktop": False,
                        "repo": "OrgB/repo-b",
                        "home_repo": "OrgB/repo-b",
                        "worker_repo": "OrgB/ci-worker",
                        "warm_repos": ["OrgB/repo-b"],
                    },
                }
            ],
        }

        def fake_list(repo: str, token: str) -> list[dict]:
            return [dict(x, registry_repo=repo) for x in sessions_by_repo.get(repo, [])]

        # 1. pool-list --pools ...
        out = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "list_pool_sessions", side_effect=fake_list),
            redirect_stdout(out),
        ):
            rc = client.main(["--pools", "OrgA/repo-a,OrgB/repo-b", "pool-list"])
        self.assertEqual(rc, 0)
        parsed = json.loads(out.getvalue())
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["count"], 2)
        self.assertEqual(parsed["pools"], ["OrgA/repo-a", "OrgB/repo-b"])

        # 2. acquire --pools ... --target-repo OrgC/app (cross-org borrow -> needs_repo_switch=True)
        out2 = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "list_pool_sessions", side_effect=fake_list),
            mock.patch.object(
                client,
                "call_bridge",
                return_value=(json.dumps({"ok": True, "lease_owner": "agent-x"}).encode("utf-8"), "application/json"),
            ),
            redirect_stdout(out2),
        ):
            rc2 = client.main(
                ["--pools", "OrgA/repo-a,OrgB/repo-b", "acquire", "--owner", "agent-x", "--target-repo", "OrgC/app"]
            )
        self.assertEqual(rc2, 0)
        acq = json.loads(out2.getvalue())
        self.assertTrue(acq["ok"])
        self.assertEqual(acq["run_id"], "202")  # newer idle worker among cross-org borrow tier
        self.assertEqual(acq["affinity_tier"], "cross_org_borrow")
        self.assertEqual(acq["registry_repo"], "OrgB/repo-b")
        self.assertEqual(acq["worker_repo"], "OrgB/ci-worker")
        self.assertTrue(acq["needs_repo_switch"])

        # 3. acquire --pools ... --target-repo OrgA/repo-a (active hit -> needs_repo_switch=False)
        out3 = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "list_pool_sessions", side_effect=fake_list),
            mock.patch.object(
                client,
                "call_bridge",
                return_value=(json.dumps({"ok": True, "lease_owner": "agent-y"}).encode("utf-8"), "application/json"),
            ),
            redirect_stdout(out3),
        ):
            rc3 = client.main(
                ["--pools", "OrgA/repo-a,OrgB/repo-b", "acquire", "--owner", "agent-y", "--target-repo", "OrgA/repo-a"]
            )
        self.assertEqual(rc3, 0)
        acq3 = json.loads(out3.getvalue())
        self.assertEqual(acq3["run_id"], "101")
        self.assertEqual(acq3["affinity_tier"], "active_hit")
        self.assertEqual(acq3["registry_repo"], "OrgA/repo-a")
        self.assertFalse(acq3["needs_repo_switch"])

    def test_cli_switch_repo_and_sync_with_target_repo(self) -> None:
        fake_hs = {"run_id": "555", "session_id": "s-555", "registry_repo": "OrgA/repo-a", "transport": "cloudflared"}
        recorded: list[tuple[str, str, dict | None]] = []

        def fake_call(hs, method, path, *, repo="", gh_token="", payload=None, timeout=120):
            recorded.append((method, path, payload))
            return json.dumps({"ok": True, "path": path}).encode("utf-8"), "application/json"

        # 1. switch-repo
        out = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "fetch_handshake", return_value=fake_hs),
            mock.patch.object(client, "call_bridge", side_effect=fake_call),
            redirect_stdout(out),
        ):
            rc = client.main(
                ["--repo", "OrgA/repo-a", "--run-id", "555", "switch-repo", "--target-repo", "OrgB/repo-b", "--ref", "main"]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(recorded[-1], ("POST", "/repo/switch", {"repo": "OrgB/repo-b", "ref": "main"}))

        # 2. sync git_ref --target-repo
        out2 = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "fetch_handshake", return_value=fake_hs),
            mock.patch.object(client, "call_bridge", side_effect=fake_call),
            redirect_stdout(out2),
        ):
            rc2 = client.main(
                [
                    "--repo",
                    "OrgA/repo-a",
                    "--run-id",
                    "555",
                    "sync",
                    "git_ref",
                    "--target-repo",
                    "OrgB/repo-b",
                    "--ref",
                    "feat/x",
                ]
            )
        self.assertEqual(rc2, 0)
        self.assertEqual(
            recorded[-1],
            (
                "POST",
                "/sync",
                {"action": "git_ref", "ref": "feat/x", "base_ref": "main", "check_only": False, "repo": "OrgB/repo-b"},
            ),
        )

    def test_cli_dispatch_dry_run_and_live_dispatch(self) -> None:
        fake_loads = [
            {"worker_repo": "OrgA/ci-worker", "in_progress": 4, "queued": 1, "active_total": 5, "ok": True},
            {"worker_repo": "OrgB/ci-worker", "in_progress": 1, "queued": 0, "active_total": 1, "ok": True},
        ]

        # 1. --dry-run does NOT invoke dispatch_live_desktop
        out_dry = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "query_worker_loads", return_value=fake_loads),
            mock.patch.object(client, "dispatch_live_desktop") as mock_disp,
            redirect_stdout(out_dry),
        ):
            rc = client.main(
                [
                    "dispatch",
                    "--workers",
                    "OrgA/ci-worker,OrgB/ci-worker",
                    "--os",
                    "linux",
                    "--target-repo",
                    "OrgA/app",
                    "--dry-run",
                ]
            )
        self.assertEqual(rc, 0)
        mock_disp.assert_not_called()
        dry_json = json.loads(out_dry.getvalue())
        self.assertEqual(dry_json["selected_worker"], "OrgB/ci-worker")
        self.assertEqual(dry_json["selected_active_total"], 1)
        self.assertFalse(dry_json["dispatched"])

        # 2. Non-dry-run invokes dispatch_live_desktop with expected inputs
        out_live = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "query_worker_loads", return_value=fake_loads),
            mock.patch.object(client, "_gh_json", return_value=None) as mock_gh,
            redirect_stdout(out_live),
        ):
            rc2 = client.main(
                [
                    "dispatch",
                    "--workers",
                    "OrgA/ci-worker,OrgB/ci-worker",
                    "--os",
                    "windows",
                    "--desktop",
                    "true",
                    "--idle-timeout",
                    "30",
                    "--target-repo",
                    "OrgA/app",
                ]
            )
        self.assertEqual(rc2, 0)
        live_json = json.loads(out_live.getvalue())
        self.assertTrue(live_json["dispatched"])
        self.assertEqual(live_json["selected_worker"], "OrgB/ci-worker")
        self.assertEqual(live_json["inputs"]["os_mode"], "windows")
        self.assertEqual(live_json["inputs"]["enable_desktop"], "true")
        self.assertEqual(live_json["inputs"]["idle_timeout_minutes"], "30")
        self.assertEqual(mock_gh.call_count, 1)
        self.assertEqual(mock_gh.call_args[0][0], "POST")
        self.assertIn("/repos/OrgB/ci-worker/actions/workflows/live-desktop.yml/dispatches", mock_gh.call_args[0][1])

        # 3. dispatch without --workers or --federated loads PENGJ_REPOS_YAML and honors its per_org_soft_limit
        with tempfile.TemporaryDirectory(prefix="test_fed_disp_") as td:
            cfg_path = os.path.join(td, "repos.yaml")
            Path(cfg_path).write_text(
                "federation_pool:\n  per_org_soft_limit: 9\n  worker_repos: [OrgA/ci-worker, OrgB/ci-worker]\n",
                encoding="utf-8",
            )
            out_cfg = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"PENGJ_REPOS_YAML": cfg_path}, clear=False),
                mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
                mock.patch.object(client, "query_worker_loads", return_value=fake_loads),
                redirect_stdout(out_cfg),
            ):
                rc3 = client.main(["dispatch", "--dry-run"])
            self.assertEqual(rc3, 0)
            cfg_json = json.loads(out_cfg.getvalue())
            self.assertEqual(cfg_json["soft_limit"], 9)

    def test_workflow_exports_federated_env_vars_in_run_and_cleanup_steps(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "live-desktop.yml").read_text(encoding="utf-8")
        self.assertEqual(wf.count("LIVE_DESKTOP_WORKER_REPO: ${{ github.repository }}"), 4)
        self.assertEqual(
            wf.count("POOL_REGISTRY_REPO: ${{ vars.POOL_REGISTRY_REPO || secrets.POOL_REGISTRY_REPO || '' }}"), 4
        )


    def test_workflow_provisions_headless_linux_lavapipe_without_xvfb_or_openbox(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "live-desktop.yml").read_text(encoding="utf-8")
        marker = "- name: Provision lightweight Mesa Lavapipe Vulkan ICD (Linux headless)"
        self.assertIn(marker, wf)
        step_section = wf.split(marker, 1)[1].split("- name: ", 1)[0]
        self.assertIn("needs.resolve.outputs.os_mode == 'linux' && needs.resolve.outputs.enable_desktop == 'false'", step_section)
        self.assertIn("mesa-vulkan-drivers", step_section)
        self.assertIn("VK_ICD_FILENAMES=${LVP_ICD}", step_section)
        self.assertIn("VK_DRIVER_FILES=${LVP_ICD}", step_section)
        self.assertNotIn("Xvfb", step_section)
        self.assertNotIn("openbox", step_section)


class TestAcquireAutoDispatch(unittest.TestCase):
    def _make_worker(
        self,
        run_id: str,
        *,
        os_mode: str = "windows",
        desktop: bool = True,
        pool_state: str = "idle",
        repo: str = "DuntingProject/dunting",
        worker_repo: str = "ChahuProject/ci-worker",
        registry_repo: str = "ChahuProject/chahu-render-debugger",
    ) -> dict:
        return {
            "run_id": run_id,
            "session_id": f"s-{run_id}",
            "registry_repo": registry_repo,
            "pool_state": pool_state,
            "created_at": int(time.time()) - 1000 + int(run_id),
            "capabilities": {
                "os": os_mode,
                "desktop": desktop,
                "repo": repo,
                "home_repo": repo,
                "worker_repo": worker_repo,
                "warm_repos": [repo],
            },
        }

    def test_acquire_hits_existing_idle_worker_without_auto_dispatch(self) -> None:
        existing = self._make_worker("501", os_mode="windows", desktop=True)
        out = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "list_pool_sessions", side_effect=lambda r, t: [existing] if r == "DuntingProject/dunting" else []),
            mock.patch.object(
                client,
                "call_bridge",
                return_value=(json.dumps({"ok": True, "lease_owner": "qa-1"}).encode("utf-8"), "application/json"),
            ),
            mock.patch.object(client, "query_worker_loads") as mock_loads,
            mock.patch.object(client, "dispatch_live_desktop") as mock_disp,
            redirect_stdout(out),
        ):
            rc = client.main(
                [
                    "--pools",
                    "DuntingProject/dunting,ChahuProject/chahu-render-debugger",
                    "acquire",
                    "--owner",
                    "qa-1",
                    "--os",
                    "windows",
                    "--desktop",
                    "true",
                ]
            )
        self.assertEqual(rc, 0)
        mock_loads.assert_not_called()
        mock_disp.assert_not_called()
        parsed = json.loads(out.getvalue())
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["run_id"], "501")
        self.assertFalse(parsed["auto_dispatched"])

    def test_acquire_no_auto_dispatch_fails_fast_without_dispatching(self) -> None:
        out = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "list_pool_sessions", return_value=[]),
            mock.patch.object(client, "query_worker_loads") as mock_loads,
            mock.patch.object(client, "dispatch_live_desktop") as mock_disp,
            redirect_stdout(out),
        ):
            rc = client.main(
                [
                    "--pools",
                    "DuntingProject/dunting,ChahuProject/chahu-render-debugger",
                    "acquire",
                    "--owner",
                    "qa-fast-fail",
                    "--os",
                    "windows",
                    "--desktop",
                    "true",
                    "--no-auto-dispatch",
                ]
            )
        self.assertEqual(rc, 1)
        mock_loads.assert_not_called()
        mock_disp.assert_not_called()
        parsed = json.loads(out.getvalue())
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["error"], "No matching idle worker available to acquire.")

    def test_acquire_auto_dispatches_least_loaded_org_and_polls_until_ready(self) -> None:
        fake_loads = [
            {"worker_repo": "DuntingProject/ci-worker", "in_progress": 5, "queued": 1, "active_total": 6, "ok": True},
            {"worker_repo": "ChahuProject/ci-worker", "in_progress": 1, "queued": 0, "active_total": 1, "ok": True},
            {"worker_repo": "pengjiaxusz/ci-worker", "in_progress": 3, "queued": 0, "active_total": 3, "ok": True},
        ]
        ready_worker = self._make_worker(
            "777",
            os_mode="windows",
            desktop=True,
            repo="ChahuProject/chahu-render-debugger",
            worker_repo="ChahuProject/ci-worker",
            registry_repo="ChahuProject/chahu-render-debugger",
        )
        # Discovery sequence: initial empty -> poll 1 empty -> poll 2 worker ready
        discover_calls = [0]

        def fake_discover(repos: list[str], token: str) -> list[dict]:
            discover_calls[0] += 1
            if discover_calls[0] < 3:
                return []
            return [ready_worker]

        clock = [1000.0]

        def fake_monotonic() -> float:
            return clock[0]

        slept: list[float] = []

        def fake_sleep(sec: float) -> None:
            slept.append(sec)
            clock[0] += sec

        out = io.StringIO()
        err = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "_discover_pool_sessions", side_effect=fake_discover),
            mock.patch.object(client, "query_worker_loads", return_value=fake_loads) as mock_loads,
            mock.patch.object(
                client,
                "dispatch_live_desktop",
                return_value={"worker_repo": "ChahuProject/ci-worker", "inputs": {}},
            ) as mock_disp,
            mock.patch.object(
                client,
                "call_bridge",
                return_value=(json.dumps({"ok": True, "lease_owner": "qa-auto"}).encode("utf-8"), "application/json"),
            ),
            mock.patch.object(client, "check_dispatched_run_status", return_value={"id": 1, "status": "in_progress", "conclusion": ""}),
            mock.patch.object(client.time, "monotonic", side_effect=fake_monotonic),
            mock.patch.object(client.time, "sleep", side_effect=fake_sleep),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = client.main(
                [
                    "--pools",
                    "DuntingProject/dunting,ChahuProject/chahu-render-debugger,pengjiaxusz/pengj-cloud-agent",
                    "acquire",
                    "--owner",
                    "qa-auto",
                    "--os",
                    "windows",
                    "--desktop",
                    "true",
                    "--target-repo",
                    "DuntingProject/dunting",
                    "--workers",
                    "DuntingProject/ci-worker,ChahuProject/ci-worker,pengjiaxusz/ci-worker",
                    "--idle-timeout",
                    "10",  # should clamp to >= 15
                    "--wait-timeout",
                    "120",
                    "--poll-interval",
                    "5",
                ]
            )
        self.assertEqual(rc, 0)
        mock_loads.assert_called_once()
        mock_disp.assert_called_once_with(
            "ChahuProject/ci-worker",
            "ghp_test",
            os_mode="windows",
            enable_desktop="true",
            idle_timeout_minutes=15,
            transport="auto",
        )
        self.assertEqual(slept, [5.0, 5.0])
        parsed = json.loads(out.getvalue())
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["run_id"], "777")
        self.assertTrue(parsed["auto_dispatched"])
        self.assertEqual(parsed["dispatched_worker_repo"], "ChahuProject/ci-worker")
        self.assertTrue(parsed["needs_repo_switch"])
        self.assertIn("auto-dispatched ChahuProject/ci-worker", err.getvalue())

    def test_acquire_auto_dispatch_rejects_when_all_orgs_at_soft_limit(self) -> None:
        full_loads = [
            {"worker_repo": "DuntingProject/ci-worker", "in_progress": 18, "queued": 0, "active_total": 18, "ok": True},
            {"worker_repo": "ChahuProject/ci-worker", "in_progress": 17, "queued": 2, "active_total": 19, "ok": True},
            {"worker_repo": "pengjiaxusz/ci-worker", "in_progress": 18, "queued": 1, "active_total": 19, "ok": True},
        ]
        out = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "_discover_pool_sessions", return_value=[]),
            mock.patch.object(client, "query_worker_loads", return_value=full_loads),
            mock.patch.object(client, "dispatch_live_desktop") as mock_disp,
            redirect_stdout(out),
        ):
            rc = client.main(
                [
                    "--pools",
                    "DuntingProject/dunting,ChahuProject/chahu-render-debugger",
                    "acquire",
                    "--owner",
                    "qa-full",
                    "--os",
                    "linux",
                    "--workers",
                    "DuntingProject/ci-worker,ChahuProject/ci-worker,pengjiaxusz/ci-worker",
                    "--soft-limit",
                    "18",
                    "--wait-timeout",
                    "300",
                ]
            )
        self.assertEqual(rc, 1)
        mock_disp.assert_not_called()
        parsed = json.loads(out.getvalue())
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["reason"], "soft_limit_reached")
        self.assertFalse(parsed["auto_dispatched"])
        self.assertEqual(parsed["soft_limit"], 18)
        self.assertEqual(parsed["wait_timeout"], 300)
        self.assertEqual(parsed["loads"], full_loads)

    def test_acquire_auto_dispatch_returns_structured_timeout_error(self) -> None:
        fake_loads = [
            {"worker_repo": "DuntingProject/ci-worker", "in_progress": 2, "queued": 0, "active_total": 2, "ok": True},
            {"worker_repo": "ChahuProject/ci-worker", "in_progress": 0, "queued": 0, "active_total": 0, "ok": True},
        ]
        clock = [500.0]

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(sec: float) -> None:
            clock[0] += sec

        out = io.StringIO()
        err = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "_discover_pool_sessions", return_value=[]),
            mock.patch.object(client, "query_worker_loads", return_value=fake_loads),
            mock.patch.object(
                client,
                "dispatch_live_desktop",
                return_value={"worker_repo": "ChahuProject/ci-worker", "inputs": {}},
            ) as mock_disp,
            mock.patch.object(client, "check_dispatched_run_status", return_value={"id": 2, "status": "queued", "conclusion": ""}),
            mock.patch.object(client.time, "monotonic", side_effect=fake_monotonic),
            mock.patch.object(client.time, "sleep", side_effect=fake_sleep),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = client.main(
                [
                    "--pools",
                    "DuntingProject/dunting,ChahuProject/chahu-render-debugger",
                    "acquire",
                    "--owner",
                    "qa-timeout",
                    "--os",
                    "windows",
                    "--desktop",
                    "true",
                    "--workers",
                    "DuntingProject/ci-worker,ChahuProject/ci-worker",
                    "--wait-timeout",
                    "12",
                    "--poll-interval",
                    "5",
                ]
            )
        self.assertEqual(rc, 1)
        mock_disp.assert_called_once()
        parsed = json.loads(out.getvalue())
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["reason"], "wait_timeout")
        self.assertTrue(parsed["auto_dispatched"])
        self.assertEqual(parsed["dispatched_worker_repo"], "ChahuProject/ci-worker")
        self.assertEqual(parsed["wait_timeout"], 12)
        self.assertEqual(parsed["loads"], fake_loads)
        self.assertIn("Timed out after 12s", parsed["error"])

    def test_acquire_auto_dispatch_defaults_and_arg_parsing(self) -> None:
        # Verify default --auto-dispatch=True and --wait-timeout=360 via explicit dispatch + immediate timeout=0
        fake_loads = [
            {"worker_repo": "DuntingProject/ci-worker", "in_progress": 0, "queued": 0, "active_total": 0, "ok": True},
        ]
        captured_kwargs: dict = {}

        def fake_auto(**kwargs):
            captured_kwargs.update(kwargs)
            return 0, {"ok": True, "run_id": "999", "auto_dispatched": True, "dispatched_worker_repo": "DuntingProject/ci-worker"}

        out = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "_discover_pool_sessions", return_value=[]),
            mock.patch.object(client, "auto_dispatch_and_acquire", side_effect=fake_auto),
            redirect_stdout(out),
        ):
            rc = client.main(
                [
                    "--pools",
                    "DuntingProject/dunting",
                    "acquire",
                    "--owner",
                    "qa-defaults",
                    "--workers",
                    "DuntingProject/ci-worker",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(captured_kwargs["wait_timeout_sec"], 360)
        self.assertEqual(captured_kwargs["poll_interval_sec"], client.DEFAULT_AUTO_DISPATCH_POLL_INTERVAL_SEC)
        self.assertGreaterEqual(captured_kwargs["idle_timeout_minutes"], 15)
        self.assertEqual(captured_kwargs["worker_repos"], ["DuntingProject/ci-worker"])
        self.assertTrue(json.loads(out.getvalue())["auto_dispatched"])


    def test_query_worker_loads_detects_blackhole_and_select_demotes_it(self) -> None:
        calls: list[str] = []

        def fake_gh(method: str, url: str, token: str, **kwargs):
            calls.append(url)
            if "OrgBlackhole/ci-worker" in url:
                return {
                    "workflow_runs": [
                        {
                            "status": "completed",
                            "conclusion": "failure",
                            "created_at": "2026-12-12T10:00:00Z",
                            "updated_at": "2026-12-12T10:00:12Z",
                        },
                        {
                            "status": "completed",
                            "conclusion": "failure",
                            "created_at": "2026-12-12T09:50:00Z",
                            "updated_at": "2026-12-12T09:50:18Z",
                        },
                    ]
                }
            if "OrgHealthy/ci-worker" in url:
                return {
                    "workflow_runs": [
                        {"status": "in_progress"},
                        {"status": "in_progress"},
                        {"status": "in_progress"},
                        {"status": "in_progress"},
                        {"status": "queued"},
                        {
                            "status": "completed",
                            "conclusion": "failure",
                            "created_at": "2026-12-12T10:00:00Z",
                            "updated_at": "2026-12-12T10:05:00Z",  # 300s -> not fast fail
                        },
                        {
                            "status": "completed",
                            "conclusion": "success",
                            "created_at": "2026-12-12T09:00:00Z",
                            "updated_at": "2026-12-12T09:20:00Z",
                        },
                    ]
                }
            return {"workflow_runs": []}

        with mock.patch.object(client, "_gh_json", side_effect=fake_gh):
            loads = client.query_worker_loads(["OrgBlackhole/ci-worker", "OrgHealthy/ci-worker"], "ghp_test")
        # 1 REST call per worker repo instead of 3
        self.assertEqual(len(calls), 2)

        by_repo = {item["worker_repo"]: item for item in loads}
        self.assertTrue(by_repo["OrgBlackhole/ci-worker"]["blackhole_suspected"])
        self.assertEqual(by_repo["OrgBlackhole/ci-worker"]["active_total"], 0)
        self.assertFalse(by_repo["OrgHealthy/ci-worker"]["blackhole_suspected"])
        self.assertEqual(by_repo["OrgHealthy/ci-worker"]["active_total"], 5)

        # Even though OrgBlackhole has 0 load, select_dispatch_worker picks OrgHealthy (load=5)
        chosen = client.select_dispatch_worker(loads, target_repo="OrgBlackhole/app", soft_limit=18)
        self.assertEqual(chosen["worker_repo"], "OrgHealthy/ci-worker")

        # Only when NO non-blackhole healthy repo exists does it fall back to blackhole repo
        chosen_fallback = client.select_dispatch_worker(
            [by_repo["OrgBlackhole/ci-worker"]], target_repo="OrgBlackhole/app", soft_limit=18
        )
        self.assertEqual(chosen_fallback["worker_repo"], "OrgBlackhole/ci-worker")

    def test_acquire_auto_dispatch_fast_fails_and_falls_back_to_next_healthy_org(self) -> None:
        loads = [
            {
                "worker_repo": "OrgA/ci-worker",
                "in_progress": 0,
                "queued": 0,
                "active_total": 0,
                "blackhole_suspected": False,
                "ok": True,
            },
            {
                "worker_repo": "OrgB/ci-worker",
                "in_progress": 2,
                "queued": 0,
                "active_total": 2,
                "blackhole_suspected": False,
                "ok": True,
            },
        ]
        ready_b = self._make_worker(
            "888",
            os_mode="windows",
            desktop=True,
            repo="OrgB/app",
            worker_repo="OrgB/ci-worker",
            registry_repo="OrgB/app",
        )
        dispatched_order: list[str] = []

        def fake_dispatch(worker_repo: str, token: str, **kwargs) -> dict:
            dispatched_order.append(worker_repo)
            return {"worker_repo": worker_repo, "inputs": kwargs}

        def fake_check_run(worker_repo: str, token: str, *, dispatched_after_epoch: float, skew_sec: float = 10.0):
            if worker_repo == "OrgA/ci-worker":
                return {
                    "id": 90001,
                    "status": "completed",
                    "conclusion": "failure",
                    "html_url": "https://github.com/OrgA/ci-worker/actions/runs/90001",
                }
            return {"id": 90002, "status": "in_progress", "conclusion": ""}

        discover_calls = [0]

        def fake_discover(repos: list[str], token: str) -> list[dict]:
            discover_calls[0] += 1
            # Poll 1 (while waiting on OrgA): empty -> triggers fast-fail & fallback to OrgB
            # Poll 2 (while waiting on OrgB): ready_b appears
            if discover_calls[0] >= 2:
                return [ready_b]
            return []

        clock = [1000.0]

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(sec: float) -> None:
            clock[0] += sec

        err = io.StringIO()
        with (
            mock.patch.object(client, "query_worker_loads", return_value=loads),
            mock.patch.object(client, "dispatch_live_desktop", side_effect=fake_dispatch),
            mock.patch.object(client, "check_dispatched_run_status", side_effect=fake_check_run),
            mock.patch.object(client, "_discover_pool_sessions", side_effect=fake_discover),
            mock.patch.object(
                client,
                "call_bridge",
                return_value=(json.dumps({"ok": True, "lease_owner": "qa-fb"}).encode("utf-8"), "application/json"),
            ),
            mock.patch.object(client.time, "monotonic", side_effect=fake_monotonic),
            mock.patch.object(client.time, "sleep", side_effect=fake_sleep),
            redirect_stderr(err),
        ):
            rc, res = client.auto_dispatch_and_acquire(
                registry_repos=["OrgA/app", "OrgB/app"],
                worker_repos=["OrgA/ci-worker", "OrgB/ci-worker"],
                gh_token="ghp_test",
                payload={"owner": "qa-fb", "lease_ttl_sec": 1800, "capabilities": {"os": "windows", "desktop": True}},
                target_repo="OrgA/app",
                os_mode="windows",
                desktop="true",
                wait_timeout_sec=120,
                poll_interval_sec=5,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(dispatched_order, ["OrgA/ci-worker", "OrgB/ci-worker"])
        self.assertTrue(res["ok"])
        self.assertTrue(res["auto_dispatched"])
        self.assertEqual(res["dispatched_worker_repo"], "OrgB/ci-worker")
        self.assertEqual(res["run_id"], "888")
        self.assertEqual(len(res["fallback_attempts"]), 1)
        self.assertEqual(res["fallback_attempts"][0]["worker_repo"], "OrgA/ci-worker")
        self.assertEqual(res["fallback_attempts"][0]["reason"], "run_failed")
        self.assertEqual(res["fallback_attempts"][0]["conclusion"], "failure")

    def test_acquire_auto_dispatch_fast_fails_when_all_orgs_exhausted(self) -> None:
        loads = [
            {"worker_repo": "OrgA/ci-worker", "active_total": 0, "blackhole_suspected": False, "ok": True},
            {"worker_repo": "OrgB/ci-worker", "active_total": 1, "blackhole_suspected": False, "ok": True},
        ]
        clock = [2000.0]

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(sec: float) -> None:
            clock[0] += sec

        err = io.StringIO()
        with (
            mock.patch.object(client, "query_worker_loads", return_value=loads),
            mock.patch.object(client, "dispatch_live_desktop", return_value={"worker_repo": "x", "inputs": {}}),
            mock.patch.object(
                client,
                "check_dispatched_run_status",
                return_value={"id": 123, "status": "completed", "conclusion": "cancelled", "html_url": ""},
            ),
            mock.patch.object(client, "_discover_pool_sessions", return_value=[]),
            mock.patch.object(client.time, "monotonic", side_effect=fake_monotonic),
            mock.patch.object(client.time, "sleep", side_effect=fake_sleep),
            redirect_stderr(err),
        ):
            rc, res = client.auto_dispatch_and_acquire(
                registry_repos=["OrgA/app", "OrgB/app"],
                worker_repos=["OrgA/ci-worker", "OrgB/ci-worker"],
                gh_token="ghp_test",
                payload={"owner": "qa-all-fail", "lease_ttl_sec": 1800, "capabilities": {}},
                wait_timeout_sec=360,
                poll_interval_sec=5,
            )

        self.assertEqual(rc, 1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "all_workers_failed")
        self.assertEqual([a["worker_repo"] for a in res["fallback_attempts"]], ["OrgA/ci-worker", "OrgB/ci-worker"])
        # Exited fast (10s elapsed) instead of burning full 360s wait_timeout
        self.assertLess(clock[0] - 2000.0, 30.0)

    def test_try_acquire_skips_unreachable_zombie_and_enforces_strict_deadline(self) -> None:
        zombie = self._make_worker("601", os_mode="windows", desktop=True)
        healthy = self._make_worker("602", os_mode="windows", desktop=True)
        ranked = [(0, "active_hit", zombie), (0, "active_hit", healthy)]

        recorded_timeouts: list[int] = []
        clock = [3000.0]

        def fake_monotonic() -> float:
            return clock[0]

        def fake_call(hs, method, path, *, repo="", gh_token="", payload=None, timeout=120):
            recorded_timeouts.append(timeout)
            if hs["run_id"] == "601":
                clock[0] += timeout
                raise TimeoutError("cloudflared tunnel dead")
            return json.dumps({"ok": True, "lease_owner": "qa-zombie-skip"}).encode("utf-8"), "application/json"

        skip_map: dict[str, float] = {}
        err = io.StringIO()
        with (
            mock.patch.object(client, "call_bridge", side_effect=fake_call),
            mock.patch.object(client.time, "monotonic", side_effect=fake_monotonic),
            redirect_stderr(err),
        ):
            res = client._try_acquire_candidates(
                ranked,
                registry_repos=["ChahuProject/chahu-render-debugger"],
                payload={"owner": "qa-zombie-skip"},
                target_repo="DuntingProject/dunting",
                gh_token="ghp_test",
                deadline=3020.0,
                probe_timeout_sec=12,
                zombie_skip_until=skip_map,
            )

        self.assertIsNotNone(res)
        self.assertEqual(res["run_id"], "602")
        # Zombie got capped short timeout (12s); healthy got remaining deadline (8s)
        self.assertEqual(recorded_timeouts, [12, 8])
        self.assertIn("601", skip_map)
        self.assertGreater(skip_map["601"], clock[0])

        # Second scenario: deadline already exhausted after zombie probe -> stops immediately without probing second node
        recorded_timeouts_2: list[int] = []
        clock[0] = 4000.0

        def fake_call_exhaust(hs, method, path, *, repo="", gh_token="", payload=None, timeout=120):
            recorded_timeouts_2.append(timeout)
            clock[0] += timeout
            raise urllib.error.URLError("connection refused")

        with (
            mock.patch.object(client, "call_bridge", side_effect=fake_call_exhaust),
            mock.patch.object(client.time, "monotonic", side_effect=fake_monotonic),
            redirect_stderr(io.StringIO()),
        ):
            res2 = client._try_acquire_candidates(
                ranked,
                registry_repos=["ChahuProject/chahu-render-debugger"],
                payload={"owner": "qa-deadline"},
                target_repo="DuntingProject/dunting",
                gh_token="ghp_test",
                deadline=4007.0,
                probe_timeout_sec=15,
            )

        self.assertIsNone(res2)
        # First probe capped to remaining 7s; second candidate skipped because deadline reached
        self.assertEqual(recorded_timeouts_2, [7])
        self.assertEqual(clock[0], 4007.0)



class TestLifetimeGuardTargetRepoFilterAndDevboxProvisioning(unittest.TestCase):
    def test_compute_remaining_lifetime_sec_variants(self) -> None:
        now = 2_000_000.0
        self.assertEqual(
            client.compute_remaining_lifetime_sec({"created_at": int(now) - 3600}, now=now),
            16200,
        )
        self.assertEqual(
            client.compute_remaining_lifetime_sec(
                {"started_at": int(now) - 100, "created_at": int(now) - 5000, "max_duration_sec": 1000},
                now=now,
            ),
            900,
        )
        self.assertEqual(
            client.compute_remaining_lifetime_sec({"created_at": int(now) - 25000}, now=now),
            0,
        )
        self.assertEqual(
            client.compute_remaining_lifetime_sec({"created_at": int(now), "max_duration_reached": True}, now=now),
            0,
        )
        self.assertEqual(
            client.compute_remaining_lifetime_sec({"remaining_lifetime_sec": 1234}, now=now),
            1234,
        )
        self.assertIsNone(client.compute_remaining_lifetime_sec({"pool_state": "idle"}, now=now))

    def test_acquire_filters_expiring_workers_by_default_flag_and_env(self) -> None:
        now = time.time()
        expiring = {
            "run_id": "exp-1",
            "session_id": "s-exp-1",
            "registry_repo": "OrgA/repo-a",
            "pool_state": "idle",
            "created_at": int(now) - (19800 - 600),
            "max_duration_sec": 19800,
            "capabilities": {"os": "linux", "desktop": False, "repo": "OrgA/repo-a", "warm_repos": ["OrgA/repo-a"]},
        }
        healthy = {
            "run_id": "ok-1",
            "session_id": "s-ok-1",
            "registry_repo": "OrgB/repo-b",
            "pool_state": "idle",
            "created_at": int(now) - (19800 - 10000),
            "max_duration_sec": 19800,
            "capabilities": {"os": "linux", "desktop": False, "repo": "OrgB/repo-b", "warm_repos": ["OrgB/repo-b"]},
        }

        ranked = client.rank_acquire_candidates([expiring, healthy], target_repo="OrgA/repo-a", now=now)
        self.assertEqual([s["run_id"] for _, _, s in ranked], ["ok-1"])

        ranked_all = client.rank_acquire_candidates(
            [expiring, healthy], target_repo="OrgA/repo-a", min_lifetime_sec=0, now=now
        )
        self.assertEqual([s["run_id"] for _, _, s in ranked_all], ["exp-1", "ok-1"])

        out = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "_init_client_token_provider", return_value=None),
            mock.patch.object(client, "list_pool_sessions", return_value=[expiring]),
            redirect_stdout(out),
        ):
            rc = client.main(
                ["--repo", "OrgA/repo-a", "acquire", "--owner", "agent-1", "--no-auto-dispatch"]
            )
        self.assertEqual(rc, 1)

        out2 = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "_init_client_token_provider", return_value=None),
            mock.patch.object(client, "list_pool_sessions", return_value=[expiring]),
            mock.patch.object(
                client,
                "call_bridge",
                return_value=(json.dumps({"ok": True, "lease_owner": "agent-1"}).encode("utf-8"), "application/json"),
            ),
            redirect_stdout(out2),
        ):
            rc2 = client.main(
                [
                    "--repo",
                    "OrgA/repo-a",
                    "acquire",
                    "--owner",
                    "agent-1",
                    "--min-lifetime-sec",
                    "300",
                    "--no-auto-dispatch",
                ]
            )
        self.assertEqual(rc2, 0)
        acq = json.loads(out2.getvalue())
        self.assertEqual(acq["run_id"], "exp-1")
        self.assertIsNotNone(acq.get("remaining_lifetime_sec"))
        self.assertGreater(acq["remaining_lifetime_sec"], 500)
        self.assertLessEqual(acq["remaining_lifetime_sec"], 600)

        out3 = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"DEVBOX_MIN_LIFETIME_SEC": "12000"}),
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "_init_client_token_provider", return_value=None),
            mock.patch.object(client, "list_pool_sessions", return_value=[healthy]),
            redirect_stdout(out3),
        ):
            rc3 = client.main(
                ["--repo", "OrgB/repo-b", "acquire", "--owner", "agent-1", "--no-auto-dispatch"]
            )
        self.assertEqual(rc3, 1)

    def test_pool_list_exposes_remaining_lifetime_and_supports_target_repo_filter(self) -> None:
        now = int(time.time())
        sessions = [
            {
                "run_id": "101",
                "session_id": "s-101",
                "registry_repo": "OrgA/repo-a",
                "pool_state": "idle",
                "created_at": now - 1800,
                "max_duration_sec": 19800,
                "capabilities": {
                    "os": "linux",
                    "desktop": False,
                    "repo": "OrgA/repo-a",
                    "home_repo": "OrgA/repo-a",
                    "warm_repos": ["OrgA/repo-a"],
                },
            },
            {
                "run_id": "202",
                "session_id": "s-202",
                "registry_repo": "OrgB/repo-b",
                "pool_state": "idle",
                "created_at": now - 19000,
                "max_duration_sec": 19800,
                "capabilities": {
                    "os": "linux",
                    "desktop": False,
                    "repo": "OrgB/repo-b",
                    "home_repo": "OrgB/repo-b",
                    "warm_repos": ["OrgB/repo-b", "OrgC/shared"],
                },
            },
        ]

        out = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "_init_client_token_provider", return_value=None),
            mock.patch.object(client, "list_federated_pool_sessions", return_value=sessions),
            redirect_stdout(out),
        ):
            rc = client.main(
                ["--pools", "OrgA/repo-a,OrgB/repo-b", "pool-list", "--target-repo", "orgc/shared"]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["count"], 1)
        w = data["workers"][0]
        self.assertEqual(w["run_id"], "202")
        self.assertGreater(w["remaining_lifetime_sec"], 700)
        self.assertLessEqual(w["remaining_lifetime_sec"], 800)

        out2 = io.StringIO()
        with (
            mock.patch.object(client, "load_gh_token", return_value="ghp_test"),
            mock.patch.object(client, "_init_client_token_provider", return_value=None),
            mock.patch.object(client, "list_pool_sessions", return_value=[sessions[0]]) as mock_list,
            redirect_stdout(out2),
        ):
            rc2 = client.main(["pool-list", "--target-repo", "OrgA/repo-a"])
        self.assertEqual(rc2, 0)
        mock_list.assert_called_once_with("OrgA/repo-a", "ghp_test")
        data2 = json.loads(out2.getvalue())
        self.assertEqual(data2["count"], 1)
        self.assertEqual(data2["workers"][0]["run_id"], "101")
        self.assertGreater(data2["workers"][0]["remaining_lifetime_sec"], 17900)

    def test_bridge_lifetime_prewarm_and_workflow_tooling_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = bridge.BridgeState(
                workspace_dir=tmp,
                target_repo="OrgA/repo-a",
                bearer_token="tok",
                idle_timeout_sec=1200,
                max_duration_sec=19800,
                enable_desktop=False,
            )
            meta = state.pool_metadata()
            self.assertIn("started_at", meta)
            self.assertGreater(meta["started_at"], 0)

            acq = state.pool_acquire({"owner": "agent-1", "lease_ttl_sec": 600})
            self.assertIn("remaining_lifetime_sec", acq)
            self.assertGreater(acq["remaining_lifetime_sec"], 19700)
            self.assertLessEqual(acq["remaining_lifetime_sec"], 19800)

            with mock.patch.object(bridge.subprocess, "run") as mock_run:
                self.assertFalse(state._prewarm_rust_toolchain())
                mock_run.assert_not_called()

            Path(tmp, "rust-toolchain.toml").write_text('[toolchain]\nchannel = "nightly"\n', encoding="utf-8")
            with (
                mock.patch.object(bridge.shutil, "which", return_value="/usr/bin/rustup"),
                mock.patch.object(
                    bridge.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(["rustup"], 0),
                ) as mock_run,
            ):
                self.assertTrue(state._prewarm_rust_toolchain())
                mock_run.assert_called_once()
                self.assertEqual(mock_run.call_args[0][0], ["/usr/bin/rustup", "show", "active-toolchain"])

            wf_text = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "live-desktop.yml").read_text(
                encoding="utf-8"
            )
            self.assertIn("Pre-warm target rust-toolchain.toml", wf_text)
            self.assertIn("rustup show active-toolchain", wf_text)
            self.assertIn("tool: cargo-nextest, just", wf_text)
            self.assertIn("Install pengj-templates-cli (Linux)", wf_text)
            self.assertIn("Install pengj-templates-cli (Windows)", wf_text)

if __name__ == "__main__":
    unittest.main()
