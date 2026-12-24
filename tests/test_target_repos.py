import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import run_manifest_sweep
import run_pr_gate
import target_repos


class TestTargetRepos(unittest.TestCase):
    def test_parse_target_repos_handles_newlines_commas_and_comments(self) -> None:
        raw = """
        # Primary org repos
        ChahuProject/cha-set, ChahuProject/cha-script
        pengjiaxusz/agent-bus  # comment
        chahuproject/cha-set
        invalid-entry
        """
        self.assertEqual(
            target_repos.parse_target_repos(raw),
            [
                "ChahuProject/cha-set",
                "ChahuProject/cha-script",
                "pengjiaxusz/agent-bus",
            ],
        )

    def test_resolve_target_repos_merges_primary_and_var(self) -> None:
        repos = target_repos.resolve_target_repos(
            target_repos_var="ChahuProject/cha-set\nChahuProject/chahu-render-debugger",
            target_repo_secret="ChahuProject/chahu-render-debugger",
        )
        self.assertEqual(
            repos,
            [
                "ChahuProject/chahu-render-debugger",
                "ChahuProject/cha-set",
            ],
        )

    def test_resolve_extra_target_repos_excludes_primary(self) -> None:
        extras = target_repos.resolve_extra_target_repos(
            target_repos_var="ChahuProject/chahu-render-debugger,ChahuProject/cha-set,ChahuProject/cha-script",
            target_repo_secret="ChahuProject/chahu-render-debugger",
        )
        self.assertEqual(
            extras,
            ["ChahuProject/cha-set", "ChahuProject/cha-script"],
        )

    def test_explicit_override_wins(self) -> None:
        repos = target_repos.resolve_target_repos(
            target_repos_var="a/b,c/d",
            target_repo_secret="a/b",
            explicit_target="x/y",
        )
        self.assertEqual(repos, ["x/y"])

    def test_pr_gate_custom_gate_commands_run_and_scrub_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            cfg_dir = workdir / ".pengj-templates"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "ci-worker.toml").write_text(
                '[gate]\nenabled = false\ncommands = ["test -z \\"${GH_TOKEN:-}\\" && echo gate-ok"]\n',
                encoding="utf-8",
            )
            with (
                mock.patch.dict(os.environ, {"GH_TOKEN": "secret-token"}, clear=False),
                mock.patch.object(run_pr_gate.shutil, "which", return_value="/usr/bin/true"),
            ):
                passed, summary, log = run_pr_gate.run_lightweight_checks(workdir)
            self.assertTrue(passed, log)
            self.assertIn("passed", summary)
            self.assertIn("gate-ok", log)

    def test_manifest_sweep_selects_linux_jobs_and_runs_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            cfg_dir = workdir / ".pengj-templates"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "ci-worker.toml").write_text(
                (
                    "version = 1\n"
                    "[gate]\n"
                    "enabled = false\n"
                    "[[job]]\n"
                    'id = "linux-node"\n'
                    'runs_on = "ubuntu-24.04"\n'
                    'suite = ["all", "linux"]\n'
                    'commands = ["test -z \\"${TARGET_TOKEN:-}\\" && touch ran_ok.txt"]\n'
                    "[[job]]\n"
                    'id = "win-only"\n'
                    'runs_on = "windows-latest"\n'
                    'suite = ["all", "windows"]\n'
                    'commands = ["exit 1"]\n'
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"TARGET_TOKEN": "secret"}, clear=False):
                rc = run_manifest_sweep.run_manifest_sweep(workdir)
            self.assertEqual(rc, 0)
            self.assertTrue((workdir / "ran_ok.txt").is_file())


if __name__ == "__main__":
    unittest.main()
