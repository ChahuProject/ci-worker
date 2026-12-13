"""Unit tests for GitHub REST API rate-limit reductions & GitHub App token provider."""
from __future__ import annotations

import io
import json
import os
import tempfile
import os
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import gh_app_token  # noqa: E402
import live_desktop_bridge as bridge  # noqa: E402
import live_desktop_client as client  # noqa: E402


class _FakeHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class _FakeResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None):
        self.status = status
        self._body = body
        self.headers = _FakeHeaders(headers or {})

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestRateLimitAndAppAuth(unittest.TestCase):
    def test_sensitive_env_strips_app_credentials(self):
        self.assertIn("TARGET_APP_ID", bridge.SENSITIVE_ENV_EXACT)
        self.assertIn("TARGET_APP_PRIVATE_KEY", bridge.SENSITIVE_ENV_EXACT)

    def test_compute_relay_poll_interval_backoff_and_quota_brake(self):
        self.assertAlmostEqual(bridge.compute_relay_poll_interval(1.5, 0.0), 1.5)
        self.assertAlmostEqual(bridge.compute_relay_poll_interval(1.5, 45.0), 5.0)
        self.assertAlmostEqual(bridge.compute_relay_poll_interval(1.5, 200.0), 15.0)
        self.assertAlmostEqual(bridge.compute_relay_poll_interval(1.5, 0.0, remaining=400), 15.0)
        self.assertAlmostEqual(bridge.compute_relay_poll_interval(1.5, 0.0, remaining=50), 60.0)

    def test_bridge_conditional_get_returns_304_without_body(self):
        captured = {}

        def fake_urlopen(req, timeout=30):
            captured["if_none_match"] = req.get_header("If-none-match")
            hdrs = _FakeHeaders({"ETag": '"abc123"', "X-RateLimit-Remaining": "4999"})
            raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", hdrs, io.BytesIO(b""))

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            status, data, etag, rl = bridge._gh_api_conditional(
                "GET",
                "https://api.github.com/repos/org/repo/releases/1/assets",
                "tok",
                etag='"abc123"',
            )
        self.assertEqual(captured["if_none_match"], '"abc123"')
        self.assertEqual(status, 304)
        self.assertIsNone(data)
        self.assertEqual(etag, '"abc123"')
        self.assertEqual(rl["remaining"], 4999)

    def test_client_call_bridge_uses_embedded_release_id_and_etag_304(self):
        calls = []

        def fake_gh_json(method, url, token, *, body=None, content_type="application/json"):
            calls.append((method, url))
            return {"id": 99}

        seq = [
            (304, None, '"e1"'),
            (200, [{"id": 77, "name": "resp-42-req1.json", "url": "https://api.github.com/assets/77"}], '"e2"'),
        ]
        cond_calls = []

        def fake_cond(method, url, token, *, etag=None, body=None, content_type="application/json"):
            cond_calls.append(etag)
            return seq.pop(0)

        class _FakeOpener:
            def open(self, req, timeout=60):
                return _FakeResponse(200, b'{"ok":true}')

        handshake = {
            "run_id": "42",
            "transport": "github-relay",
            "release_id": 12345,
            "upload_base": "https://uploads.github.com/repos/org/repo/releases/12345/assets",
        }
        with (
            mock.patch.object(client, "_gh_json", side_effect=fake_gh_json),
            mock.patch.object(client, "_gh_json_conditional", side_effect=fake_cond),
            mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),
            mock.patch("time.sleep", return_value=None),
            mock.patch("time.time", side_effect=[1000.0, 1000.0, 1001.0, 1002.0]),
            mock.patch("secrets.token_hex", return_value="req1"),
        ):
            # Force req_id match by patching f-string inputs via monkeypatching int(time.time()*1000) -> 1000000
            pass

        # Simpler deterministic test: match any resp-42-*.json
        seq2 = [
            (304, None, '"e1"'),
            (200, [{"id": 77, "name": "resp-42-1000000-abc.json", "url": "https://api.github.com/assets/77"}], '"e2"'),
        ]
        calls.clear()
        cond_calls.clear()
        with (
            mock.patch.object(client, "_gh_json", side_effect=fake_gh_json),
            mock.patch.object(client, "_gh_json_conditional", side_effect=lambda *a, **kw: (cond_calls.append(kw.get("etag")), seq2.pop(0))[1]),
            mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),
            mock.patch("time.sleep", return_value=None),
            mock.patch("time.time", side_effect=[1000.0, 1000.0, 1001.0, 1002.0, 1003.0]),
            mock.patch("secrets.token_hex", return_value="abc"),
        ):
            raw, ct = client.call_bridge(handshake, "GET", "/status", repo="org/repo", gh_token="tok", timeout=30)

        # Must NOT have called GET /releases?per_page=30 because release_id & upload_base were embedded
        self.assertFalse(any("/releases?per_page=30" in u for _, u in calls))
        self.assertEqual(cond_calls, [None, '"e1"'])
        self.assertEqual(raw, b'{"ok":true}')
        self.assertEqual(ct, "application/json")

    def test_token_provider_static_fallback_and_refresh(self):
        tp = gh_app_token.TokenProvider(static_token="ghp_static")
        self.assertFalse(tp.can_refresh)
        self.assertEqual(tp.get_token(), "ghp_static")

        with mock.patch.object(gh_app_token, "mint_installation_token", side_effect=["ghs_1", "ghs_2"]) as m:
            tp_app = gh_app_token.TokenProvider(
                app_id="12345",
                private_key_pem="-----BEGIN RSA PRIVATE KEY-----\nfake\n-----END RSA PRIVATE KEY-----",
                target_repo="DuntingProject/dunting",
                refresh_interval_sec=60,
            )
            self.assertTrue(tp_app.can_refresh)
            self.assertEqual(tp_app.get_token(), "ghs_1")
            self.assertEqual(tp_app.get_token(force_refresh=True), "ghs_2")
            self.assertEqual(m.call_count, 2)

    def test_live_desktop_workflow_defaults_to_auto_and_supports_app_token(self):
        wf = (ROOT / ".github" / "workflows" / "live-desktop.yml").read_text(encoding="utf-8")
        self.assertIn("default: 'auto'", wf)
        self.assertIn("actions/create-github-app-token@v2", wf)
        self.assertIn("secrets.TARGET_APP_ID", wf)
        self.assertIn("secrets.TARGET_APP_PRIVATE_KEY", wf)




class TestApiQuotaOptimizations(unittest.TestCase):
    """Verify 1-point GraphQL queries, federated batching, asset caching, and adaptive backoff."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env_patch = mock.patch.dict(os.environ, {"PENGJ_DEVBOX_CACHE_DIR": self._tmp.name})
        self._env_patch.start()
        client._GRAPHQL_RATE_LIMIT["remaining"] = None
        client._GRAPHQL_RATE_LIMIT["reset"] = None
        client._REST_RATE_LIMIT["remaining"] = None
        client._REST_RATE_LIMIT["reset"] = None
        client._REST_ETAG_CACHE.clear()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    @staticmethod
    def _estimate_graphql_points(query: str) -> int:
        import re
        # Conservative upper bound: product of nested (first/last: N) or sum <= 100 => 1 pt
        rel_m = re.search(r"releases\((?:first|last):\s*(\d+)", query)
        asset_m = re.search(r"releaseAssets\((?:first|last):\s*(\d+)", query)
        if rel_m and asset_m:
            nodes = int(rel_m.group(1)) + int(rel_m.group(1)) * int(asset_m.group(1))
        elif asset_m:
            nodes = int(asset_m.group(1))
        elif rel_m:
            nodes = int(rel_m.group(1))
        else:
            nodes = 1
        return max(1, (nodes + 99) // 100)

    def test_graphql_queries_strictly_cost_1_point(self) -> None:
        captured_queries: list[str] = []

        def fake_gh(method, url, token, *, body=None, content_type="application/json"):
            payload = json.loads(body.decode("utf-8"))
            captured_queries.append(payload["query"])
            if "node(id:" in payload["query"]:
                return {
                    "data": {
                        "rateLimit": {"remaining": 4999, "resetAt": "2099-01-01T00:00:00Z"},
                        "node": {
                            "id": "RE_1",
                            "databaseId": 101,
                            "isDraft": True,
                            "tagName": "ci-live-sessions",
                            "releaseAssets": {"nodes": [{"id": "RA_1", "name": "resp-1-a.json", "url": "https://example.com/a"}]},
                        },
                    }
                }
            return {
                "data": {
                    "rateLimit": {"remaining": 4998, "resetAt": "2099-01-01T00:00:00Z"},
                    "repository": {
                        "releases": {
                            "nodes": [
                                {
                                    "id": "RE_1",
                                    "databaseId": 101,
                                    "isDraft": True,
                                    "tagName": "ci-live-sessions",
                                    "releaseAssets": {"nodes": [{"id": "RA_1", "name": "session-1.json", "url": "https://example.com/s1", "updatedAt": "2026-12-13T00:00:00Z"}]},
                                }
                            ]
                        }
                    },
                }
            }

        with mock.patch.object(client, "_gh_json", side_effect=fake_gh):
            client._fetch_session_releases("OrgA/repo", "tok")
            client._fetch_session_releases("OrgA/repo", "tok", asset_name="session-1.json")
            client._fetch_relay_assets_graphql("OrgA/repo", "tok", release_id=101, release_node_id="RE_1")
            client._invalidate_cached_release_nodes("OrgA/repo")
            client._fetch_relay_assets_graphql("OrgA/repo", "tok", release_id=101)

        self.assertGreaterEqual(len(captured_queries), 4)
        for q in captured_queries:
            self.assertEqual(self._estimate_graphql_points(q), 1, f"Query exceeded 1 GraphQL point: {q}")

    def test_federated_pool_batches_all_cached_repos_in_one_1pt_query_and_caches_assets(self) -> None:
        client._save_cached_release_nodes("OrgA/r1", [{"node_id": "RE_A", "id": 1}])
        client._save_cached_release_nodes("OrgB/r2", [{"node_id": "RE_B", "id": 2}])
        client._save_cached_release_nodes("OrgC/r3", [{"node_id": "RE_C", "id": 3}])

        gql_calls: list[dict] = []
        dl_calls: list[str] = []

        def fake_gh(method, url, token, *, body=None, content_type="application/json"):
            payload = json.loads(body.decode("utf-8"))
            gql_calls.append(payload)
            return {
                "data": {
                    "rateLimit": {"remaining": 4950, "resetAt": "2099-01-01T00:00:00Z"},
                    "nodes": [
                        {
                            "id": "RE_A",
                            "databaseId": 1,
                            "isDraft": True,
                            "tagName": "ci-live-sessions",
                            "releaseAssets": {"nodes": [{"id": "RA_A", "name": "session-100.json", "url": "https://example.com/100", "updatedAt": "2026-12-13T01:00:00Z"}]},
                        },
                        {
                            "id": "RE_B",
                            "databaseId": 2,
                            "isDraft": True,
                            "tagName": "ci-live-sessions",
                            "releaseAssets": {"nodes": [{"id": "RA_B", "name": "session-200.json", "url": "https://example.com/200", "updatedAt": "2026-12-13T01:00:00Z"}]},
                        },
                        {
                            "id": "RE_C",
                            "databaseId": 3,
                            "isDraft": True,
                            "tagName": "ci-live-sessions",
                            "releaseAssets": {"nodes": []},
                        },
                    ],
                }
            }

        def fake_dl(url, token):
            dl_calls.append(url)
            rid = "100" if url.endswith("/100") else "200"
            return {"run_id": rid, "created_at": int(rid), "capabilities": {"os": "linux"}}

        with mock.patch.object(client, "_gh_json", side_effect=fake_gh),              mock.patch.object(client, "_download_asset_json", side_effect=fake_dl):
            s1 = client.list_federated_pool_sessions(["OrgA/r1", "OrgB/r2", "OrgC/r3"], "tok")
            # Second call should reuse cached session-*.json assets (0 downloads!)
            s2 = client.list_federated_pool_sessions(["OrgA/r1", "OrgB/r2", "OrgC/r3"], "tok")

        self.assertEqual(len(s1), 2)
        self.assertEqual(len(s2), 2)
        # 1 batched GraphQL call per federated scan (2 total across 2 scans, not 6)
        self.assertEqual(len(gql_calls), 2)
        # Only 2 downloads on first scan, 0 downloads on second scan!
        self.assertEqual(len(dl_calls), 2)

    def test_graphql_rate_limit_circuit_breaker_and_adaptive_sleep(self) -> None:
        client._update_graphql_rate_limit_from_body({"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]})
        self.assertTrue(client._is_graphql_rate_limited())
        # When circuit breaker is open, _fetch_relay_assets_graphql immediately returns None without calling _gh_json
        with mock.patch.object(client, "_gh_json", side_effect=AssertionError("Should not call GraphQL while rate limited")):
            self.assertIsNone(client._fetch_relay_assets_graphql("OrgA/r1", "tok", release_id=1))

        # Throttled when GraphQL remaining == 0
        self.assertGreaterEqual(client._compute_relay_client_sleep(0, 100.0, using_rest=False), 8.0)
        # Adaptive sleep ramps up cleanly when quota is healthy
        client._GRAPHQL_RATE_LIMIT["remaining"] = 4500
        self.assertAlmostEqual(client._compute_relay_client_sleep(0, 100.0, using_rest=False), 0.6)
        self.assertAlmostEqual(client._compute_relay_client_sleep(9, 100.0, using_rest=False), 10.0)
        self.assertGreaterEqual(client._compute_relay_client_sleep(0, 100.0, using_rest=True), 3.0)
        client._REST_RATE_LIMIT["remaining"] = 200
        self.assertGreaterEqual(client._compute_relay_client_sleep(0, 100.0, using_rest=True), 10.0)

    def test_bridge_publish_handshake_embeds_release_node_id(self) -> None:
        uploaded_payloads: list[dict] = []

        def fake_gh_api(method, url, token, *, body=None, content_type="application/json", timeout=30):
            if method == "POST" and "uploads.github.com" in url:
                uploaded_payloads.append(json.loads(body.decode("utf-8")))
                return {"id": 999}
            return None

        fake_release = {
            "id": 77,
            "node_id": "RE_kwDO_test_node",
            "upload_url": "https://uploads.github.com/repos/OrgA/r1/releases/77/assets{?name,label}",
            "assets": [],
        }
        with mock.patch.object(bridge, "ensure_session_draft_release", return_value=fake_release),              mock.patch.object(bridge, "_gh_api", side_effect=fake_gh_api):
            aid = bridge.publish_handshake_asset("OrgA/r1", "tok", "session-42.json", {"run_id": "42"})
        self.assertEqual(aid, 999)
        self.assertEqual(uploaded_payloads[0]["release_id"], 77)
        self.assertEqual(uploaded_payloads[0]["release_node_id"], "RE_kwDO_test_node")




class TestClientAppTokenIsolation(unittest.TestCase):
    """Verify cross-process disk-cached GitHub App tokens and per-org client routing."""

    FAKE_PEM = "-----BEGIN RSA PRIVATE KEY-----\nfakekeybody\n-----END RSA PRIVATE KEY-----"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env_patch = mock.patch.dict(
            os.environ,
            {"PENGJ_DEVBOX_CACHE_DIR": self._tmp.name},
            clear=False,
        )
        self._env_patch.start()
        client._CLIENT_TOKEN_PROVIDER = None
        client._GRAPHQL_RATE_LIMIT["remaining"] = None
        client._GRAPHQL_RATE_LIMIT["reset"] = None
        client._REST_RATE_LIMIT["remaining"] = None
        client._REST_RATE_LIMIT["reset"] = None

    def tearDown(self) -> None:
        client._CLIENT_TOKEN_PROVIDER = None
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_token_provider_disk_cache_reuses_across_instances_and_reuses_install_id(self) -> None:
        cache_file = os.path.join(self._tmp.name, "gh-app-tokens.json")
        calls: list[tuple[str, int | None]] = []

        def fake_mint(app_id, pem, repo, *, api_base="https://api.github.com", installation_id=None):
            calls.append((repo, installation_id))
            owner = repo.split("/", 1)[0].lower()
            inst = 1001 if owner == "orga" else 2002
            return f"ghs_{owner}_{len(calls)}", inst

        with mock.patch.object(gh_app_token, "mint_installation_token_with_meta", side_effect=fake_mint):
            tp1 = gh_app_token.TokenProvider(
                static_token="ghp_pat",
                app_id="6123985",
                private_key_pem=self.FAKE_PEM,
                cache_path=cache_file,
                refresh_interval_sec=2700,
            )
            tok_a1 = tp1.get_token_for_repo("OrgA/ci-worker")
            tok_b1 = tp1.get_token_for_repo("OrgB/ci-worker")
            self.assertEqual(tok_a1, "ghs_orga_1")
            self.assertEqual(tok_b1, "ghs_orgb_2")
            self.assertEqual(len(calls), 2)

            # Second fresh process instance should hit 0600 disk cache with 0 network calls.
            tp2 = gh_app_token.TokenProvider(
                static_token="ghp_pat",
                app_id="6123985",
                private_key_pem=self.FAKE_PEM,
                cache_path=cache_file,
                refresh_interval_sec=2700,
            )
            self.assertEqual(tp2.get_token_for_repo("OrgA/ci-worker"), "ghs_orga_1")
            self.assertEqual(tp2.get_token_for_repo("OrgB/ci-worker"), "ghs_orgb_2")
            self.assertEqual(len(calls), 2)

            # Force refresh should reuse cached installation_id (1001) without rediscovery.
            tok_a2 = tp2.get_token_for_repo("OrgA/ci-worker", force_refresh=True)
            self.assertEqual(tok_a2, "ghs_orga_3")
            self.assertEqual(calls[-1], ("OrgA/ci-worker", 1001))

        if os.name != "nt":
            mode = os.stat(cache_file).st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_client_credential_loading_supports_pem_file_base64_and_kill_switch(self) -> None:
        pem_file = os.path.join(self._tmp.name, "app.pem")
        Path(pem_file).write_text(self.FAKE_PEM, encoding="utf-8")

        with mock.patch.dict(
            os.environ,
            {
                "PENGJ_GH_APP_ID": "6123985",
                "PENGJ_GH_APP_PRIVATE_KEY_FILE": pem_file,
                "PENGJ_GH_APP_PRIVATE_KEY": "",
                "DEVBOX_GH_APP_PRIVATE_KEY": "",
                "TARGET_APP_PRIVATE_KEY": "",
            },
            clear=False,
        ):
            aid, pem = client._load_client_app_credentials()
            self.assertEqual(aid, "6123985")
            self.assertIn("BEGIN RSA PRIVATE KEY", pem)

        import base64
        b64_pem = base64.b64encode(self.FAKE_PEM.encode("utf-8")).decode("ascii")
        with mock.patch.dict(
            os.environ,
            {"PENGJ_GH_APP_ID": "6123985", "PENGJ_GH_APP_PRIVATE_KEY": b64_pem},
            clear=False,
        ):
            aid, pem = client._load_client_app_credentials()
            self.assertEqual(aid, "6123985")
            self.assertIn("BEGIN RSA PRIVATE KEY", pem)

        with mock.patch.dict(
            os.environ,
            {
                "PENGJ_GH_APP_ID": "6123985",
                "PENGJ_GH_APP_PRIVATE_KEY": self.FAKE_PEM,
                "PENGJ_DEVBOX_DISABLE_APP_TOKEN": "1",
            },
            clear=False,
        ):
            self.assertEqual(client._load_client_app_credentials(), ("", ""))

    def test_federated_pool_and_relay_isolate_per_org_app_tokens(self) -> None:
        client._save_cached_release_nodes("OrgA/ci-worker", [{"node_id": "RE_A", "id": 1}])
        client._save_cached_release_nodes("OrgB/ci-worker", [{"node_id": "RE_B", "id": 2}])

        def fake_mint(app_id, pem, repo, *, api_base="https://api.github.com", installation_id=None):
            owner = repo.split("/", 1)[0].lower()
            return f"ghs_{owner}", 101 if owner == "orga" else 202

        seen_gql_tokens: list[tuple[str, list[str]]] = []
        seen_dl_tokens: list[tuple[str, str]] = []

        def fake_gh(method, url, token, *, body=None, content_type="application/json"):
            payload = json.loads(body.decode("utf-8"))
            ids = payload.get("variables", {}).get("ids") or []
            seen_gql_tokens.append((token, ids))
            nodes = []
            for nid in ids:
                if nid == "RE_A":
                    nodes.append(
                        {
                            "id": "RE_A",
                            "databaseId": 1,
                            "isDraft": True,
                            "tagName": "ci-live-sessions",
                            "releaseAssets": {"nodes": [{"id": "RA_A", "name": "session-10.json", "url": "https://api.github.com/a/10", "updatedAt": "2026-12-13T01:00:00Z"}]},
                        }
                    )
                elif nid == "RE_B":
                    nodes.append(
                        {
                            "id": "RE_B",
                            "databaseId": 2,
                            "isDraft": True,
                            "tagName": "ci-live-sessions",
                            "releaseAssets": {"nodes": [{"id": "RA_B", "name": "session-20.json", "url": "https://api.github.com/b/20", "updatedAt": "2026-12-13T01:00:00Z"}]},
                        }
                    )
            return {"data": {"rateLimit": {"remaining": 4999, "resetAt": "2099-01-01T00:00:00Z"}, "nodes": nodes}}

        def fake_dl(url, token):
            seen_dl_tokens.append((url, token))
            rid = "10" if url.endswith("/10") else "20"
            return {"run_id": rid, "created_at": int(rid), "capabilities": {"os": "linux"}}

        with (
            mock.patch.object(gh_app_token, "mint_installation_token_with_meta", side_effect=fake_mint),
            mock.patch.dict(
                os.environ,
                {"PENGJ_GH_APP_ID": "6123985", "PENGJ_GH_APP_PRIVATE_KEY": self.FAKE_PEM},
                clear=False,
            ),
            mock.patch.object(client, "_gh_json", side_effect=fake_gh),
            mock.patch.object(client, "_download_asset_json", side_effect=fake_dl),
        ):
            client._init_client_token_provider("ghp_should_not_be_used")
            sessions = client.list_federated_pool_sessions(["OrgA/ci-worker", "OrgB/ci-worker"], "ghp_should_not_be_used")

        self.assertEqual(len(sessions), 2)
        # Must NOT batch OrgA and OrgB into a single GraphQL request when per-org App tokens are active.
        self.assertEqual(seen_gql_tokens, [("ghs_orga", ["RE_A"]), ("ghs_orgb", ["RE_B"])])
        self.assertEqual(
            seen_dl_tokens,
            [("https://api.github.com/a/10", "ghs_orga"), ("https://api.github.com/b/20", "ghs_orgb")],
        )

    def test_query_worker_loads_and_dispatch_use_per_org_app_tokens(self) -> None:
        def fake_mint(app_id, pem, repo, *, api_base="https://api.github.com", installation_id=None):
            owner = repo.split("/", 1)[0].lower()
            return f"ghs_{owner}", 101 if owner == "orga" else 202

        captured: list[tuple[str, str, str]] = []

        def fake_gh(method, url, token, *, body=None, content_type="application/json"):
            captured.append((method, url, token))
            return {"workflow_runs": []}

        with (
            mock.patch.object(gh_app_token, "mint_installation_token_with_meta", side_effect=fake_mint),
            mock.patch.dict(
                os.environ,
                {"PENGJ_GH_APP_ID": "6123985", "PENGJ_GH_APP_PRIVATE_KEY": self.FAKE_PEM},
                clear=False,
            ),
            mock.patch.object(client, "_gh_json", side_effect=fake_gh),
        ):
            client._init_client_token_provider("ghp_pat")
            client.query_worker_loads(["OrgA/ci-worker", "OrgB/ci-worker"], "ghp_pat")
            client.dispatch_live_desktop("OrgB/ci-worker", "ghp_pat", os_mode="linux")

        self.assertEqual(captured[0][2], "ghs_orga")
        self.assertEqual(captured[1][2], "ghs_orgb")
        self.assertEqual(captured[2][0], "POST")
        self.assertEqual(captured[2][2], "ghs_orgb")


if __name__ == "__main__":
    unittest.main()
