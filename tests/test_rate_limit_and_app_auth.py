"""Unit tests for GitHub REST API rate-limit reductions & GitHub App token provider."""
from __future__ import annotations

import io
import json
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


if __name__ == "__main__":
    unittest.main()
