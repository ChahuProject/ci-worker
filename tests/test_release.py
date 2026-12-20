#!/usr/bin/env python3
"""Unit tests for Cloud Release Runner scripts (resolve_release, run_release_target, delta_release, publish_release)."""
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import io
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

try:
    import yaml
except ImportError:
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import delta_release
import publish_release
import resolve_release
import run_release_target


SAMPLE_MANIFEST = {
    "version": 1,
    "default_branch": "main",
    "toolchain": "nightly-2026-11-23",
    "submodules": "shallow",
    "release": {
        "tag_prefix": "v",
        "name_template": "Dunting v{version}",
        "stamp_cargo_version": True,
        "target": [
            {
                "id": "windows-x64",
                "name": "Windows x64 Release",
                "runs_on": "windows-latest",
                "timeout_minutes": 45,
                "rust_cache": True,
                "cache_shared_key": "dunting-windows-release",
                "sccache": True,
                "commands": ["cargo build --release"],
                "assets": ["target/packaging/*.zip"],
            },
            {
                "id": "linux-x64",
                "name": "Linux x64 Release",
                "runs_on": "ubuntu-24.04",
                "apt_packages": ["lld"],
                "commands": ["cargo build --release"],
                "assets": ["target/packaging/*.tar.gz"],
            },
        ],
    },
}


def _encode_pjlz1_literal(raw: bytes) -> bytes:
    """Minimal PJLZ1 encoder (literal chunks) for deterministic unit tests."""
    out = bytearray(b"PJLZ1")
    out.extend(struct.pack("<Q", len(raw)))
    idx = 0
    while idx < len(raw):
        chunk = raw[idx : idx + 128]
        out.append(len(chunk) - 1)
        out.extend(chunk)
        idx += len(chunk)
    return bytes(out)


class TestResolveRelease(unittest.TestCase):
    def test_normalize_version_strips_prefix_and_builds_tag(self):
        self.assertEqual(resolve_release.normalize_version("v0.2.0", "v"), ("0.2.0", "v0.2.0"))
        self.assertEqual(resolve_release.normalize_version("0.2.0-beta.1", "v"), ("0.2.0-beta.1", "v0.2.0-beta.1"))
        self.assertEqual(resolve_release.normalize_version("1.0.0", ""), ("1.0.0", "1.0.0"))

    def test_normalize_version_auto_computes_next_patch_from_tags(self):
        tags = ["v0.1.5", "v0.1.9", "v0.1.33", "v0.1.34-rc.1", "ci-live-sessions", "nightly"]
        cargo = '[package]\nname = "dunting"\nversion = "0.1.0"\n'
        self.assertEqual(
            resolve_release.normalize_version("auto", "v", cargo_toml_text=cargo, existing_tags=tags),
            ("0.1.34", "v0.1.34"),
        )
        # Empty prefix
        self.assertEqual(
            resolve_release.normalize_version("auto", "", existing_tags=["0.2.9", "0.2.10", "v9.9.9"]),
            ("0.2.11", "0.2.11"),
        )

    def test_normalize_version_auto_fallbacks_when_no_tags(self):
        cargo = '[package]\nname = "dunting"\nversion = "0.3.1"\n'
        self.assertEqual(resolve_release.normalize_version("auto", "v", cargo_toml_text=cargo), ("0.3.1", "v0.3.1"))
        ws_cargo = '[workspace.package]\nversion = "0.2.0"\n'
        self.assertEqual(resolve_release.normalize_version("auto", "v", cargo_toml_text=ws_cargo), ("0.2.0", "v0.2.0"))
        self.assertEqual(resolve_release.normalize_version("auto", "v", cargo_toml_text=None), ("0.1.0", "v0.1.0"))

    def test_fetch_existing_release_tags_combines_git_refs_and_published_releases(self):
        def fake_gh(_token, _method, url):
            if "/git/matching-refs/tags/v" in url:
                return [{"ref": "refs/tags/v0.1.9"}, {"ref": "refs/tags/v0.1.10"}]
            if "/releases?per_page=100" in url:
                return [
                    {"tag_name": "v0.1.11", "draft": False},
                    {"tag_name": "v0.1.99", "draft": True},
                    {"tag_name": "ci-live-sessions", "draft": True},
                ]
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch.object(resolve_release, "gh", side_effect=fake_gh):
            tags = resolve_release.fetch_existing_release_tags("tok", "org/app", tag_prefix="v")
        self.assertEqual(tags, ["v0.1.9", "v0.1.10", "v0.1.11"])
        self.assertEqual(resolve_release.compute_next_patch_version(tags, "v"), "0.1.12")

    def test_normalize_version_rejects_invalid(self):
        with self.assertRaises(ValueError):
            resolve_release.normalize_version("0.2.0/bad", "v")

    def test_resolve_prerelease_auto_and_explicit(self):
        self.assertFalse(resolve_release.resolve_prerelease("auto", "0.2.0"))
        self.assertTrue(resolve_release.resolve_prerelease("auto", "0.2.0-rc.1"))
        self.assertTrue(resolve_release.resolve_prerelease("true", "0.2.0"))
        self.assertFalse(resolve_release.resolve_prerelease("false", "0.2.0-rc.1"))

    def test_resolve_release_plan_splits_linux_and_windows_matrices(self):
        plan = resolve_release.resolve_release_plan(
            SAMPLE_MANIFEST,
            repo_hash="abcd1234",
            version_raw="v0.4.0-beta.1",
            prerelease_raw="auto",
            draft_raw="true",
            dry_run_raw="false",
        )
        self.assertEqual(plan["version"], "0.4.0-beta.1")
        self.assertEqual(plan["tag"], "v0.4.0-beta.1")
        self.assertEqual(plan["release_name"], "Dunting v0.4.0-beta.1")
        self.assertTrue(plan["is_prerelease"])
        self.assertTrue(plan["draft"])
        self.assertFalse(plan["dry_run"])
        self.assertFalse(plan["delta_enabled"])
        self.assertEqual(plan["submodules"], "true")
        self.assertEqual(len(plan["windows_entries"]), 1)
        self.assertEqual(len(plan["linux_entries"]), 1)
        expected_cf_tag = resolve_release.compute_rust_env_cache_tag(
            {
                "CARGO_UNSTABLE_CHECKSUM_FRESHNESS": "true",
                "CARGO_BUILD_FINGERPRINT": "content",
            },
            None,
        )
        self.assertTrue(plan["windows_entries"][0]["cargo_checksum_freshness"])
        self.assertTrue(plan["linux_entries"][0]["cargo_checksum_freshness"])
        self.assertEqual(
            plan["windows_entries"][0]["cache_shared_key"],
            f"abcd1234-dunting-windows-release-{expected_cf_tag}",
        )
        self.assertEqual(
            plan["linux_entries"][0]["cache_shared_key"],
            f"abcd1234-release-linux-x64-{expected_cf_tag}",
        )
        self.assertFalse(plan["windows_entries"][0]["delta_enabled"])
        self.assertFalse(plan["linux_entries"][0]["delta_enabled"])

    def test_resolve_release_plan_target_selector(self):
        plan = resolve_release.resolve_release_plan(
            SAMPLE_MANIFEST,
            repo_hash="abcd1234",
            version_raw="0.2.0",
            targets_raw="windows-x64",
        )
        self.assertEqual(len(plan["windows_entries"]), 1)
        self.assertEqual(len(plan["linux_entries"]), 0)

    def test_encode_decode_public_release_repo_avoids_target_repo_substring(self):
        target_repo = "example-org/app"
        public_repo = "example-org/app-releases"
        encoded = resolve_release.encode_public_release_repo(public_repo)
        self.assertTrue(encoded)
        self.assertNotIn(target_repo, encoded)
        self.assertEqual(resolve_release.decode_public_release_repo("", encoded), public_repo)
        self.assertEqual(resolve_release.decode_public_release_repo("example-org/override", encoded), "example-org/override")
        self.assertEqual(resolve_release.encode_public_release_repo(""), "")
        self.assertEqual(resolve_release.decode_public_release_repo("", ""), "")

    def test_resolve_release_plan_public_release_repo_optional(self):
        default_plan = resolve_release.resolve_release_plan(
            SAMPLE_MANIFEST,
            repo_hash="abcd1234",
            version_raw="0.2.0",
        )
        self.assertEqual(default_plan["public_release_repo"], "")

        cfg_with_mirror = {
            **SAMPLE_MANIFEST,
            "release": {
                **SAMPLE_MANIFEST["release"],
                "public_release_repo": "  example-org/example-releases  ",
            },
        }
        mirror_plan = resolve_release.resolve_release_plan(
            cfg_with_mirror,
            repo_hash="abcd1234",
            version_raw="0.2.0",
        )
        self.assertEqual(mirror_plan["public_release_repo"], "example-org/example-releases")

    def test_resolve_delta_config_defaults_and_custom(self):
        default_cfg = resolve_release.resolve_delta_config(None)
        self.assertFalse(default_cfg["enabled"])
        self.assertEqual(default_cfg["window"], 3)
        self.assertAlmostEqual(default_cfg["patch_threshold"], 0.70)
        self.assertEqual(default_cfg["compression"], "lz")
        self.assertEqual(default_cfg["immutable_components"], [])
        self.assertEqual(default_cfg["delta_targets"], [])
        self.assertEqual(default_cfg["manifest_prefix"], "update-manifest")
        self.assertEqual(default_cfg["updater_repo"], "https://github.com/unbound-ui/unbound-updater.git")
        self.assertEqual(default_cfg["updater_rev"], "main")

        custom_cfg = resolve_release.resolve_delta_config({
            "enabled": True,
            "window": 5,
            "patch_threshold": 0.65,
            "compression": "none",
            "immutable_components": ["runtime", "assets", "runtime"],
            "delta_targets": ["app.exe"],
            "manifest_prefix": "custom-manifest",
            "updater_repo": "https://github.com/example/updater.git",
            "updater_rev": "ebfbed92023c789fb7eeedf9e9b903766f8e10a3",
            "channel": "canary",
        })
        self.assertTrue(custom_cfg["enabled"])
        self.assertEqual(custom_cfg["window"], 5)
        self.assertAlmostEqual(custom_cfg["patch_threshold"], 0.65)
        self.assertEqual(custom_cfg["compression"], "none")
        self.assertEqual(custom_cfg["immutable_components"], ["runtime", "assets"])
        self.assertEqual(custom_cfg["delta_targets"], ["app.exe"])
        self.assertEqual(custom_cfg["manifest_prefix"], "custom-manifest")
        self.assertEqual(custom_cfg["updater_rev"], "ebfbed92023c789fb7eeedf9e9b903766f8e10a3")
        self.assertEqual(custom_cfg["channel"], "canary")

    def test_resolve_delta_config_validation_errors(self):
        for bad in (
            {"window": -1},
            {"window": True},
            {"patch_threshold": 1.5},
            {"patch_threshold": -0.1},
            {"compression": "gzip"},
            {"manifest_prefix": "../evil"},
            {"immutable_components": "runtime"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    resolve_release.resolve_delta_config(bad)

    def test_resolve_release_plan_delta_and_multi_extra_cache(self):
        cfg = {
            **SAMPLE_MANIFEST,
            "release": {
                **SAMPLE_MANIFEST["release"],
                "delta": {
                    "enabled": True,
                    "window": 4,
                    "immutable_components": ["runtime"],
                },
                "target": [
                    {
                        "id": "windows-x64",
                        "runs_on": "windows-latest",
                        "delta_root": "target/packaging/portable-win64",
                        "extra_cache": [
                            {"path": ".cache/sdk", "key_prefix": "sdk-v1"},
                            {"path": "C:\\Tools\\deps"},
                            {"path": "~/.cache/assets", "key_prefix": "assets-v2"},
                        ],
                        "commands": ["cargo build --release"],
                        "assets": ["target/packaging/*.zip"],
                    },
                    {
                        "id": "linux-x64",
                        "runs_on": "ubuntu-24.04",
                        "commands": ["cargo build --release"],
                        "assets": ["target/packaging/*.tar.gz"],
                    },
                ],
            },
        }
        plan = resolve_release.resolve_release_plan(cfg, repo_hash="abcd1234", version_raw="0.5.0")
        self.assertTrue(plan["delta_enabled"])
        win = plan["windows_entries"][0]
        lin = plan["linux_entries"][0]
        self.assertTrue(win["delta_enabled"])
        self.assertEqual(win["delta_root"], "target/packaging/portable-win64")
        self.assertEqual(win["delta_platform"], "windows-x64")
        self.assertFalse(lin["delta_enabled"])
        self.assertEqual(lin["delta_root"], "")
        # Multi extra_cache slots + backward-compat aliases
        self.assertEqual(win["extra_cache_0_path"], "target/.cache/sdk")
        self.assertEqual(win["extra_cache_0_key"], "sdk-v1")
        self.assertEqual(win["extra_cache_1_path"], "C:\\Tools\\deps")
        self.assertEqual(win["extra_cache_1_key"], "windows-x64-1")
        self.assertEqual(win["extra_cache_2_path"], "~/.cache/assets")
        self.assertEqual(win["extra_cache_2_key"], "assets-v2")
        self.assertEqual(win["extra_cache_3_path"], "")
        self.assertEqual(win["extra_cache_path"], "target/.cache/sdk")
        self.assertEqual(win["extra_cache_key"], "sdk-v1")

    def test_rust_env_cache_tag_merges_sorts_filters_and_isolates_shared_key(self):
        # Non-CARGO/RUST env vars produce empty tag and keep backward-compatible cache_shared_key
        self.assertEqual(resolve_release.compute_rust_env_cache_tag({"FOO": "1"}, {"BAR": "2"}), "")

        tag_a = resolve_release.compute_rust_env_cache_tag(
            {"CARGO_PROFILE_RELEASE_LTO": "off", "RUSTFLAGS": "-C target-cpu=x86-64", "IGNORED": "1"},
            {"CARGO_PROFILE_RELEASE_CODEGEN_UNITS": "16"},
        )
        tag_b = resolve_release.compute_rust_env_cache_tag(
            {"RUSTFLAGS": "-C target-cpu=x86-64", "CARGO_PROFILE_RELEASE_LTO": "off"},
            {"CARGO_PROFILE_RELEASE_CODEGEN_UNITS": "16", "OTHER": "x"},
        )
        self.assertRegex(tag_a, r"^env-[0-9a-f]{8}$")
        self.assertEqual(tag_a, tag_b)

        # Target env overrides release env and changes the hash
        tag_override = resolve_release.compute_rust_env_cache_tag(
            {"CARGO_PROFILE_RELEASE_LTO": "off"},
            {"CARGO_PROFILE_RELEASE_LTO": "thin"},
        )
        self.assertNotEqual(tag_a, tag_override)

        cfg = {
            **SAMPLE_MANIFEST,
            "release": {
                **SAMPLE_MANIFEST["release"],
                "env": {"CARGO_PROFILE_RELEASE_LTO": "off"},
                "target": [
                    {
                        "id": "linux-x64",
                        "runs_on": "ubuntu-24.04",
                        "cache_shared_key": "dunting-linux-release",
                        "env": {"CARGO_PROFILE_RELEASE_CODEGEN_UNITS": "16"},
                        "commands": ["cargo build --release"],
                        "assets": ["target/packaging/*.tar.gz"],
                    }
                ],
            },
        }
        plan1 = resolve_release.resolve_release_plan(cfg, repo_hash="abcd1234", version_raw="0.5.0")
        key1 = plan1["linux_entries"][0]["cache_shared_key"]
        self.assertRegex(key1, r"^abcd1234-dunting-linux-release-env-[0-9a-f]{8}$")

        cfg2 = {
            **cfg,
            "release": {
                **cfg["release"],
                "env": {"CARGO_PROFILE_RELEASE_LTO": "thin"},
            },
        }
        plan2 = resolve_release.resolve_release_plan(cfg2, repo_hash="abcd1234", version_raw="0.5.0")
        key2 = plan2["linux_entries"][0]["cache_shared_key"]
        self.assertNotEqual(key1, key2)

    def test_cache_workspace_crates_default_true_and_override(self):
        plan = resolve_release.resolve_release_plan(SAMPLE_MANIFEST, repo_hash="abcd1234", version_raw="0.2.0")
        self.assertTrue(plan["windows_entries"][0]["cache_workspace_crates"])
        self.assertTrue(plan["linux_entries"][0]["cache_workspace_crates"])

        cfg_false = {
            **SAMPLE_MANIFEST,
            "release": {
                **SAMPLE_MANIFEST["release"],
                "target": [
                    {
                        **SAMPLE_MANIFEST["release"]["target"][0],
                        "cache_workspace_crates": False,
                    }
                ],
            },
        }
        plan_false = resolve_release.resolve_release_plan(cfg_false, repo_hash="abcd1234", version_raw="0.2.0")
        self.assertFalse(plan_false["windows_entries"][0]["cache_workspace_crates"])

        cfg_bad = {
            **SAMPLE_MANIFEST,
            "release": {
                **SAMPLE_MANIFEST["release"],
                "target": [
                    {
                        **SAMPLE_MANIFEST["release"]["target"][0],
                        "cache_workspace_crates": "maybe",
                    }
                ],
            },
        }
        with self.assertRaises(ValueError):
            resolve_release.resolve_release_plan(cfg_bad, repo_hash="abcd1234", version_raw="0.2.0")

    def test_auto_checksum_freshness_for_nightly_workspace_cache(self):
        tag_true = resolve_release.compute_rust_env_cache_tag(
            {
                "CARGO_UNSTABLE_CHECKSUM_FRESHNESS": "true",
                "CARGO_BUILD_FINGERPRINT": "content",
            },
            None,
        )
        tag_false = resolve_release.compute_rust_env_cache_tag(
            {"CARGO_UNSTABLE_CHECKSUM_FRESHNESS": "false"}, None
        )
        self.assertNotEqual(tag_true, tag_false)

        # 1. nightly-* + rust_cache=True + cache_workspace_crates=True -> auto-injects "true"
        nightly_plan = resolve_release.resolve_release_plan(
            SAMPLE_MANIFEST,
            repo_hash="abcd1234",
            version_raw="0.2.0",
            toolchain="nightly-2026-11-23",
        )
        self.assertTrue(nightly_plan["linux_entries"][0]["cargo_checksum_freshness"])
        self.assertEqual(
            nightly_plan["linux_entries"][0]["cache_shared_key"],
            f"abcd1234-release-linux-x64-{tag_true}",
        )

        # Also works when toolchain is omitted in cfg and passed from rust-toolchain.toml detection
        cfg_no_tc = {k: v for k, v in SAMPLE_MANIFEST.items() if k != "toolchain"}
        detected_nightly = resolve_release.resolve_release_plan(
            cfg_no_tc,
            repo_hash="abcd1234",
            version_raw="0.2.0",
            toolchain="NIGHTLY-2026-12-01",
        )
        self.assertTrue(detected_nightly["linux_entries"][0]["cargo_checksum_freshness"])
        self.assertTrue(detected_nightly["linux_entries"][0]["cache_shared_key"].endswith(f"-{tag_true}"))

        # 2. stable toolchain -> does NOT inject
        stable_plan = resolve_release.resolve_release_plan(
            {**SAMPLE_MANIFEST, "toolchain": "stable"},
            repo_hash="abcd1234",
            version_raw="0.2.0",
            toolchain="stable",
        )
        self.assertFalse(stable_plan["linux_entries"][0]["cargo_checksum_freshness"])
        self.assertEqual(stable_plan["linux_entries"][0]["cache_shared_key"], "abcd1234-release-linux-x64")

        # 3. cache_workspace_crates=False -> does NOT inject even on nightly
        cfg_no_ws = {
            **SAMPLE_MANIFEST,
            "release": {
                **SAMPLE_MANIFEST["release"],
                "target": [
                    {**SAMPLE_MANIFEST["release"]["target"][1], "cache_workspace_crates": False}
                ],
            },
        }
        no_ws_plan = resolve_release.resolve_release_plan(
            cfg_no_ws,
            repo_hash="abcd1234",
            version_raw="0.2.0",
            toolchain="nightly-2026-11-23",
        )
        self.assertFalse(no_ws_plan["linux_entries"][0]["cargo_checksum_freshness"])
        self.assertEqual(no_ws_plan["linux_entries"][0]["cache_shared_key"], "abcd1234-release-linux-x64")

        # 4. rust_cache=False -> does NOT inject even on nightly
        cfg_no_rc = {
            **SAMPLE_MANIFEST,
            "release": {
                **SAMPLE_MANIFEST["release"],
                "target": [
                    {**SAMPLE_MANIFEST["release"]["target"][1], "rust_cache": False}
                ],
            },
        }
        no_rc_plan = resolve_release.resolve_release_plan(
            cfg_no_rc,
            repo_hash="abcd1234",
            version_raw="0.2.0",
            toolchain="nightly-2026-11-23",
        )
        self.assertFalse(no_rc_plan["linux_entries"][0]["cargo_checksum_freshness"])
        self.assertEqual(no_rc_plan["linux_entries"][0]["cache_shared_key"], "abcd1234-release-linux-x64")

        # 5. User explicitly sets CARGO_UNSTABLE_CHECKSUM_FRESHNESS="false" -> respected
        cfg_explicit_false = {
            **SAMPLE_MANIFEST,
            "release": {
                **SAMPLE_MANIFEST["release"],
                "env": {"CARGO_UNSTABLE_CHECKSUM_FRESHNESS": "false"},
            },
        }
        explicit_plan = resolve_release.resolve_release_plan(
            cfg_explicit_false,
            repo_hash="abcd1234",
            version_raw="0.2.0",
            toolchain="nightly-2026-11-23",
        )
        self.assertFalse(explicit_plan["linux_entries"][0]["cargo_checksum_freshness"])
        self.assertEqual(
            explicit_plan["linux_entries"][0]["cache_shared_key"],
            f"abcd1234-release-linux-x64-{tag_false}",
        )

        # 6. User explicitly sets CARGO_BUILD_FINGERPRINT="mtime" -> respected without overwrite
        tag_mtime = resolve_release.compute_rust_env_cache_tag(
            {
                "CARGO_UNSTABLE_CHECKSUM_FRESHNESS": "true",
                "CARGO_BUILD_FINGERPRINT": "mtime",
            },
            None,
        )
        self.assertNotEqual(tag_true, tag_mtime)
        cfg_explicit_mtime = {
            **SAMPLE_MANIFEST,
            "release": {
                **SAMPLE_MANIFEST["release"],
                "env": {"CARGO_BUILD_FINGERPRINT": "mtime"},
            },
        }
        mtime_plan = resolve_release.resolve_release_plan(
            cfg_explicit_mtime,
            repo_hash="abcd1234",
            version_raw="0.2.0",
            toolchain="nightly-2026-11-23",
        )
        self.assertTrue(mtime_plan["linux_entries"][0]["cargo_checksum_freshness"])
        self.assertEqual(
            mtime_plan["linux_entries"][0]["cache_shared_key"],
            f"abcd1234-release-linux-x64-{tag_mtime}",
        )


class TestRunReleaseTarget(unittest.TestCase):
    def test_stamp_cargo_toml_version_updates_only_package_section(self):
        content = (
            '[package]\n'
            'name = "dunting"\n'
            'version = "0.1.0"\n'
            'edition = "2024"\n\n'
            '[dependencies]\n'
            'foo = { version = "0.1.0" }\n'
        )
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "Cargo.toml")
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)

            old_ver, changed = run_release_target.stamp_cargo_toml_version(path, "0.2.5")
            self.assertEqual(old_ver, "0.1.0")
            self.assertTrue(changed)
            with open(path, "r", encoding="utf-8") as f:
                updated = f.read()
            self.assertIn('version = "0.2.5"', updated)
            self.assertIn('foo = { version = "0.1.0" }', updated)

    def test_collect_assets_resolves_globs_and_detects_missing(self):
        with tempfile.TemporaryDirectory() as td:
            pkg_dir = os.path.join(td, "target", "packaging")
            out_dir = os.path.join(td, "out")
            os.makedirs(pkg_dir)
            zpath = os.path.join(pkg_dir, "Dunting-Portable-0.2.0-win64.zip")
            with open(zpath, "wb") as f:
                f.write(b"zip-bytes")

            collected = run_release_target.collect_assets(td, ["target/packaging/*.zip"], out_dir)
            self.assertEqual(len(collected), 1)
            self.assertTrue(os.path.isfile(os.path.join(out_dir, "Dunting-Portable-0.2.0-win64.zip")))

            with self.assertRaises(FileNotFoundError):
                run_release_target.collect_assets(td, ["target/packaging/*.msi"], out_dir)


class TestDeltaRelease(unittest.TestCase):
    def test_decompress_pjlz1_literal_rle_and_lz_backref(self):
        # Literal "ABCD" (tag=3), RLE 'X'*6 (tag=0x82, byte=ord('X')), LZ backref len=4 dist=10 (tag=0xC0, dist-1=9)
        expected = b"ABCDXXXXXXABCD"
        payload = bytearray(b"PJLZ1")
        payload.extend(struct.pack("<Q", len(expected)))
        payload.extend([3, *b"ABCD"])
        payload.extend([0x80 + (6 - 4), ord("X")])
        payload.extend([0xC0 + (4 - 4), 9, 0])
        self.assertEqual(delta_release.decompress_pjlz1(bytes(payload)), expected)

        with self.assertRaises(ValueError):
            delta_release.decompress_pjlz1(b"BADMAGIC12345678")

    def test_normalize_safe_relpath_and_infer_component(self):
        self.assertEqual(delta_release.normalize_safe_relpath("runtime\\lib\\engine.dll"), "runtime/lib/engine.dll")
        self.assertEqual(delta_release.infer_component("runtime/lib/engine.dll"), "runtime")
        self.assertEqual(delta_release.infer_component("app.exe"), "app")
        for bad in ("", "/etc/passwd", "C:\\Windows\\win.ini", "../escape.bin", "a/../../escape.bin"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    delta_release.normalize_safe_relpath(bad)

    def test_no_auth_redirect_handler_strips_auth_on_cross_origin(self):
        handler = delta_release.NoAuthRedirectHandler()
        orig = urllib.request.Request(
            "https://api.github.com/repos/org/repo/releases/assets/123",
            headers={"Authorization": "Bearer secret-token", "Accept": "application/octet-stream"},
        )
        cross = handler.redirect_request(
            orig, None, 302, "Found", {}, "https://objects.githubusercontent.com/bucket/asset.bin"
        )
        self.assertNotIn("Authorization", cross.headers)
        self.assertNotIn("Accept", cross.headers)

        same = handler.redirect_request(
            orig, None, 302, "Found", {}, "https://api.github.com/repos/org/repo/releases/assets/456"
        )
        self.assertEqual(same.headers.get("Authorization"), "Bearer secret-token")

    def test_select_historical_releases_filters_draft_current_and_window(self):
        releases = [
            {"tag_name": "v0.4.0", "draft": False, "assets": [{"name": "update-manifest-linux-x64.json"}]},
            {"tag_name": "v0.3.9", "draft": True, "assets": [{"name": "update-manifest-linux-x64.json"}]},
            {"tag_name": "v0.3.0", "draft": False, "assets": [{"name": "other.zip"}]},
            {"tag_name": "v0.2.0", "draft": False, "assets": [{"name": "update-manifest-linux-x64.json"}]},
            {"tag_name": "v0.1.0", "draft": False, "assets": [{"name": "update-manifest-linux-x64.json"}]},
            {"tag_name": "v0.0.9", "draft": False, "assets": [{"name": "update-manifest-linux-x64.json"}]},
        ]
        selected = delta_release.select_historical_releases(
            releases,
            manifest_filename="update-manifest-linux-x64.json",
            current_tag="v0.4.0",
            window=2,
        )
        self.assertEqual([r["tag_name"] for r, _ in selected], ["v0.2.0", "v0.1.0"])

    def test_run_delta_pack_first_release_and_incremental_window(self):
        with tempfile.TemporaryDirectory() as td:
            invocations: list[list[str]] = []
            seen_prev_app_bytes: list[bytes] = []

            def fake_runner(cmd: list[str]):
                invocations.append(cmd[1:])
                sub = cmd[1]
                args = cmd[2:]
                if sub == "pack-manifest":
                    out_dir = args[args.index("--out-dir") + 1]
                    out_manifest = args[args.index("--out-manifest") + 1]
                    if "--prev-dir" in args:
                        prev_dir = args[args.index("--prev-dir") + 1]
                        prev_app = os.path.join(prev_dir, "app.bin")
                        with open(prev_app, "rb") as pf:
                            seen_prev_app_bytes.append(pf.read())
                    os.makedirs(out_dir, exist_ok=True)
                    with open(out_manifest, "w", encoding="utf-8") as mf:
                        json.dump({"schema_version": 1, "files": []}, mf)
                    with open(os.path.join(out_dir, "app.bin.pjlz"), "wb") as af:
                        af.write(b"packed-bytes")
                elif sub == "verify-manifest":
                    manifest_p = args[args.index("--manifest") + 1]
                    self.assertTrue(os.path.isfile(manifest_p))
                else:
                    raise AssertionError(f"Unexpected subcommand: {sub}")

            delta_root = os.path.join(td, "portable")
            os.makedirs(os.path.join(delta_root, "runtime"), exist_ok=True)
            with open(os.path.join(delta_root, "app.bin"), "wb") as f:
                f.write(b"new-binary-payload-v2")
            with open(os.path.join(delta_root, "runtime", "libengine.so"), "wb") as f:
                f.write(b"immutable-runtime-bytes")

            # Case 1: First release (no historical releases)
            out_dir_first = os.path.join(td, "out_first")
            os.makedirs(out_dir_first)
            with open(os.path.join(out_dir_first, "example-0.1.0-linux.tar.gz"), "wb") as f:
                f.write(b"full-archive-bytes")

            delta_cfg = resolve_release.resolve_delta_config({
                "enabled": True,
                "window": 3,
                "immutable_components": ["runtime"],
            })
            res_first = delta_release.run_delta_pack(
                target_id="linux-x64",
                delta_root=delta_root,
                delta_platform="linux-x64",
                version="0.1.0",
                tag="v0.1.0",
                is_prerelease=False,
                delta_cfg=delta_cfg,
                out_dir=out_dir_first,
                target_repo="example-org/private-app",
                public_release_repo="example-org/public-releases",
                token="dummy-token",
                updater_bin="pengj-updater",
                command_runner=fake_runner,
                releases_fetcher=lambda repo, tok: [],
            )
            self.assertEqual(res_first["prev_manifests_count"], 0)
            self.assertEqual(res_first["prev_baselines_count"], 0)
            self.assertTrue(os.path.isfile(os.path.join(out_dir_first, "update-manifest-linux-x64.json")))
            self.assertTrue(os.path.isfile(os.path.join(out_dir_first, "app.bin.pjlz")))

            # Case 2: Incremental release with historical manifest & PJLZ1 baseline
            old_app_raw = b"old-binary-payload-v1"
            old_app_lz = _encode_pjlz1_literal(old_app_raw)
            hist_manifest = {
                "schema_version": 1,
                "version": "0.1.0",
                "files": [
                    {
                        "path": "app.bin",
                        "sha256": hashlib.sha256(old_app_raw).hexdigest(),
                        "component": "app",
                        "archive_url": "https://github.com/example-org/public-releases/releases/download/v0.1.0/app-v1.pjlz",
                        "archive_sha256": hashlib.sha256(old_app_lz).hexdigest(),
                        "compression": "lz",
                    },
                    {
                        "path": "runtime/libengine.so",
                        "sha256": hashlib.sha256(b"immutable-runtime-bytes").hexdigest(),
                        "component": "runtime",
                        "archive_url": "https://github.com/example-org/public-releases/releases/download/v0.1.0/runtime.pjlz",
                        "archive_sha256": "deadbeef",
                        "compression": "lz",
                    },
                ],
            }
            hist_manifest_bytes = json.dumps(hist_manifest).encode("utf-8")
            downloaded_names: list[str] = []

            def fake_downloader(rel_obj, asset_name, fallback_url, token):
                downloaded_names.append(asset_name)
                if asset_name == "update-manifest-linux-x64.json":
                    return hist_manifest_bytes
                if asset_name == "app-v1.pjlz":
                    return old_app_lz
                raise AssertionError(f"Unexpected asset download: {asset_name}")

            out_dir_inc = os.path.join(td, "out_inc")
            os.makedirs(out_dir_inc)
            res_inc = delta_release.run_delta_pack(
                target_id="linux-x64",
                delta_root=delta_root,
                delta_platform="linux-x64",
                version="0.2.0",
                tag="v0.2.0",
                is_prerelease=False,
                delta_cfg=delta_cfg,
                out_dir=out_dir_inc,
                target_repo="example-org/private-app",
                public_release_repo="example-org/public-releases",
                token="dummy-token",
                updater_bin="pengj-updater",
                command_runner=fake_runner,
                releases_fetcher=lambda repo, tok: [
                    {
                        "tag_name": "v0.1.0",
                        "draft": False,
                        "assets": [
                            {"name": "update-manifest-linux-x64.json", "browser_download_url": "https://example/m.json"},
                            {"name": "app-v1.pjlz", "browser_download_url": "https://example/app-v1.pjlz"},
                        ],
                    }
                ],
                asset_downloader=fake_downloader,
            )
            self.assertEqual(res_inc["prev_manifests_count"], 1)
            self.assertEqual(res_inc["prev_baselines_count"], 1)
            # Immutable runtime file was NOT downloaded
            self.assertEqual(downloaded_names, ["update-manifest-linux-x64.json", "app-v1.pjlz"])

            self.assertEqual(seen_prev_app_bytes, [old_app_raw])
            # 2 calls for first release + 2 calls for incremental release
            self.assertEqual(len(invocations), 4)
            self.assertEqual(invocations[0][0], "pack-manifest")
            self.assertIn("--full-package-url", invocations[0])
            self.assertEqual(invocations[1][0], "verify-manifest")
            self.assertEqual(invocations[2][0], "pack-manifest")
            self.assertIn("--prev-manifest", invocations[2])
            self.assertIn("--prev-dir", invocations[2])
            self.assertEqual(invocations[3][0], "verify-manifest")

    def test_probe_and_native_decompress_with_graceful_fallback(self):
        raw = b"native-decompress-test-payload-0123456789" * 4
        compressed = _encode_pjlz1_literal(raw)

        with tempfile.TemporaryDirectory() as td:
            # Fake new pengj-updater supporting `decompress <in> <out>`
            new_bin = os.path.join(td, "pengj-updater-new")
            with open(new_bin, "w", encoding="utf-8") as f:
                f.write(
                    f"#!{sys.executable}\n"
                    "import struct, sys\n"
                    "args = sys.argv[1:]\n"
                    "if args == ['decompress', '--help'] or args == ['--help']:\n"
                    "    print('decompress <IN> <OUT>')\n"
                    "    sys.exit(0)\n"
                    "if len(args) == 3 and args[0] == 'decompress':\n"
                    "    data = open(args[1], 'rb').read()\n"
                    "    assert data[:5] == b'PJLZ1'\n"
                    "    out = bytearray()\n"
                    "    c = 13\n"
                    "    while c < len(data):\n"
                    "        n = data[c] + 1; c += 1\n"
                    "        out.extend(data[c:c+n]); c += n\n"
                    "    open(args[2], 'wb').write(out)\n"
                    "    sys.exit(0)\n"
                    "sys.exit(1)\n"
                )
            os.chmod(new_bin, os.stat(new_bin).st_mode | stat.S_IXUSR)

            # Fake old pengj-updater without `decompress` subcommand
            old_bin = os.path.join(td, "pengj-updater-old")
            with open(old_bin, "w", encoding="utf-8") as f:
                f.write(
                    f"#!{sys.executable}\n"
                    "import sys\n"
                    "if sys.argv[1:] == ['--help']:\n"
                    "    print('COMMANDS: pack-manifest verify-manifest')\n"
                    "    sys.exit(0)\n"
                    "sys.stderr.write('unknown subcommand decompress\\n')\n"
                    "sys.exit(1)\n"
                )
            os.chmod(old_bin, os.stat(old_bin).st_mode | stat.S_IXUSR)

            delta_release.clear_native_decompress_cache()
            self.assertTrue(delta_release.probe_native_decompress(new_bin))
            self.assertFalse(delta_release.probe_native_decompress(old_bin))

            out_native = os.path.join(td, "out_native.bin")
            mode_native = delta_release.decompress_pjlz1_to_file(compressed, out_native, updater_bin=new_bin)
            self.assertEqual(mode_native, "native")
            self.assertEqual(Path(out_native).read_bytes(), raw)

            out_old = os.path.join(td, "out_old.bin")
            mode_old = delta_release.decompress_pjlz1_to_file(compressed, out_old, updater_bin=old_bin)
            self.assertEqual(mode_old, "python")
            self.assertEqual(Path(out_old).read_bytes(), raw)

            # Even if forced use_native=True on old_bin, it gracefully falls back to pure Python
            out_fb = os.path.join(td, "out_fb.bin")
            mode_fb = delta_release.decompress_pjlz1_to_file(compressed, out_fb, updater_bin=old_bin, use_native=True)
            self.assertEqual(mode_fb, "python")
            self.assertEqual(Path(out_fb).read_bytes(), raw)

    def test_run_delta_pack_concurrent_downloads_preserve_deterministic_order(self):
        with tempfile.TemporaryDirectory() as td:
            delta_root = os.path.join(td, "portable")
            os.makedirs(delta_root, exist_ok=True)
            with open(os.path.join(delta_root, "app.bin"), "wb") as f:
                f.write(b"v4-current")

            payloads = {
                "v0.3.0": b"v3-payload",
                "v0.2.0": b"v2-payload",
                "v0.1.0": b"v1-payload",
            }
            manifests = {}
            archives = {}
            releases = []
            for tag, raw in payloads.items():
                lz = _encode_pjlz1_literal(raw)
                aname = f"app-{tag}.pjlz"
                archives[aname] = lz
                manifests[tag] = json.dumps({
                    "schema_version": 1,
                    "version": tag.lstrip("v"),
                    "files": [
                        {
                            "path": "app.bin",
                            "sha256": hashlib.sha256(raw).hexdigest(),
                            "component": "app",
                            "archive_url": f"https://example/{aname}",
                            "archive_sha256": hashlib.sha256(lz).hexdigest(),
                            "compression": "lz",
                        }
                    ],
                }).encode("utf-8")
                releases.append({
                    "tag_name": tag,
                    "draft": False,
                    "assets": [
                        {"name": "update-manifest-linux-x64.json", "browser_download_url": f"https://example/{tag}/m.json"},
                        {"name": aname, "browser_download_url": f"https://example/{aname}"},
                    ],
                })

            lock = threading.Lock()
            in_flight = 0
            max_in_flight = 0

            def concurrent_downloader(rel_obj, asset_name, fallback_url, token):
                nonlocal in_flight, max_in_flight
                with lock:
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                time.sleep(0.05)
                try:
                    if asset_name == "update-manifest-linux-x64.json":
                        return manifests[rel_obj["tag_name"]]
                    return archives[asset_name]
                finally:
                    with lock:
                        in_flight -= 1

            captured_prev_dirs: list[bytes] = []

            def fake_runner(cmd: list[str]):
                sub = cmd[1]
                args = cmd[2:]
                if sub == "pack-manifest":
                    out_dir = args[args.index("--out-dir") + 1]
                    out_manifest = args[args.index("--out-manifest") + 1]
                    for i, a in enumerate(args):
                        if a == "--prev-dir":
                            captured_prev_dirs.append(Path(args[i + 1], "app.bin").read_bytes())
                    os.makedirs(out_dir, exist_ok=True)
                    Path(out_manifest).write_text("{}", encoding="utf-8")

            out_dir = os.path.join(td, "out")
            os.makedirs(out_dir)
            delta_cfg = resolve_release.resolve_delta_config({"enabled": True, "window": 3})
            res = delta_release.run_delta_pack(
                target_id="linux-x64",
                delta_root=delta_root,
                delta_platform="linux-x64",
                version="0.4.0",
                tag="v0.4.0",
                is_prerelease=False,
                delta_cfg=delta_cfg,
                out_dir=out_dir,
                target_repo="org/app",
                token="tok",
                updater_bin="nonexistent-pengj-updater-for-test",
                releases_fetcher=lambda r, t: releases,
                asset_downloader=concurrent_downloader,
                command_runner=fake_runner,
            )
            self.assertEqual(res["prev_manifests_count"], 3)
            self.assertEqual(res["prev_baselines_count"], 3)
            self.assertGreaterEqual(max_in_flight, 2)
            # Deterministic order matching release window (v0.3.0, v0.2.0, v0.1.0)
            self.assertEqual(captured_prev_dirs, [b"v3-payload", b"v2-payload", b"v1-payload"])


class TestPublishRelease(unittest.TestCase):
    def test_generate_sha256sums_skips_sha_files(self):
        with tempfile.TemporaryDirectory() as td:
            f1 = os.path.join(td, "a.zip")
            f2 = os.path.join(td, "b.exe")
            f3 = os.path.join(td, "a.zip.sha256")
            with open(f1, "wb") as fh:
                fh.write(b"hello")
            with open(f2, "wb") as fh:
                fh.write(b"world")
            with open(f3, "w", encoding="utf-8") as fh:
                fh.write("ignored")

            sums_path, entries = publish_release.generate_sha256sums(td)
            self.assertEqual([e[0] for e in entries], ["a.zip", "b.exe"])
            h1 = hashlib.sha256(b"hello").hexdigest()
            h2 = hashlib.sha256(b"world").hexdigest()
            with open(sums_path, "r", encoding="utf-8") as fh:
                text = fh.read()
            self.assertEqual(text, f"{h1}  a.zip\n{h2}  b.exe\n")

    def test_guess_content_type_json(self):
        self.assertEqual(
            publish_release.guess_content_type("update-manifest-windows-x64.json"),
            "application/json; charset=utf-8",
        )

    def test_build_release_payload_auto_vs_custom_notes(self):
        auto_p = publish_release.build_release_payload(
            tag="v0.2.0",
            sha="deadbeef",
            name="Dunting v0.2.0",
            draft=False,
            prerelease=False,
            release_notes="",
        )
        self.assertTrue(auto_p["generate_release_notes"])
        self.assertNotIn("body", auto_p)

        custom_p = publish_release.build_release_payload(
            tag="v0.2.0",
            sha="deadbeef",
            name="Dunting v0.2.0",
            draft=True,
            prerelease=True,
            release_notes="Custom changelog",
        )
        self.assertFalse(custom_p["generate_release_notes"])
        self.assertEqual(custom_p["body"], "Custom changelog")

    def test_build_release_payload_omits_target_commitish_when_sha_is_none(self):
        mirror_p = publish_release.build_release_payload(
            tag="v0.2.0",
            sha=None,
            name="Example v0.2.0",
            draft=False,
            prerelease=False,
            release_notes="Mirrored notes",
        )
        self.assertNotIn("target_commitish", mirror_p)
        self.assertEqual(mirror_p["tag_name"], "v0.2.0")
        self.assertEqual(mirror_p["body"], "Mirrored notes")
        self.assertFalse(mirror_p["generate_release_notes"])

        empty_sha_p = publish_release.build_release_payload(
            tag="v0.2.0",
            sha="   ",
            name="Example v0.2.0",
            draft=True,
            prerelease=True,
            release_notes="",
        )
        self.assertNotIn("target_commitish", empty_sha_p)
        self.assertTrue(empty_sha_p["generate_release_notes"])

    def test_upload_assets_concurrently_schedules_largest_first(self):
        with tempfile.TemporaryDirectory() as td:
            files = []
            for name, sz in (("small.txt", 10), ("large.zip", 5000), ("medium.tar.gz", 500)):
                fp = os.path.join(td, name)
                Path(fp).write_bytes(b"x" * sz)
                files.append((name, fp, sz))

            started_order: list[str] = []
            lock = threading.Lock()
            in_flight = 0
            max_in_flight = 0

            def fake_uploader(token, upload_base_url, file_path, **kwargs):
                nonlocal in_flight, max_in_flight
                with lock:
                    started_order.append(os.path.basename(file_path))
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                time.sleep(0.03)
                with lock:
                    in_flight -= 1
                return {"name": os.path.basename(file_path)}

            tasks = [
                {
                    "label": "private",
                    "repo": "org/priv",
                    "release_id": 1,
                    "upload_base_url": "https://uploads.github.com/repos/org/priv/releases/1/assets",
                    "file_path": fp,
                    "name": name,
                    "size": sz,
                }
                for name, fp, sz in files
            ]
            # Sequential check of largest-first ordering (max_workers=1)
            res_seq = publish_release.upload_assets_concurrently("tok", tasks, max_workers=1, uploader=fake_uploader)
            self.assertEqual(len(res_seq), 3)
            self.assertEqual(started_order, ["large.zip", "medium.tar.gz", "small.txt"])

            # Concurrent execution check (max_workers=6)
            started_order.clear()
            res_par = publish_release.upload_assets_concurrently("tok", tasks, max_workers=6, uploader=fake_uploader)
            self.assertEqual(len(res_par), 3)
            self.assertGreaterEqual(max_in_flight, 2)

    def test_upload_asset_with_retry_handles_422_already_exists_idempotently(self):
        with tempfile.TemporaryDirectory() as td:
            fp = os.path.join(td, "app.zip")
            Path(fp).write_bytes(b"zip-content")

            attempts = {"n": 0}
            gh_calls: list[tuple[str, str]] = []
            sleeps: list[float] = []

            class _FakeResp:
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False
                def read(self):
                    return b'{"id": 1001, "name": "app.zip"}'

            def fake_urlopen(req, timeout=180):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    body = json.dumps({"message": "Validation Failed", "errors": [{"code": "already_exists"}]}).encode("utf-8")
                    raise urllib.error.HTTPError(req.full_url, 422, "Unprocessable Entity", {}, io.BytesIO(body))
                return _FakeResp()

            def fake_gh(token, method, url, body=None):
                gh_calls.append((method, url))
                if method == "GET":
                    return [{"id": 999, "name": "app.zip"}, {"id": 888, "name": "other.zip"}]
                return {}

            with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen),                  mock.patch.object(publish_release, "gh", side_effect=fake_gh):
                res = publish_release.upload_asset_with_retry(
                    "tok",
                    "https://uploads.github.com/repos/org/app/releases/42/assets",
                    fp,
                    retries=4,
                    sleep_fn=sleeps.append,
                )
            self.assertEqual(res["id"], 1001)
            self.assertEqual(attempts["n"], 2)
            self.assertEqual(gh_calls, [
                ("GET", "https://api.github.com/repos/org/app/releases/42/assets?per_page=100"),
                ("DELETE", "https://api.github.com/repos/org/app/releases/assets/999"),
            ])
            self.assertEqual(len(sleeps), 1)

    def test_upload_asset_with_retry_respects_retry_after_on_429_403_5xx_and_fails_fast_on_400(self):
        with tempfile.TemporaryDirectory() as td:
            fp = os.path.join(td, "app.zip")
            Path(fp).write_bytes(b"zip-content")

            class _FakeResp:
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False
                def read(self):
                    return b'{"ok": true}'

            responses = [
                urllib.error.HTTPError("https://u", 429, "Too Many Requests", {"Retry-After": "7"}, io.BytesIO(b"rate limit")),
                urllib.error.HTTPError("https://u", 403, "Forbidden", {"Retry-After": "3"}, io.BytesIO(b"secondary limit")),
                urllib.error.HTTPError("https://u", 503, "Service Unavailable", {}, io.BytesIO(b"unavailable")),
                _FakeResp(),
            ]
            idx = {"i": 0}
            sleeps: list[float] = []

            def fake_urlopen(req, timeout=180):
                item = responses[idx["i"]]
                idx["i"] += 1
                if isinstance(item, Exception):
                    raise item
                return item

            with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
                res = publish_release.upload_asset_with_retry(
                    "tok",
                    "https://uploads.github.com/repos/org/app/releases/42/assets",
                    fp,
                    retries=4,
                    sleep_fn=sleeps.append,
                )
            self.assertEqual(res, {"ok": True})
            self.assertEqual(sleeps[0], 7.0)
            self.assertEqual(sleeps[1], 3.0)
            self.assertGreaterEqual(sleeps[2], 8.0)

            # Non-retryable HTTP 400 fails immediately without sleeping
            sleeps_400: list[float] = []
            def fake_400(req, timeout=180):
                raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b"bad"))
            with mock.patch.object(urllib.request, "urlopen", side_effect=fake_400):
                with self.assertRaises(urllib.error.HTTPError):
                    publish_release.upload_asset_with_retry(
                        "tok",
                        "https://uploads.github.com/repos/org/app/releases/42/assets",
                        fp,
                        retries=4,
                        sleep_fn=sleeps_400.append,
                    )
            self.assertEqual(sleeps_400, [])

    def test_publish_main_creates_both_releases_before_merged_concurrent_upload(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "app.zip").write_bytes(b"zip-bytes")
            events: list[str] = []
            lock = threading.Lock()

            def fake_gh(token, method, url, payload=None):
                with lock:
                    events.append(f"gh:{method}:{url}")
                if url.endswith("/repos/Org/priv/releases"):
                    return {
                        "id": 10,
                        "html_url": "https://github.com/Org/priv/releases/tag/v1.0.0",
                        "upload_url": "https://uploads.github.com/repos/Org/priv/releases/10/assets{?name}",
                        "body": "ok",
                    }
                if url.endswith("/repos/Org/pub/releases"):
                    return {
                        "id": 20,
                        "html_url": "https://github.com/Org/pub/releases/tag/v1.0.0",
                        "upload_url": "https://uploads.github.com/repos/Org/pub/releases/20/assets{?name}",
                        "body": "ok",
                    }
                raise AssertionError(f"Unexpected gh call: {method} {url}")

            def fake_upload(token, upload_base_url, file_path, **kwargs):
                with lock:
                    events.append(f"upload:{kwargs.get('repo')}:{os.path.basename(file_path)}")
                return {"ok": True}

            env = {
                "TARGET_REPO": "Org/priv",
                "TARGET_TOKEN": "tok",
                "RELEASE_TAG": "v1.0.0",
                "RELEASE_NAME": "v1.0.0",
                "RELEASE_SHA": "abcdef1234",
                "IS_PRERELEASE": "false",
                "IS_DRAFT": "false",
                "DRY_RUN": "false",
                "RELEASE_NOTES": "### ✨ 新功能\n\n- 支持加速发版",
                "RELEASE_NOTES_SOURCE": "curated_file",
                "PUBLIC_RELEASE_REPO_B64": resolve_release.encode_public_release_repo("Org/pub"),
                "ASSETS_DIR": td,
            }
            with mock.patch.dict(os.environ, env, clear=False),                  mock.patch.object(publish_release, "gh", side_effect=fake_gh),                  mock.patch.object(publish_release, "upload_asset_with_retry", side_effect=fake_upload):
                publish_release.main()

            # Both releases must be created BEFORE any upload begins
            self.assertEqual(events[:2], [
                "gh:POST:https://api.github.com/repos/Org/priv/releases",
                "gh:POST:https://api.github.com/repos/Org/pub/releases",
            ])
            uploads = sorted(events[2:])
            self.assertEqual(uploads, [
                "upload:Org/priv:SHA256SUMS.txt",
                "upload:Org/priv:app.zip",
                "upload:Org/pub:SHA256SUMS.txt",
                "upload:Org/pub:app.zip",
            ])


class TestWorkflowYamlValidity(unittest.TestCase):
    def test_all_workflow_yaml_files_parse_and_release_guardrails(self):
        wf_dir = REPO_ROOT / ".github" / "workflows"
        wf_files = sorted(wf_dir.glob("*.yml"))
        self.assertTrue(wf_files)
        if yaml is not None:
            for wf in wf_files:
                with self.subTest(workflow=wf.name):
                    parsed = yaml.safe_load(wf.read_text(encoding="utf-8"))
                    self.assertIsInstance(parsed, dict)
                    self.assertIn("jobs", parsed)

        release_wf = (wf_dir / "release-run.yml").read_text(encoding="utf-8")
        self.assertIn("delta_release.py --install-only", release_wf)
        self.assertIn('delta_release.py "${{ matrix.target.id }}"', release_wf)
        for slot in range(4):
            self.assertIn(f"matrix.target.extra_cache_{slot}_path", release_wf)
        self.assertIn("public_release_repo_b64: ${{ steps.meta.outputs.public_release_repo_b64 }}", release_wf)
        self.assertNotIn("steps.meta.outputs.public_release_repo}", release_wf)
        self.assertNotIn("steps.meta.outputs.public_release_repo ", release_wf)
        self.assertEqual(
            release_wf.count("PUBLIC_RELEASE_REPO_B64: ${{ needs.resolve.outputs.public_release_repo_b64 }}"),
            11,
        )
        # Progressive non-blocking release contract: open draft in resolve, upload primary & delta, promote-preview, finalize to Latest
        self.assertIn("publish_release.py --mode open", release_wf)
        self.assertIn("publish_release.py --mode upload", release_wf)
        self.assertIn("publish_release.py --mode promote-preview", release_wf)
        self.assertIn("publish_release.py --mode finalize", release_wf)
        self.assertIn("release_id: ${{ steps.open_release.outputs.release_id }}", release_wf)
        self.assertIn("mirror_release_id: ${{ steps.open_release.outputs.mirror_release_id }}", release_wf)
        for section_name in ("build-linux:", "build-windows:"):
            sec = release_wf.split(section_name, 1)[1].split("\n  publish:", 1)[0]
            self.assertLess(
                sec.index("name: Build & package release target"),
                sec.index("name: Upload primary release assets immediately (before delta & post-cache)"),
            )
            self.assertLess(
                sec.index("name: Upload primary release assets immediately (before delta & post-cache)"),
                sec.index("name: Generate delta manifest & patches"),
            )
            self.assertLess(
                sec.index("name: Generate delta manifest & patches"),
                sec.index("name: Upload delta release assets immediately (before post-cache)"),
            )
            self.assertLess(
                sec.index("name: Upload delta release assets immediately (before post-cache)"),
                sec.index("name: Promote release from Draft to Preview (first completed platform)"),
            )
        self.assertIn('CARGO_TERM_QUIET: "true"', release_wf)
        self.assertNotIn('CARGO_TERM_QUIET: "false"', release_wf)
        self.assertEqual(
            release_wf.count("RELEASE_AUTO_CHECKSUM_FRESHNESS: ${{ matrix.target.cargo_checksum_freshness && 'true' || 'false' }}"),
            2,
        )
        self.assertIn("Add-MpPreference -ExclusionPath", release_wf)
        self.assertIn("$env:USERPROFILE", release_wf)
        # Ensure Windows Defender exclusion appears after Checkout worker scripts and before Checkout target repo & caches in build-windows
        win_section = release_wf.split("build-windows:", 1)[1]
        self.assertLess(
            win_section.index("name: Checkout worker scripts"),
            win_section.index("Add-MpPreference -ExclusionPath"),
        )
        self.assertLess(
            win_section.index("Add-MpPreference -ExclusionPath"),
            win_section.index("name: Checkout target repo"),
        )
        self.assertLess(
            win_section.index("Add-MpPreference -ExclusionPath"),
            win_section.index("name: Cache Cargo registry & git deps"),
        )
        # Ensure Swatinem/rust-cache@v2 and native Cargo/target caches satisfy the split caching contract
        if yaml is not None:
            parsed_rel = yaml.safe_load(release_wf)
            for job_name in ("build-linux", "build-windows"):
                steps = parsed_rel["jobs"][job_name]["steps"]
                step_names = [s.get("name") for s in steps]

                rust_cache_steps = [
                    s for s in steps
                    if str(s.get("uses") or "").startswith("Swatinem/rust-cache")
                ]
                self.assertEqual(len(rust_cache_steps), 1)
                self.assertEqual(
                    rust_cache_steps[0].get("if"),
                    "matrix.target.rust_cache == true && matrix.target.cache_workspace_crates == false",
                )
                with_cfg = rust_cache_steps[0]["with"]
                self.assertIn("shared-key", with_cfg)
                self.assertIs(with_cfg.get("cache-targets"), True)
                self.assertIs(with_cfg.get("cache-workspace-crates"), False)
                self.assertNotIn("key", with_cfg)

                cargo_cache_steps = [
                    s for s in steps if s.get("name") == "Cache Cargo registry & git deps"
                ]
                self.assertEqual(len(cargo_cache_steps), 1)
                cc_step = cargo_cache_steps[0]
                self.assertEqual(cc_step["uses"], "actions/cache@v6")
                self.assertEqual(
                    cc_step["if"],
                    "matrix.target.rust_cache == true && matrix.target.cache_workspace_crates == true",
                )
                cc_with = cc_step["with"]
                for expected_path in (
                    "~/.cargo/registry/index",
                    "~/.cargo/registry/cache",
                    "~/.cargo/registry/src/*/*-sys-*",
                    "~/.cargo/git/db",
                    "~/.cargo/git/checkouts",
                ):
                    self.assertIn(expected_path, cc_with["path"])
                self.assertEqual(
                    cc_with["key"],
                    "release-cargo-${{ runner.os }}-${{ needs.resolve.outputs.repo_hash }}-${{ hashFiles('target/Cargo.lock') }}",
                )
                self.assertIn(
                    "release-cargo-${{ runner.os }}-${{ needs.resolve.outputs.repo_hash }}-",
                    cc_with["restore-keys"],
                )

                sub_steps = [s for s in steps if s.get("id") == "sub_hash"]
                self.assertEqual(len(sub_steps), 1)
                self.assertIn("git -C target submodule status", sub_steps[0]["run"])
                self.assertIn("hash=nosub", sub_steps[0]["run"])

                rel_cache_steps = [
                    s for s in steps if s.get("name") == "Cache release target artifacts"
                ]
                self.assertEqual(len(rel_cache_steps), 1)
                rc_step = rel_cache_steps[0]
                self.assertEqual(rc_step["uses"], "actions/cache@v6")
                self.assertEqual(
                    rc_step["if"],
                    "matrix.target.rust_cache == true && matrix.target.cache_workspace_crates == true",
                )
                rc_with = rc_step["with"]
                for expected_path in (
                    "target/target/release/deps",
                    "target/target/release/.fingerprint",
                    "target/target/release/build",
                ):
                    self.assertIn(expected_path, rc_with["path"])
                self.assertIn("steps.sub_hash.outputs.hash", rc_with["key"])
                self.assertIn("matrix.target.cache_shared_key", rc_with["key"])
                self.assertIn("hashFiles('target/Cargo.lock', 'target/rust-toolchain.toml')", rc_with["key"])
                self.assertIn("release-target-${{ runner.os }}-${{ matrix.target.cache_shared_key }}-", rc_with["restore-keys"])

                # Ordering: native Cargo cache before release target cache
                self.assertLess(
                    step_names.index("Cache Cargo registry & git deps"),
                    step_names.index("Cache release target artifacts"),
                )
                if job_name == "build-windows":
                    self.assertLess(
                        step_names.index("Checkout worker scripts"),
                        step_names.index("Exclude workspace & cargo from Windows Defender (best-effort)"),
                    )
                    self.assertLess(
                        step_names.index("Exclude workspace & cargo from Windows Defender (best-effort)"),
                        step_names.index("Checkout target repo"),
                    )
                    self.assertLess(
                        step_names.index("Exclude workspace & cargo from Windows Defender (best-effort)"),
                        step_names.index("Cache Cargo registry & git deps"),
                    )




class TestDeltaReleaseEd25519Signing(unittest.TestCase):
    def test_rfc8032_vectors_and_all_zero_seed_rejection(self):
        # RFC 8032 Section 7.1 TEST 1 (empty message)
        seed1 = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
        pub1 = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
        sig1 = "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
        self.assertEqual(delta_release.derive_ed25519_public_key_hex(seed1), pub1)
        self.assertEqual(delta_release.ed25519_sign(bytes.fromhex(seed1), b"").hex(), sig1)
        self.assertTrue(delta_release.ed25519_verify(bytes.fromhex(pub1), b"", bytes.fromhex(sig1)))

        # RFC 8032 Section 7.1 TEST 2 (1-byte message 0x72)
        seed2 = "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb"
        pub2 = "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c"
        sig2 = "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
        self.assertEqual(delta_release.derive_ed25519_public_key_hex(seed2), pub2)
        self.assertEqual(delta_release.ed25519_sign(bytes.fromhex(seed2), b"\x72").hex(), sig2)
        self.assertTrue(delta_release.ed25519_verify(bytes.fromhex(pub2), b"\x72", bytes.fromhex(sig2)))
        self.assertFalse(delta_release.ed25519_verify(bytes.fromhex(pub2), b"\x73", bytes.fromhex(sig2)))

        # Reject all-zero seed & malformed keys
        with self.assertRaises(ValueError):
            delta_release.derive_ed25519_public_key_hex("00" * 32)
        with self.assertRaises(ValueError):
            delta_release.derive_ed25519_public_key_hex("abcd")
        with self.assertRaises(ValueError):
            delta_release.derive_ed25519_public_key_hex("z" * 64)

    def test_sign_manifest_file_and_tamper_detection(self):
        seed_hex = "42" * 32
        manifest = {
            "schema_version": 1,
            "version": "0.2.0",
            "channel": "stable",
            "platform": "windows-x64",
            "published_at": "2026-12-13T00:00:00Z",
            "files": [
                {
                    "path": "app.exe",
                    "sha256": "a" * 64,
                    "size": 100,
                    "executable": True,
                    "component": "app",
                    "archive_url": "https://example.invalid/app.pjlz",
                    "archive_sha256": "b" * 64,
                    "archive_size": 50,
                    "compression": "lz",
                }
            ],
            "deltas": [],
            "removed_files": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            mpath = os.path.join(tmp, "update-manifest-windows-x64.json")
            with open(mpath, "w", encoding="utf-8") as f:
                json.dump(manifest, f, indent=2)
            sig_hex, pub_hex = delta_release.sign_manifest_file(mpath, seed_hex)
            self.assertEqual(len(sig_hex), 128)
            self.assertEqual(len(pub_hex), 64)
            with open(mpath, "r", encoding="utf-8") as f:
                signed_doc = json.load(f)
            self.assertEqual(signed_doc["signature_ed25519_hex"], sig_hex)
            payload = delta_release.canonical_manifest_signing_bytes(signed_doc)
            self.assertTrue(delta_release.ed25519_verify(bytes.fromhex(pub_hex), payload, bytes.fromhex(sig_hex)))

            # Tampered manifest must fail verification
            signed_doc["version"] = "0.2.1"
            tampered_payload = delta_release.canonical_manifest_signing_bytes(signed_doc)
            self.assertFalse(delta_release.ed25519_verify(bytes.fromhex(pub_hex), tampered_payload, bytes.fromhex(sig_hex)))

    def test_derive_public_key_env_cli_injects_or_skips_gracefully(self):
        import subprocess
        script = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts", "delta_release.py")
        with tempfile.TemporaryDirectory() as tmp:
            gh_env = os.path.join(tmp, "github.env")
            # Unset -> smooth degradation, nothing written
            env_unset = os.environ.copy()
            env_unset.pop("RELEASE_ED25519_PRIVATE_KEY_HEX", None)
            env_unset["GITHUB_ENV"] = gh_env
            res = subprocess.run([sys.executable, script, "--derive-public-key-env"], env=env_unset, capture_output=True, text=True, check=True)
            self.assertFalse(os.path.exists(gh_env))
            self.assertIn("not configured", res.stdout)

            # Set -> writes UNBOUND_RELEASE_ED25519_PUBLIC_KEY_HEX
            seed_hex = "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb"
            expected_pub = "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c"
            env_set = os.environ.copy()
            env_set["RELEASE_ED25519_PRIVATE_KEY_HEX"] = seed_hex
            env_set["GITHUB_ENV"] = gh_env
            res2 = subprocess.run([sys.executable, script, "--derive-public-key-env"], env=env_set, capture_output=True, text=True, check=True)
            self.assertNotIn(seed_hex, res2.stdout)
            with open(gh_env, "r", encoding="utf-8") as f:
                written = f.read()
            self.assertIn(f"UNBOUND_RELEASE_ED25519_PUBLIC_KEY_HEX={expected_pub}", written)



class TestProgressiveReleaseModes(unittest.TestCase):
    def test_open_upload_two_stages_and_finalize(self):
        import base64
        import json
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            gh_out = Path(tmp) / "gh_output.txt"
            assets_dir = Path(tmp) / "release-out"
            assets_dir.mkdir()
            meta_dir = Path(tmp) / "release-meta"
            finalize_dir = Path(tmp) / "release-finalize"
            summary_file = Path(tmp) / "summary.md"

            pub_b64 = base64.b64encode(b"Org/pub-releases").decode("ascii")
            notes_b64 = base64.b64encode(b"### Highlights\n\n- Fast release").decode("ascii")

            # 1. open mode
            created_calls = []

            def fake_gh(token, method, url, body=None):
                created_calls.append((method, url, body))
                if method == "GET":
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
                if "Org/priv/releases" in url:
                    return {
                        "id": 1001,
                        "html_url": "https://github.com/Org/priv/releases/tag/v1.2.3",
                        "upload_url": "https://uploads.github.com/repos/Org/priv/releases/1001/assets{?name,label}",
                        "body": "### Highlights\n\n- Fast release",
                    }
                if "Org/pub-releases/releases" in url:
                    return {
                        "id": 2002,
                        "html_url": "https://github.com/Org/pub-releases/releases/tag/v1.2.3",
                        "upload_url": "https://uploads.github.com/repos/Org/pub-releases/releases/2002/assets{?name,label}",
                    }
                raise AssertionError(f"unexpected gh call: {method} {url}")

            env_open = {
                "TARGET_REPO": "Org/priv",
                "TARGET_TOKEN": "tok",
                "PUBLIC_RELEASE_REPO_B64": pub_b64,
                "RELEASE_TAG": "v1.2.3",
                "RELEASE_NAME": "v1.2.3",
                "RELEASE_SHA": "abcdef1234567890",
                "IS_PRERELEASE": "false",
                "IS_DRAFT": "false",
                "DRY_RUN": "false",
                "RELEASE_NOTES_B64": notes_b64,
                "RELEASE_NOTES_SOURCE": "curated_file",
                "GITHUB_OUTPUT": str(gh_out),
            }
            with mock.patch.dict(os.environ, env_open, clear=False), mock.patch.object(
                publish_release, "gh", side_effect=fake_gh
            ):
                publish_release.main(["--mode", "open"])

            out_lines = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line)
            self.assertEqual(out_lines["release_id"], "1001")
            self.assertEqual(out_lines["mirror_release_id"], "2002")
            self.assertNotIn("Org/priv", gh_out.read_text(encoding="utf-8"))

            # 2. upload stage 1 (primary)
            (assets_dir / "app-linux.tar.gz").write_bytes(b"primary-linux-binary")
            uploaded = []

            def fake_upload(token, tasks, max_workers=6, uploader=None):
                for t in tasks:
                    uploaded.append((t["label"], t["repo"], str(t["release_id"]), t["name"]))
                return []

            env_up1 = {
                "TARGET_REPO": "Org/priv",
                "TARGET_TOKEN": "tok",
                "PUBLIC_RELEASE_REPO_B64": pub_b64,
                "RELEASE_ID": "1001",
                "MIRROR_RELEASE_ID": "2002",
                "DRY_RUN": "false",
                "TARGET_ID": "linux-x64",
                "UPLOAD_STAGE": "primary",
                "ASSETS_DIR": str(assets_dir),
                "META_DIR": str(meta_dir),
            }
            with mock.patch.dict(os.environ, env_up1, clear=False), mock.patch.object(
                publish_release, "upload_assets_concurrently", side_effect=fake_upload
            ):
                publish_release.main(["--mode", "upload"])

            self.assertEqual(len(uploaded), 2)
            self.assertEqual({u[3] for u in uploaded}, {"app-linux.tar.gz"})

            # 3. upload stage 2 (delta) — must NOT re-upload primary asset
            (assets_dir / "update-manifest-linux-x64.json").write_text('{"version":"1.2.3"}', encoding="utf-8")
            uploaded.clear()
            env_up2 = dict(env_up1, UPLOAD_STAGE="delta")
            with mock.patch.dict(os.environ, env_up2, clear=False), mock.patch.object(
                publish_release, "upload_assets_concurrently", side_effect=fake_upload
            ):
                publish_release.main(["--mode", "upload"])

            self.assertEqual(len(uploaded), 2)
            self.assertEqual({u[3] for u in uploaded}, {"update-manifest-linux-x64.json"})

            # Verify --mode open ALWAYS creates both releases initially as draft=True even when IS_DRAFT=false
            post_calls = [c for c in created_calls if c[0] == "POST"]
            self.assertEqual(len(post_calls), 2)
            for _, _, body in post_calls:
                self.assertTrue(body["draft"])

            # 3b. promote-preview — first completed platform promotes Draft -> Preview (draft=False, prerelease=True)
            release_states = {
                "1001": {"id": 1001, "draft": True, "prerelease": False},
                "2002": {"id": 2002, "draft": True, "prerelease": False},
            }
            state_calls = []

            def fake_state_gh(token, method, url, body=None):
                state_calls.append((method, url, body))
                rid = url.rsplit("/", 1)[-1]
                if method == "GET":
                    return dict(release_states[rid])
                if method == "PATCH":
                    release_states[rid].update(body or {})
                    return dict(release_states[rid])
                raise AssertionError(f"unexpected gh call: {method} {url}")

            env_promote = {
                "TARGET_REPO": "Org/priv",
                "TARGET_TOKEN": "tok",
                "PUBLIC_RELEASE_REPO_B64": pub_b64,
                "RELEASE_TAG": "v1.2.3",
                "RELEASE_ID": "1001",
                "MIRROR_RELEASE_ID": "2002",
                "IS_DRAFT": "false",
                "DRY_RUN": "false",
                "TARGET_ID": "linux-x64",
            }
            with mock.patch.dict(os.environ, env_promote, clear=False), mock.patch.object(
                publish_release, "gh", side_effect=fake_state_gh
            ):
                publish_release.main(["--mode", "promote-preview"])

            patch_calls = [c for c in state_calls if c[0] == "PATCH"]
            self.assertEqual(len(patch_calls), 2)
            self.assertEqual(
                {c[1] for c in patch_calls},
                {
                    "https://api.github.com/repos/Org/priv/releases/1001",
                    "https://api.github.com/repos/Org/pub-releases/releases/2002",
                },
            )
            for _, _, body in patch_calls:
                self.assertEqual(body, {"draft": False, "prerelease": True})

            # Second platform calling promote-preview is idempotent (no PATCH when already draft=False)
            state_calls.clear()
            with mock.patch.dict(os.environ, dict(env_promote, TARGET_ID="win-x64"), clear=False), mock.patch.object(
                publish_release, "gh", side_effect=fake_state_gh
            ):
                publish_release.main(["--mode", "promote-preview"])
            self.assertEqual([c for c in state_calls if c[0] == "PATCH"], [])
            self.assertEqual(len([c for c in state_calls if c[0] == "GET"]), 2)

            # 4. finalize — merges metadata, uploads SHA256SUMS.txt, and promotes to Latest
            uploaded.clear()
            state_calls.clear()
            env_fin = {
                "TARGET_REPO": "Org/priv",
                "TARGET_TOKEN": "tok",
                "PUBLIC_RELEASE_REPO_B64": pub_b64,
                "RELEASE_TAG": "v1.2.3",
                "RELEASE_SHA": "abcdef1234567890",
                "IS_PRERELEASE": "false",
                "IS_DRAFT": "false",
                "DRY_RUN": "false",
                "RELEASE_ID": "1001",
                "MIRROR_RELEASE_ID": "2002",
                "RELEASE_NOTES_SOURCE": "curated_file",
                "PUBLIC_NOTES_PREVIEW_B64": out_lines["public_notes_preview_b64"],
                "META_DIR": str(meta_dir),
                "FINALIZE_OUT_DIR": str(finalize_dir),
                "GITHUB_STEP_SUMMARY": str(summary_file),
                "BUILD_FAILED": "false",
            }
            with mock.patch.dict(os.environ, env_fin, clear=False), mock.patch.object(
                publish_release, "upload_assets_concurrently", side_effect=fake_upload
            ), mock.patch.object(publish_release, "gh", side_effect=fake_state_gh):
                publish_release.main(["--mode", "finalize"])

            self.assertEqual(len(uploaded), 2)
            self.assertEqual({u[3] for u in uploaded}, {"SHA256SUMS.txt"})
            sums_txt = (finalize_dir / "SHA256SUMS.txt").read_text(encoding="utf-8")
            self.assertIn("app-linux.tar.gz", sums_txt)
            self.assertIn("update-manifest-linux-x64.json", sums_txt)
            fin_patches = [c for c in state_calls if c[0] == "PATCH"]
            self.assertEqual(len(fin_patches), 2)
            for _, _, body in fin_patches:
                self.assertEqual(body, {"draft": False, "prerelease": False, "make_latest": "true"})

            # 5. partial failure still uploads SHA256SUMS.txt, NEVER promotes to Latest, and exits non-zero
            uploaded.clear()
            state_calls.clear()
            env_partial = dict(env_fin, BUILD_FAILED="true")
            with mock.patch.dict(os.environ, env_partial, clear=False), mock.patch.object(
                publish_release, "upload_assets_concurrently", side_effect=fake_upload
            ), mock.patch.object(publish_release, "gh", side_effect=fake_state_gh):
                with self.assertRaises(SystemExit) as cm:
                    publish_release.main(["--mode", "finalize"])
            self.assertEqual(cm.exception.code, 1)
            self.assertEqual({u[3] for u in uploaded}, {"SHA256SUMS.txt"})
            self.assertEqual(state_calls, [])

    def test_draft_and_prerelease_and_dry_run_never_promote_to_latest(self):
        import base64
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            meta_dir = Path(tmp) / "release-meta"
            meta_dir.mkdir()
            (meta_dir / "assets-linux-x64.json").write_text(
                '{"target_id": "linux-x64", "assets": {"app.tar.gz": {"name": "app.tar.gz", "size": 10, "sha256": "abc"}}}',
                encoding="utf-8",
            )
            finalize_dir = Path(tmp) / "release-finalize"
            pub_b64 = base64.b64encode(b"Org/pub-releases").decode("ascii")

            gh_calls = []

            def fail_if_called(token, method, url, body=None):
                gh_calls.append((method, url, body))
                return {}

            base_env = {
                "TARGET_REPO": "Org/priv",
                "TARGET_TOKEN": "tok",
                "PUBLIC_RELEASE_REPO_B64": pub_b64,
                "RELEASE_TAG": "v1.2.3-rc.1",
                "RELEASE_SHA": "abcdef1234567890",
                "RELEASE_ID": "1001",
                "MIRROR_RELEASE_ID": "2002",
                "TARGET_ID": "linux-x64",
                "META_DIR": str(meta_dir),
                "FINALIZE_OUT_DIR": str(finalize_dir),
                "BUILD_FAILED": "false",
            }

            # promote-preview skipped when IS_DRAFT=true
            with mock.patch.dict(os.environ, dict(base_env, IS_DRAFT="true", DRY_RUN="false"), clear=False), mock.patch.object(
                publish_release, "gh", side_effect=fail_if_called
            ):
                publish_release.main(["--mode", "promote-preview"])
            self.assertEqual(gh_calls, [])

            # promote-preview skipped when DRY_RUN=true
            with mock.patch.dict(os.environ, dict(base_env, IS_DRAFT="false", DRY_RUN="true"), clear=False), mock.patch.object(
                publish_release, "gh", side_effect=fail_if_called
            ):
                publish_release.main(["--mode", "promote-preview"])
            self.assertEqual(gh_calls, [])

            # finalize with IS_DRAFT=true must NOT promote to Latest
            with mock.patch.dict(
                os.environ, dict(base_env, IS_DRAFT="true", IS_PRERELEASE="false", DRY_RUN="false"), clear=False
            ), mock.patch.object(publish_release, "upload_assets_concurrently", return_value=[]), mock.patch.object(
                publish_release, "gh", side_effect=fail_if_called
            ):
                publish_release.main(["--mode", "finalize"])
            self.assertEqual(gh_calls, [])

            # finalize with IS_PRERELEASE=true must NOT promote to Latest
            with mock.patch.dict(
                os.environ, dict(base_env, IS_DRAFT="false", IS_PRERELEASE="true", DRY_RUN="false"), clear=False
            ), mock.patch.object(publish_release, "upload_assets_concurrently", return_value=[]), mock.patch.object(
                publish_release, "gh", side_effect=fail_if_called
            ):
                publish_release.main(["--mode", "finalize"])
            self.assertEqual(gh_calls, [])



class TestReleaseTargetCacheOptimization(unittest.TestCase):
    def test_prune_release_target_dedups_workspace_keeps_third_party_and_prunes_incremental(self):
        import tempfile
        import time
        import prune_release_target

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "repo"
            (ws / "crates" / "dunting-store").mkdir(parents=True)
            (ws / "Cargo.toml").write_text(
                '[package]\nname = "dunting"\nversion = "0.1.0"\n'
                '[workspace]\nmembers = ["crates/dunting-store"]\n',
                encoding="utf-8",
            )
            (ws / "crates" / "dunting-store" / "Cargo.toml").write_text(
                '[package]\nname = "dunting-store"\nversion = "0.1.0"\n',
                encoding="utf-8",
            )

            rel = ws / "target" / "release"
            deps = rel / "deps"
            fp = rel / ".fingerprint"
            inc = rel / "incremental"
            deps.mkdir(parents=True)
            fp.mkdir(parents=True)
            inc.mkdir(parents=True)

            # Workspace crate duplicate hashes (old vs new)
            old_rlib = deps / "libdunting-1111111111111111.rlib"
            new_rlib = deps / "libdunting-2222222222222222.rlib"
            old_rlib.write_bytes(b"old" * 100)
            new_rlib.write_bytes(b"new" * 100)
            os.utime(old_rlib, (1000, 1000))
            os.utime(new_rlib, (2000, 2000))

            # Third-party crate with two semver hashes MUST both survive
            syn1 = deps / "libsyn-aaaaaaaaaaaaaaaa.rlib"
            syn2 = deps / "libsyn-bbbbbbbbbbbbbbbb.rlib"
            syn1.write_bytes(b"syn1")
            syn2.write_bytes(b"syn2")
            os.utime(syn1, (1000, 1000))
            os.utime(syn2, (2000, 2000))

            # PDB debug file MUST be removed
            pdb = deps / "dunting-2222222222222222.pdb"
            pdb.write_bytes(b"pdb" * 50)

            # Fingerprint duplicates for workspace crate
            fp_old = fp / "dunting-1111111111111111"
            fp_new = fp / "dunting-2222222222222222"
            fp_old.mkdir()
            fp_new.mkdir()
            (fp_old / "lib-dunting").write_bytes(b"x")
            (fp_new / "lib-dunting").write_bytes(b"y")
            os.utime(fp_old, (1000, 1000))
            os.utime(fp_new, (2000, 2000))

            # Incremental: two crate hash dirs + multiple sessions + working dir
            inc_old = inc / "dunting-1z9k3m4p8q2a"
            inc_new = inc / "dunting-2z9k3m4p8q2b"
            inc_3p = inc / "serde-3z9k3m4p8q2c"
            (inc_3p / "s-001-3p").mkdir(parents=True)
            (inc_old / "s-001-aaa").mkdir(parents=True)
            (inc_new / "s-001-old").mkdir(parents=True)
            (inc_new / "s-002-new").mkdir(parents=True)
            (inc_new / "s-003-working").mkdir(parents=True)
            (inc_new / "s-001-old" / "dep-graph.bin").write_bytes(b"old")
            (inc_new / "s-002-new" / "dep-graph.bin").write_bytes(b"new")
            os.utime(inc_old, (1000, 1000))
            os.utime(inc_new, (2000, 2000))
            os.utime(inc_new / "s-001-old", (1000, 1000))
            os.utime(inc_new / "s-002-new", (2000, 2000))

            removed, freed = prune_release_target.prune_release_target(Path(rel), Path(ws))
            self.assertGreaterEqual(removed, 5)
            self.assertGreater(freed, 0)
            self.assertFalse(old_rlib.exists())
            self.assertTrue(new_rlib.exists())
            self.assertTrue(syn1.exists())
            self.assertTrue(syn2.exists())
            self.assertFalse(pdb.exists())
            self.assertFalse(fp_old.exists())
            self.assertTrue(fp_new.exists())
            self.assertFalse(inc_old.exists())
            self.assertFalse((inc_new / "s-001-old").exists())
            self.assertFalse((inc_new / "s-003-working").exists())
            self.assertTrue((inc_new / "s-002-new").exists())
            self.assertFalse(inc_3p.exists())


    def test_release_build_preset_resolution_override_and_cache_isolation(self):
        # fast-incremental expands to the 4 canonical Cargo release env vars
        env_fast, auto_cf = resolve_release.resolve_target_release_env(
            None,
            None,
            rust_cache=True,
            cache_workspace_crates=True,
            toolchain="nightly-2026-11-23",
            release_preset="fast-incremental",
        )
        self.assertTrue(auto_cf)
        self.assertEqual(env_fast["CARGO_PROFILE_RELEASE_LTO"], "off")
        self.assertEqual(env_fast["CARGO_PROFILE_RELEASE_CODEGEN_UNITS"], "32")
        self.assertEqual(env_fast["CARGO_PROFILE_RELEASE_INCREMENTAL"], "true")
        self.assertEqual(env_fast["CARGO_PROFILE_RELEASE_STRIP"], "true")

        # Equivalent explicit env produces the EXACT same cache tag (zero cache bust on migration)
        env_explicit, _ = resolve_release.resolve_target_release_env(
            None,
            {
                "CARGO_PROFILE_RELEASE_LTO": "off",
                "CARGO_PROFILE_RELEASE_CODEGEN_UNITS": "32",
                "CARGO_PROFILE_RELEASE_INCREMENTAL": "true",
                "CARGO_PROFILE_RELEASE_STRIP": "true",
            },
            rust_cache=True,
            cache_workspace_crates=True,
            toolchain="nightly-2026-11-23",
        )
        self.assertEqual(
            resolve_release.compute_rust_env_cache_tag(env_fast, None),
            resolve_release.compute_rust_env_cache_tag(env_explicit, None),
        )

        # Target-level build_preset='dist' overrides top-level 'fast-incremental' and isolates cache tag
        env_dist, _ = resolve_release.resolve_target_release_env(
            None,
            {"CARGO_PROFILE_RELEASE_CODEGEN_UNITS": "8"},
            rust_cache=True,
            cache_workspace_crates=True,
            toolchain="nightly-2026-11-23",
            release_preset="fast-incremental",
            target_preset="dist",
        )
        self.assertEqual(env_dist["CARGO_PROFILE_RELEASE_LTO"], "thin")
        self.assertEqual(env_dist["CARGO_PROFILE_RELEASE_INCREMENTAL"], "false")
        self.assertEqual(env_dist["CARGO_PROFILE_RELEASE_CODEGEN_UNITS"], "8")
        self.assertNotEqual(
            resolve_release.compute_rust_env_cache_tag(env_fast, None),
            resolve_release.compute_rust_env_cache_tag(env_dist, None),
        )

        # Target-level 'none' opts out of top-level preset
        name_none, dict_none = resolve_release.resolve_build_preset_env("fast-incremental", "none")
        self.assertEqual((name_none, dict_none), ("", {}))

        # Unknown preset raises ValueError
        with self.assertRaises(ValueError):
            resolve_release.resolve_build_preset_env("turbo-invalid", None)

    def test_release_workflow_rolling_sha_incremental_and_prune_guardrails(self):
        wf_text = (REPO_ROOT / ".github" / "workflows" / "release-run.yml").read_text(encoding="utf-8")
        self.assertIn("target/target/release/incremental", wf_text)
        self.assertIn("-${{ needs.resolve.outputs.sha }}", wf_text)
        self.assertEqual(wf_text.count("Prune stale release target artifacts before cache save"), 2)
        self.assertIn("Prune superseded release caches (best-effort)", wf_text)
        self.assertIn("CACHE_ONLY_PREFIXES: release-target-,release-cargo-", wf_text)



class TestReleasePipelineSpeedOptimizations(unittest.TestCase):
    def test_content_addressed_422_skips_delete_and_retry(self):
        self.assertTrue(publish_release.is_content_addressed_asset_name("file-THIRD_PARTY_NOTICES.md-d5a23d4c7a82.pjlz"))
        self.assertTrue(publish_release.is_content_addressed_asset_name("delta-dunting.exe-1234abcd-to-5678ef01.pjdelta"))
        self.assertFalse(publish_release.is_content_addressed_asset_name("Dunting-Portable-0.1.77-win64.zip"))
        self.assertFalse(publish_release.is_content_addressed_asset_name("release-manifest-windows-x64.json"))

        with tempfile.TemporaryDirectory() as td:
            fp = os.path.join(td, "file-THIRD_PARTY_NOTICES.md-d5a23d4c7a82.pjlz")
            with open(fp, "wb") as f:
                f.write(b"pjlz-data")

            err_payload = json.dumps({"errors": [{"code": "already_exists"}]}).encode("utf-8")
            http_422 = urllib.error.HTTPError(
                url="https://uploads.github.com/repos/org/repo/releases/1/assets",
                code=422,
                msg="Unprocessable Entity",
                hdrs=None,
                fp=io.BytesIO(err_payload),
            )
            sleep_calls = []
            with mock.patch("urllib.request.urlopen", side_effect=http_422), mock.patch.object(
                publish_release, "_delete_existing_release_asset"
            ) as mock_del:
                res = publish_release.upload_asset_with_retry(
                    "tok",
                    "https://uploads.github.com/repos/org/repo/releases/1/assets",
                    fp,
                    sleep_fn=sleep_calls.append,
                )
            self.assertTrue(res.get("deduplicated"))
            self.assertEqual(res.get("name"), "file-THIRD_PARTY_NOTICES.md-d5a23d4c7a82.pjlz")
            mock_del.assert_not_called()
            self.assertEqual(sleep_calls, [])

    def test_prune_release_target_dedups_submodule_crates_and_drops_dead_bins(self):
        import prune_release_target

        with tempfile.TemporaryDirectory() as td:
            ws = os.path.join(td, "ws")
            sub = os.path.join(ws, "submodules", "unbound-ui")
            os.makedirs(sub, exist_ok=True)
            os.makedirs(os.path.join(ws, "src"), exist_ok=True)
            open(os.path.join(ws, "src", "main.rs"), "w").write("fn main() {}")
            with open(os.path.join(ws, "Cargo.toml"), "w", encoding="utf-8") as f:
                f.write('[package]\nname = "dunting"\nversion = "0.1.0"\n')
            with open(os.path.join(sub, "Cargo.toml"), "w", encoding="utf-8") as f:
                f.write('[package]\nname = "unbound-ui"\nversion = "0.1.0"\n')

            rel = os.path.join(td, "target", "release")
            deps = os.path.join(rel, "deps")
            os.makedirs(deps, exist_ok=True)
            old_sub = os.path.join(deps, "libunbound_ui-1111111111111111.rlib")
            new_sub = os.path.join(deps, "libunbound_ui-2222222222222222.rlib")
            dead_exe = os.path.join(deps, "dunting-3333333333333333.exe")
            dead_exp = os.path.join(deps, "dunting-3333333333333333.exp")
            third_party = os.path.join(deps, "libserde-4444444444444444.rlib")
            for p, mtime in [
                (old_sub, 1000),
                (new_sub, 2000),
                (dead_exe, 2000),
                (dead_exp, 2000),
                (third_party, 1000),
            ]:
                with open(p, "wb") as f:
                    f.write(b"x" * 64)
                os.utime(p, (mtime, mtime))

            removed, freed = prune_release_target.prune_release_target(Path(rel), Path(ws))
            self.assertGreaterEqual(removed, 3)
            self.assertGreaterEqual(freed, 192)
            self.assertFalse(os.path.exists(old_sub))
            self.assertTrue(os.path.exists(new_sub))
            self.assertFalse(os.path.exists(dead_exe))
            self.assertFalse(os.path.exists(dead_exp))
            self.assertTrue(os.path.exists(third_party))


    def test_prune_release_target_keeps_submodule_incremental_and_drops_orphaned_build_dirs(self):
        import prune_release_target

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            sub = ws / "submodules" / "unbound-ui"
            sub.mkdir(parents=True)
            (ws / "Cargo.toml").write_text('[package]\nname = "dunting"\nversion = "0.1.0"\n', encoding="utf-8")
            (sub / "Cargo.toml").write_text('[package]\nname = "unbound-ui"\nversion = "0.1.0"\n', encoding="utf-8")

            rel = Path(td) / "target" / "release"
            fp = rel / ".fingerprint"
            inc = rel / "incremental"
            bld = rel / "build"
            (fp / "ring-1111111111111111").mkdir(parents=True)
            (bld / "ring-1111111111111111" / "out").mkdir(parents=True)
            (bld / "ring-1111111111111111" / "out" / "active.a").write_bytes(b"ok")
            (bld / "ring-2222222222222222" / "out").mkdir(parents=True)
            (bld / "ring-2222222222222222" / "out" / "stale.a").write_bytes(b"stale" * 20)

            inc_sub = inc / "unbound_ui-1z9k3m4p8q2a"
            inc_3p = inc / "serde-3z9k3m4p8q2c"
            (inc_sub / "s-001-keep").mkdir(parents=True)
            (inc_3p / "s-001-drop").mkdir(parents=True)

            removed, freed = prune_release_target.prune_release_target(rel, ws)
            self.assertGreaterEqual(removed, 2)
            self.assertGreater(freed, 0)
            self.assertTrue((inc_sub / "s-001-keep").exists())
            self.assertFalse(inc_3p.exists())
            self.assertTrue((bld / "ring-1111111111111111").exists())
            self.assertFalse((bld / "ring-2222222222222222").exists())

    def test_run_release_target_auto_repairs_cargo_lock_drift_on_locked_build(self):
        import run_release_target

        self.assertTrue(run_release_target.is_cargo_locked_cmd("cargo build --release --locked --bin dunting"))
        self.assertFalse(run_release_target.is_cargo_locked_cmd("cargo build --release --bin dunting"))
        self.assertTrue(
            run_release_target.is_cargo_lock_drift_output(
                "error: cannot update the lock file /work/Cargo.lock because --locked was passed to prevent this"
            )
        )
        self.assertFalse(run_release_target.is_cargo_lock_drift_output("error[E0308]: mismatched types"))

        retry_calls = []
        with mock.patch.object(
            run_release_target,
            "_exec_shell_streaming_with_tail",
            return_value=(101, "error: cannot update the lock file Cargo.lock because --locked was passed to prevent this"),
        ), mock.patch.object(
            run_release_target,
            "repair_cargo_lockfile",
            return_value=True,
        ) as mock_repair, mock.patch.object(
            run_release_target,
            "_exec_shell",
            side_effect=lambda cmd, env, **kw: (retry_calls.append(cmd) or mock.Mock(returncode=0)),
        ):
            run_release_target.run_shell_cmd("cargo build --release --locked --bin dunting", {})
            mock_repair.assert_called_once()
            self.assertEqual(retry_calls, ["cargo build --release --locked --bin dunting"])

        # Does NOT repair when error is unrelated to Cargo.lock
        with mock.patch.object(
            run_release_target,
            "_exec_shell_streaming_with_tail",
            return_value=(101, "error[E0425]: cannot find value `foo`"),
        ), mock.patch.object(
            run_release_target,
            "repair_cargo_lockfile",
        ) as mock_repair:
            with self.assertRaises(SystemExit) as ctx:
                run_release_target.run_shell_cmd("cargo build --release --locked --bin dunting", {})
            self.assertEqual(ctx.exception.code, 101)
            mock_repair.assert_not_called()

    def test_prune_caches_queries_by_prefix_when_only_prefixes_set(self):
        import prune_caches

        queried_urls = []

        def fake_gh(method, url):
            queried_urls.append(url)
            if "key=release-target-" in url:
                return 200, {"actions_caches": [{"id": 1, "key": "release-target-a"}]}
            if "key=release-cargo-" in url:
                return 200, {"actions_caches": [{"id": 2, "key": "release-cargo-a"}]}
            return 200, {"actions_caches": []}

        caches = prune_caches.fetch_caches(
            fake_gh,
            "org/repo",
            only_prefixes=["release-target-", "release-cargo-"],
        )
        self.assertEqual([c["id"] for c in caches], [1, 2])
        self.assertTrue(any("key=release-target-" in u for u in queried_urls))
        self.assertTrue(any("key=release-cargo-" in u for u in queried_urls))

    def test_delta_prefetch_reused_by_run_delta_pack_without_extra_api_calls(self):
        with tempfile.TemporaryDirectory() as td:
            delta_root = os.path.join(td, "dist")
            out_dir = os.path.join(td, "out")
            prefetch_dir = os.path.join(td, "prefetch")
            os.makedirs(delta_root, exist_ok=True)
            os.makedirs(out_dir, exist_ok=True)

            old_bin = b"old-binary-payload-v1"
            new_bin = b"new-binary-payload-v2"
            with open(os.path.join(delta_root, "app.exe"), "wb") as f:
                f.write(new_bin)
            old_sha = hashlib.sha256(old_bin).hexdigest()

            delta_cfg = delta_release.resolve_delta_config({"enabled": True, "window": 3, "delta_targets": ["app.exe"]})
            manifest_doc = {
                "version": "0.1.0",
                "files": [
                    {
                        "path": "app.exe",
                        "sha256": old_sha,
                        "component": "app",
                        "compression": "none",
                        "archive_url": "https://github.com/org/pub/releases/download/v0.1.0/app.exe",
                        "archive_sha256": old_sha,
                    }
                ],
            }
            manifest_bytes = json.dumps(manifest_doc).encode("utf-8")
            releases = [
                {
                    "tag_name": "v0.1.0",
                    "draft": False,
                    "assets": [
                        {
                            "name": f"{delta_cfg['manifest_prefix']}-win.json",
                            "browser_download_url": "https://example.invalid/manifest.json",
                        }
                    ],
                }
            ]

            def fake_downloader(rel_obj, asset_name, url, token):
                if asset_name == f"{delta_cfg['manifest_prefix']}-win.json":
                    return manifest_bytes
                return old_bin

            

            res_pre = delta_release.prefetch_historical_baselines(
                target_id="win",
                tag="v0.2.0",
                delta_cfg=delta_cfg,
                target_repo="org/priv",
                public_release_repo="org/pub",
                token="tok",
                prefetch_dir=prefetch_dir,
                releases_fetcher=lambda r, t: releases,
                asset_downloader=fake_downloader,
            )
            self.assertEqual(res_pre["manifests"], 1)
            self.assertEqual(res_pre["baselines"], 1)

            def fail_if_called(*args, **kwargs):
                raise AssertionError("Should not hit network when prefetch cache covers all baselines")

            def fake_runner(cmd):
                if "pack-manifest" in cmd:
                    out_m = cmd[cmd.index("--out-manifest") + 1]
                    with open(out_m, "w", encoding="utf-8") as f:
                        json.dump({"ok": True}, f)

            pack_res = delta_release.run_delta_pack(
                target_id="win",
                delta_root=delta_root,
                delta_platform="win",
                version="0.2.0",
                tag="v0.2.0",
                is_prerelease=False,
                delta_cfg=delta_cfg,
                out_dir=out_dir,
                target_repo="org/priv",
                public_release_repo="org/pub",
                token="tok",
                releases_fetcher=fail_if_called,
                asset_downloader=fail_if_called,
                command_runner=fake_runner,
                prefetch_dir=prefetch_dir,
            )
            self.assertEqual(pack_res["prev_manifests_count"], 1)
            self.assertEqual(pack_res["prev_baselines_count"], 1)

    def test_run_parallel_shell_cmds_executes_all_and_propagates_failure(self):
        with tempfile.TemporaryDirectory() as td:
            f1 = os.path.join(td, "a.txt")
            f2 = os.path.join(td, "b.txt")
            cmds = [
                f"{sys.executable} -c \"open({f1!r}, 'w').write('ok1')\"",
                f"{sys.executable} -c \"open({f2!r}, 'w').write('ok2')\"",
            ]
            run_release_target.run_parallel_shell_cmds(cmds, os.environ.copy())
            self.assertTrue(os.path.isfile(f1))
            self.assertTrue(os.path.isfile(f2))

            with self.assertRaises(SystemExit) as ctx:
                run_release_target.run_parallel_shell_cmds(
                    [f"{sys.executable} -c 'import sys; sys.exit(7)'", f"{sys.executable} -c 'pass'"],
                    os.environ.copy(),
                )
            self.assertEqual(ctx.exception.code, 7)

if __name__ == "__main__":
    unittest.main()
