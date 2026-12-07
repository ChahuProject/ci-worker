#!/usr/bin/env python3
"""Unit tests for Cloud Release Runner scripts (resolve_release, run_release_target, publish_release)."""
import hashlib
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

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
        self.assertEqual(plan["submodules"], "true")
        self.assertEqual(len(plan["windows_entries"]), 1)
        self.assertEqual(len(plan["linux_entries"]), 1)
        self.assertEqual(plan["windows_entries"][0]["cache_shared_key"], "abcd1234-dunting-windows-release")
        self.assertEqual(plan["linux_entries"][0]["cache_shared_key"], "abcd1234-release-linux-x64")

    def test_resolve_release_plan_target_selector(self):
        plan = resolve_release.resolve_release_plan(
            SAMPLE_MANIFEST,
            repo_hash="abcd1234",
            version_raw="0.2.0",
            targets_raw="windows-x64",
        )
        self.assertEqual(len(plan["windows_entries"]), 1)
        self.assertEqual(len(plan["linux_entries"]), 0)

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
            updated = open(path, "r", encoding="utf-8").read()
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


class TestPublishRelease(unittest.TestCase):
    def test_generate_sha256sums_skips_sha_files(self):
        with tempfile.TemporaryDirectory() as td:
            f1 = os.path.join(td, "a.zip")
            f2 = os.path.join(td, "b.exe")
            f3 = os.path.join(td, "a.zip.sha256")
            open(f1, "wb").write(b"hello")
            open(f2, "wb").write(b"world")
            open(f3, "w", encoding="utf-8").write("ignored")

            sums_path, entries = publish_release.generate_sha256sums(td)
            self.assertEqual([e[0] for e in entries], ["a.zip", "b.exe"])
            h1 = hashlib.sha256(b"hello").hexdigest()
            h2 = hashlib.sha256(b"world").hexdigest()
            text = open(sums_path, "r", encoding="utf-8").read()
            self.assertEqual(text, f"{h1}  a.zip\n{h2}  b.exe\n")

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


if __name__ == "__main__":
    unittest.main()
