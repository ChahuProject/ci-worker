#!/usr/bin/env python3
"""Unit tests for release notes curation, dual-track isolation, and hard sanitization gate."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import publish_release
import resolve_release
import sanitize_release_notes as srn


class TestNotesConfigAndEncoding(unittest.TestCase):
    def test_defaults_and_require_curated_alias(self):
        cfg = srn.resolve_notes_config(None)
        self.assertEqual(cfg["curated_dir"], "docs/release-notes")
        self.assertEqual(cfg["filename_template"], "v{version}.md")
        self.assertEqual(cfg["public_mode"], "curated_or_sanitized")
        self.assertFalse(cfg["require_curated"])
        self.assertTrue(cfg["sanitize_public"])
        self.assertTrue(cfg["fail_on_leak"])

        strict = srn.resolve_notes_config({"require_curated": True})
        self.assertEqual(strict["public_mode"], "curated_only")
        self.assertTrue(strict["require_curated"])

    def test_invalid_configs_rejected(self):
        with self.assertRaises(ValueError):
            srn.resolve_notes_config({"curated_dir": "../escape"})
        with self.assertRaises(ValueError):
            srn.resolve_notes_config({"filename_template": "/abs/v{version}.md"})
        with self.assertRaises(ValueError):
            srn.resolve_notes_config({"public_mode": "raw_passthrough"})
        with self.assertRaises(ValueError):
            srn.resolve_notes_config({"forbidden_patterns": ["[unclosed"]})
        with self.assertRaises(ValueError):
            srn.resolve_notes_config({"forbidden_patterns": ["  "]})

    def test_base64_roundtrip_hides_target_repo_substring(self):
        notes = "### ✨ 新功能\n\n- 支持多窗口\n"
        encoded = srn.encode_release_notes(notes)
        self.assertNotIn("新功能", encoded)
        self.assertEqual(srn.decode_release_notes("", encoded), notes)
        self.assertEqual(srn.decode_release_notes("plain fallback", ""), "plain fallback")


class TestSanitizePublicNotes(unittest.TestCase):
    def test_categorizes_chinese_groups_strips_sensitive_and_drops_internal_noise(self):
        raw = """## What's Changed
* feat(ui): 新增深色主题切换 (#1068) by @alice-dev in https://github.com/Org/private-app/pull/1074
* fix(core): 修复启动偶发白屏问题 (#1070) by @bob in https://github.com/Org/private-app/pull/1075
* perf(render): 降低首帧渲染内存占用 30% by @alice-dev in https://github.com/Org/private-app/pull/1076
* ci(worker): 迁移 qa-accept 离屏验收流水线 (#1077) by @alice-dev in https://github.com/Org/private-app/pull/1078
* chore(deps): 升级依赖版本 by @alice-dev in https://github.com/Org/private-app/pull/1079
* test(e2e): 补充回归用例 by @alice-dev in https://github.com/Org/private-app/pull/1080
* docs: 补充快捷键说明 by @carol in https://github.com/Org/private-app/pull/1081

## New Contributors
* @carol made their first contribution in https://github.com/Org/private-app/pull/1081

**Full Changelog**: https://github.com/Org/private-app/compare/v0.1.0...v0.1.1
"""
        cleaned = srn.sanitize_public_notes(raw, private_repo="Org/private-app")
        self.assertIn("### ✨ 新功能\n\n- 新增深色主题切换", cleaned)
        self.assertIn("### 🐛 问题修复\n\n- 修复启动偶发白屏问题", cleaned)
        self.assertIn("### ⚡ 性能优化\n\n- 降低首帧渲染内存占用 30%", cleaned)
        self.assertIn("### 🔧 体验与改进\n\n- 补充快捷键说明", cleaned)

        # Internal engineering commits filtered out
        self.assertNotIn("qa-accept", cleaned)
        self.assertNotIn("升级依赖版本", cleaned)
        self.assertNotIn("补充回归用例", cleaned)

        # Sensitive traces stripped
        for forbidden in ("@alice-dev", "@bob", "@carol", "Org/private-app", "/pull/", "/compare/", "Full Changelog", "#1068", "#1070"):
            self.assertNotIn(forbidden, cleaned)

        # Must pass hard leak gate
        self.assertEqual(srn.assert_public_notes_clean(cleaned, private_repo="Org/private-app"), [])

    def test_all_internal_commits_falls_back_to_safe_default(self):
        raw = """## What's Changed
* ci: update workflow by @dev in https://github.com/Org/priv/pull/1
* chore: bump lockfile by @dev in https://github.com/Org/priv/pull/2
**Full Changelog**: https://github.com/Org/priv/compare/v0.1.0...v0.1.1
"""
        cleaned = srn.sanitize_public_notes(raw, private_repo="Org/priv")
        self.assertEqual(cleaned, srn.DEFAULT_FALLBACK_PUBLIC_NOTES)
        self.assertEqual(srn.assert_public_notes_clean(cleaned, private_repo="Org/priv"), [])


class TestHardLeakGate(unittest.TestCase):
    def test_allows_public_mirror_repo_without_false_positive_on_private_prefix(self):
        text = "下载请前往 https://github.com/ExampleOrg/private-app-releases/releases\n联系邮箱 support@example.com\n"
        violations = srn.assert_public_notes_clean(text, private_repo="ExampleOrg/private-app")
        self.assertEqual(violations, [])

    def test_blocks_all_sensitive_categories_and_redacts_secrets(self):
        fake_token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1L2"
        dirty = "\n".join([
            "参考 ExampleOrg/private-app 内部实现",
            "感谢 @example-dev 提交",
            "详见 https://github.com/example/repo/pull/42",
            "对比 https://github.com/example/repo/compare/v0.1.0...v0.1.1",
            "**Full Changelog**: https://github.com/example/repo/compare/v0.1.0...v0.1.1",
            "本地路径 /home/spark/workspace/app 与 C:\\Users\\dev\\secret",
            "内网地址 192.168.1.10 与 box.tail1234.ts.net 与 localhost:8080",
            f"泄漏令牌 {fake_token}",
            "命中自定义禁词 qa-accept",
        ])
        cfg = srn.resolve_notes_config({"forbidden_patterns": ["qa-accept"]})
        with self.assertRaises(srn.PublicNotesLeakError) as ctx:
            srn.assert_public_notes_clean(dirty, private_repo="ExampleOrg/private-app", cfg=cfg)

        msg = str(ctx.exception)
        self.assertNotIn(fake_token, msg)
        self.assertIn("[REDACTED_SECRET]", msg)
        self.assertGreaterEqual(len(ctx.exception.violations), 10)


class TestResolveAndPublishIntegration(unittest.TestCase):
    def test_resolve_curated_precedence_and_fail_fast(self):
        notes_cfg = srn.resolve_notes_config({
            "curated_dir": "docs/release-notes",
            "filename_template": "v{version}.md",
            "public_mode": "curated_or_sanitized",
        })
        repo_files = {
            "docs/release-notes/v0.2.0.md": "### ✨ 新功能\n\n- 默认策展内容",
            "custom/override.md": "### ✨ 新功能\n\n- 显式路径覆盖内容",
        }
        fetcher = lambda p: repo_files.get(p)

        # 1. explicit_path wins over explicit_text and default curated file
        text, src, rpath = resolve_release.resolve_curated_release_notes(
            notes_cfg=notes_cfg,
            version="0.2.0",
            tag="v0.2.0",
            explicit_notes_path="custom/override.md",
            explicit_notes_text="inline text",
            text_fetcher=fetcher,
            private_repo="Org/priv",
            public_release_repo="Org/pub",
        )
        self.assertEqual(src, "explicit_path")
        self.assertEqual(rpath, "custom/override.md")
        self.assertIn("显式路径覆盖内容", text)

        # 2. explicit_text wins over default curated file
        text2, src2, _ = resolve_release.resolve_curated_release_notes(
            notes_cfg=notes_cfg,
            version="0.2.0",
            tag="v0.2.0",
            explicit_notes_text="### ✨ 新功能\n\n- 显式文本",
            text_fetcher=fetcher,
            private_repo="Org/priv",
            public_release_repo="Org/pub",
        )
        self.assertEqual(src2, "explicit_input")
        self.assertIn("显式文本", text2)

        # 3. default curated file
        text3, src3, rpath3 = resolve_release.resolve_curated_release_notes(
            notes_cfg=notes_cfg,
            version="0.2.0",
            tag="v0.2.0",
            text_fetcher=fetcher,
            private_repo="Org/priv",
            public_release_repo="Org/pub",
        )
        self.assertEqual(src3, "curated_file")
        self.assertEqual(rpath3, "docs/release-notes/v0.2.0.md")
        self.assertIn("默认策展内容", text3)

        # 4. curated_only fails fast when missing
        strict_cfg = srn.resolve_notes_config({"public_mode": "curated_only"})
        with self.assertRaises(ValueError):
            resolve_release.resolve_curated_release_notes(
                notes_cfg=strict_cfg,
                version="0.9.0",
                tag="v0.9.0",
                text_fetcher=fetcher,
                private_repo="Org/priv",
                public_release_repo="Org/pub",
            )

        # 5. dirty curated file fails fast at resolve stage
        with self.assertRaises(srn.PublicNotesLeakError):
            resolve_release.resolve_curated_release_notes(
                notes_cfg=notes_cfg,
                version="0.2.0",
                tag="v0.2.0",
                explicit_notes_text="修复问题 by @leakeduser",
                text_fetcher=fetcher,
                private_repo="Org/priv",
                public_release_repo="Org/pub",
            )

    def test_publish_dual_track_never_passes_raw_private_body_to_public(self):
        private_raw = (
            "## What's Changed\n"
            "* feat(app): 新增导出功能 (#99) by @dev in https://github.com/Org/priv/pull/100\n"
            "**Full Changelog**: https://github.com/Org/priv/compare/v0.1.0...v0.2.0\n"
        )
        pub_notes = publish_release.resolve_public_mirror_notes(
            curated_notes="",
            notes_source="auto_fallback",
            private_release_body=private_raw,
            private_repo="Org/priv",
            notes_cfg={},
        )
        self.assertIn("### ✨ 新功能", pub_notes)
        self.assertIn("- 新增导出功能", pub_notes)
        self.assertNotIn("@dev", pub_notes)
        self.assertNotIn("Org/priv", pub_notes)
        self.assertNotIn("/pull/", pub_notes)

        # build_release_payload with allow_auto_generate=False forbids empty body
        with self.assertRaises(ValueError):
            publish_release.build_release_payload(
                tag="v0.2.0",
                sha=None,
                name="v0.2.0",
                draft=False,
                prerelease=False,
                release_notes="",
                allow_auto_generate=False,
            )

    def test_publish_main_blocks_public_release_on_leak(self):
        with tempfile.TemporaryDirectory() as td:
            asset = os.path.join(td, "app.zip")
            with open(asset, "wb") as fh:
                fh.write(b"binary")

            calls: list[tuple[str, str]] = []

            def fake_gh(token, method, url, payload=None):
                calls.append((method, url))
                if url.endswith("/repos/Org/priv/releases"):
                    return {
                        "html_url": "https://github.com/Org/priv/releases/tag/v0.2.0",
                        "upload_url": "https://uploads.github.com/repos/Org/priv/releases/1/assets{?name}",
                        "body": "ok",
                    }
                raise AssertionError(f"Public mirror release should have been blocked! Called: {url}")

            env = {
                "TARGET_REPO": "Org/priv",
                "TARGET_TOKEN": "tok",
                "RELEASE_TAG": "v0.2.0",
                "RELEASE_NAME": "v0.2.0",
                "RELEASE_SHA": "abcdef1234",
                "IS_PRERELEASE": "false",
                "IS_DRAFT": "false",
                "DRY_RUN": "false",
                "RELEASE_NOTES_B64": srn.encode_release_notes("不慎泄漏 @secret-handle"),
                "RELEASE_NOTES_SOURCE": "curated_file",
                "NOTES_CONFIG_JSON": json.dumps(srn.resolve_notes_config({})),
                "PUBLIC_RELEASE_REPO_B64": resolve_release.encode_public_release_repo("Org/pub-releases"),
                "ASSETS_DIR": td,
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(publish_release, "gh", side_effect=fake_gh), \
                 mock.patch.object(publish_release, "upload_asset_with_retry", return_value={}):
                with self.assertRaises(SystemExit) as ctx:
                    publish_release.main()
                self.assertEqual(ctx.exception.code, 1)
                self.assertEqual(calls, [("POST", "https://api.github.com/repos/Org/priv/releases")])

    def test_notes_config_b64_roundtrip_and_fallback(self):
        import base64
        cfg = srn.resolve_notes_config({"forbidden_patterns": ["Org/secret-repo"], "public_mode": "curated_only"})
        encoded = srn.encode_notes_config(cfg)
        self.assertTrue(encoded.startswith("z1:"))
        self.assertNotIn("Org/secret-repo", encoded)
        self.assertNotIn(base64.b64encode(b"Org/secret-repo").decode("ascii").rstrip("="), encoded)
        self.assertEqual(srn.decode_notes_config(raw_b64=encoded), cfg)
        # Legacy raw base64 compatibility
        legacy_b64 = base64.b64encode(json.dumps(cfg).encode("utf-8")).decode("ascii")
        self.assertEqual(srn.decode_notes_config(raw_b64=legacy_b64), cfg)
        self.assertEqual(srn.decode_notes_config(raw_plain=json.dumps(cfg)), cfg)
        self.assertEqual(srn.decode_notes_config(), srn.resolve_notes_config({}))

    def test_release_run_workflow_uses_b64_notes_and_notes_path_input(self):
        wf_text = (REPO_ROOT / ".github" / "workflows" / "release-run.yml").read_text(encoding="utf-8")
        self.assertIn("release_notes_path:", wf_text)
        self.assertIn("release_notes_b64: ${{ steps.meta.outputs.release_notes_b64 }}", wf_text)
        self.assertIn("RELEASE_NOTES_B64: ${{ needs.resolve.outputs.release_notes_b64 }}", wf_text)
        self.assertIn("notes_config_b64: ${{ steps.meta.outputs.notes_config_b64 }}", wf_text)
        self.assertIn("NOTES_CONFIG_B64: ${{ needs.resolve.outputs.notes_config_b64 }}", wf_text)
        self.assertNotIn("release_notes: ${{ steps.meta.outputs.release_notes }}", wf_text)
        self.assertNotIn("notes_config: ${{ steps.meta.outputs.notes_config }}", wf_text)


if __name__ == "__main__":
    unittest.main()
