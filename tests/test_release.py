#!/usr/bin/env python3
"""Unit tests for Cloud Release Runner scripts (resolve_release, run_release_target, delta_release, publish_release)."""
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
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

    def test_normalize_version_auto_reads_cargo_toml(self):
        cargo = '[package]\nname = "dunting"\nversion = "0.3.1"\n'
        self.assertEqual(resolve_release.normalize_version("auto", "v", cargo_toml_text=cargo), ("0.3.1", "v0.3.1"))

    def test_normalize_version_rejects_invalid(self):
        with self.assertRaises(ValueError):
            resolve_release.normalize_version("0.2.0/bad", "v")
        with self.assertRaises(ValueError):
            resolve_release.normalize_version("auto", "v", cargo_toml_text=None)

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
        self.assertEqual(plan["windows_entries"][0]["cache_shared_key"], "abcd1234-dunting-windows-release")
        self.assertEqual(plan["linux_entries"][0]["cache_shared_key"], "abcd1234-release-linux-x64")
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
        self.assertEqual(default_cfg["updater_repo"], "https://github.com/pengjiaxusz/pengj-updater.git")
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
            3,
        )


if __name__ == "__main__":
    unittest.main()
