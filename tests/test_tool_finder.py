"""Unit tests for core/tool_finder.py."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from core.tool_finder import ToolFinder


class TestToolFinder(unittest.TestCase):
    def test_windows_standard_dir_discovery_prefers_newest_kicad_and_saves_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prog_files = root / "Program Files"
            local_app = root / "AppData" / "Local"
            config_path = root / "config.json"

            # Create KiCad 7.0 and 9.0 binaries (9.0 should win)
            kicad_7 = prog_files / "KiCad" / "7.0" / "bin" / "kicad-cli.exe"
            kicad_9 = prog_files / "KiCad" / "9.0" / "bin" / "kicad-cli.exe"
            kicad_7.parent.mkdir(parents=True, exist_ok=True)
            kicad_9.parent.mkdir(parents=True, exist_ok=True)
            kicad_7.write_text("stub", encoding="utf-8")
            kicad_9.write_text("stub", encoding="utf-8")

            # Create LTspice in AppData\Local\Programs\ADI\LTspice
            ltspice_exe = local_app / "Programs" / "ADI" / "LTspice" / "LTspice.exe"
            ltspice_exe.parent.mkdir(parents=True, exist_ok=True)
            ltspice_exe.write_text("stub", encoding="utf-8")

            finder = ToolFinder(
                config_path=config_path,
                env={
                    "ProgramFiles": str(prog_files),
                    "LOCALAPPDATA": str(local_app),
                },
                platform_name="win32",
                which_fn=lambda _name: None,
                home_dir=root,
                probe_versions=False,
            )

            res = finder.resolve(save_config=True)
            self.assertEqual(res.kicad_cli.path, str(kicad_9.resolve()))
            self.assertEqual(res.kicad_cli.source, "standard_dir")
            self.assertEqual(res.ltspice.path, str(ltspice_exe.resolve()))
            self.assertEqual(res.ltspice.source, "standard_dir")
            self.assertFalse(res.ltspice.needs_wine)

            self.assertTrue(config_path.is_file())
            saved = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["tools"]["kicad_cli"]["path"], str(kicad_9.resolve()))
            self.assertEqual(saved["tools"]["ltspice"]["path"], str(ltspice_exe.resolve()))

    def test_path_discovery_takes_priority_over_standard_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path_kicad = root / "bin" / "kicad-cli.exe"
            path_ltspice = root / "bin" / "XVIIx64.exe"
            path_kicad.parent.mkdir(parents=True, exist_ok=True)
            path_kicad.write_text("stub", encoding="utf-8")
            path_ltspice.write_text("stub", encoding="utf-8")

            def fake_which(name: str) -> str | None:
                if name == "kicad-cli.exe":
                    return str(path_kicad)
                if name == "XVIIx64.exe":
                    return str(path_ltspice)
                return None

            finder = ToolFinder(
                config_path=root / "config.json",
                env={},
                platform_name="win32",
                which_fn=fake_which,
                home_dir=root,
                probe_versions=False,
            )
            res = finder.resolve()
            self.assertEqual(res.kicad_cli.source, "path")
            self.assertEqual(res.ltspice.source, "path")
            self.assertEqual(res.ltspice.path, str(path_ltspice.resolve()))

    def test_linux_wine_ltspice_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wine_prefix = root / ".wine"
            wine_ltspice = (
                wine_prefix / "drive_c" / "Program Files" / "LTC" / "LTspiceXVII" / "XVIIx64.exe"
            )
            wine_ltspice.parent.mkdir(parents=True, exist_ok=True)
            wine_ltspice.write_text("stub", encoding="utf-8")

            finder = ToolFinder(
                config_path=root / "config.json",
                env={"WINEPREFIX": str(wine_prefix)},
                platform_name="linux",
                which_fn=lambda name: "/usr/bin/wine" if name == "wine" else None,
                home_dir=root,
                probe_versions=False,
            )
            lt = finder.discover_ltspice()
            self.assertEqual(lt.source, "wine")
            self.assertTrue(lt.needs_wine)
            self.assertEqual(lt.wine_path, "/usr/bin/wine")
            self.assertEqual(lt.path, str(wine_ltspice.resolve()))

    def test_override_and_cache_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.json"
            auto_lt = root / "AppData" / "Local" / "Programs" / "ADI" / "LTspice" / "LTspice.exe"
            custom_lt = root / "custom" / "LTspice.exe"
            auto_lt.parent.mkdir(parents=True, exist_ok=True)
            custom_lt.parent.mkdir(parents=True, exist_ok=True)
            auto_lt.write_text("auto", encoding="utf-8")
            custom_lt.write_text("custom", encoding="utf-8")

            finder = ToolFinder(
                config_path=cfg,
                env={"LOCALAPPDATA": str(root / "AppData" / "Local")},
                platform_name="win32",
                which_fn=lambda _n: None,
                home_dir=root,
                probe_versions=False,
            )

            # Transient override should NOT overwrite auto-discovered path in config.json
            res_transient = finder.resolve(ltspice_override=str(custom_lt), persist_overrides=False)
            self.assertEqual(res_transient.ltspice.path, str(custom_lt.resolve()))
            self.assertEqual(res_transient.ltspice.source, "override")
            saved = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(saved["tools"]["ltspice"]["path"], str(auto_lt.resolve()))

            # Persisted override SHOULD save into config.json
            res_persist = finder.resolve(ltspice_override=str(custom_lt), persist_overrides=True)
            self.assertEqual(res_persist.ltspice.path, str(custom_lt.resolve()))
            saved2 = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(saved2["tools"]["ltspice"]["path"], str(custom_lt.resolve()))

            # Invalid override raises FileNotFoundError
            with self.assertRaises(FileNotFoundError):
                finder.resolve(kicad_override=str(root / "missing" / "kicad-cli.exe"))


if __name__ == "__main__":
    unittest.main()
