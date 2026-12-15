import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))
import run_sweep_win_setup


class TestSweepWinSetup(unittest.TestCase):
    def test_collects_deduplicated_windows_setup_and_env(self) -> None:
        toml_body = """
version = 1

[[job]]
id = "linux-core"
runs_on = "ubuntu-24.04"
setup_commands = ["echo linux-only"]
[job.env]
LINUX_ONLY = "1"

[[job]]
id = "win-clippy"
runs_on = "windows-latest"
setup_commands = [
  "pwsh -NoProfile -File scripts/setup-win-vulkan.ps1",
]

[[job]]
id = "win-d3d"
runs_on = "windows-2025"
setup_commands = [
  "pwsh -NoProfile -File scripts/setup-win-vulkan.ps1",
  "pwsh -NoProfile -File scripts/setup-win-warp.ps1",
]
[job.env]
CHAHU_STRICT_SOFT_RASTER = "1"
"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = pathlib.Path(tmp) / "ci-worker.toml"
            cfg.write_text(toml_body, encoding="utf-8")
            cmds, env_vars = run_sweep_win_setup.collect_windows_setup(cfg)

        self.assertEqual(
            cmds,
            [
                "pwsh -NoProfile -File scripts/setup-win-vulkan.ps1",
                "pwsh -NoProfile -File scripts/setup-win-warp.ps1",
            ],
        )
        self.assertEqual(
            env_vars,
            {
                "CHAHU_STRICT_SOFT_RASTER": "1",
                "UNBOUND_TEST_GPU": "cpu",
            },
        )

    def test_missing_config_returns_default_env_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmds, env_vars = run_sweep_win_setup.collect_windows_setup(
                pathlib.Path(tmp) / "missing.toml"
            )
        self.assertEqual(cmds, [])
        self.assertEqual(env_vars, {"UNBOUND_TEST_GPU": "cpu"})

    def test_export_github_env_appends_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gh_env = pathlib.Path(tmp) / "github_env"
            run_sweep_win_setup.export_github_env({"FOO": "bar", "BAZ": "1"}, str(gh_env))
            content = gh_env.read_text(encoding="utf-8")
        self.assertIn("FOO=bar\n", content)
        self.assertIn("BAZ=1\n", content)


if __name__ == "__main__":
    unittest.main()
