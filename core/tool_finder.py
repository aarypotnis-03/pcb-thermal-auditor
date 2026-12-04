"""System tool auto-discovery for KiCad CLI and LTspice.

Checks system PATH and standard OS installation directories across Windows,
Linux (including Wine prefixes), and macOS, persisting detected binary paths
to a local ``config.json`` with support for explicit overrides.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


DEFAULT_CONFIG_FILENAME = "config.json"
PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class ToolEntry:
    """Discovered or configured binary metadata for a single EDA tool."""

    name: str
    path: Optional[str] = None
    source: str = "not_found"  # override | config | path | standard_dir | wine | not_found
    version: Optional[str] = None
    needs_wine: bool = False
    wine_path: Optional[str] = None
    verified: bool = False

    def is_available(self) -> bool:
        """Return True if a usable executable path is configured and exists."""
        return bool(self.path and Path(self.path).is_file())

    def build_command(self, args: Sequence[str]) -> List[str]:
        """Build an execution argv list, wrapping with Wine when required."""
        if not self.path:
            raise FileNotFoundError(f"Tool '{self.name}' is not available.")
        if self.needs_wine:
            wine_bin = self.wine_path or shutil.which("wine") or "wine"
            return [wine_bin, self.path, *args]
        return [self.path, *args]


@dataclass
class ToolDiscoveryResult:
    """Full resolved tool configuration persisted in config.json."""

    kicad_cli: ToolEntry
    ltspice: ToolEntry
    config_path: Path
    last_discovered_at: str
    ngspice: ToolEntry = field(default_factory=lambda: ToolEntry(name="ngspice"))
    defaults: Dict[str, object] = field(
        default_factory=lambda: {
            "ambient_temp_c": 25.0,
            "copper_oz": 1.0,
            "board_layers": 2,
            "fab_profile": "standard",
        }
    )

    def to_config_dict(self) -> Dict[str, object]:
        """Serialize into the JSON structure saved in config.json."""
        return {
            "schema_version": 1,
            "last_discovered_at": self.last_discovered_at,
            "tools": {
                "kicad_cli": asdict(self.kicad_cli),
                "ltspice": asdict(self.ltspice),
                "ngspice": asdict(self.ngspice),
            },
            "defaults": self.defaults,
        }


def _normalize_platform(platform_name: Optional[str]) -> str:
    raw = (platform_name or sys.platform).lower()
    if raw.startswith("win"):
        return "windows"
    if raw == "darwin" or raw.startswith("mac"):
        return "darwin"
    return "linux"


def _version_sort_key(path: Path) -> Tuple[Tuple[int, ...], str]:
    """Extract numeric version tuple from path segments for descending sort."""
    nums = [int(n) for n in re.findall(r"\d+", str(path))]
    return (tuple(nums), str(path))


def _is_valid_executable(candidate: Path, platform_norm: str) -> bool:
    if not candidate.is_file():
        return False
    if platform_norm == "windows":
        return True
    # On POSIX, allow Windows .exe inside Wine prefixes as well as +x binaries.
    if candidate.suffix.lower() == ".exe":
        return True
    return os.access(candidate, os.X_OK)


def _probe_kicad_version(executable: Path, timeout_s: float = 4.0) -> Optional[str]:
    """Safely query kicad-cli --version without blocking."""
    try:
        proc = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        output = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode == 0 and output:
            return output.splitlines()[0].strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return None


class ToolFinder:
    """Discovers KiCad CLI and LTspice installations and manages config.json."""

    def __init__(
        self,
        config_path: Optional[Path] = None,
        env: Optional[Mapping[str, str]] = None,
        platform_name: Optional[str] = None,
        which_fn: Optional[Callable[[str], Optional[str]]] = None,
        home_dir: Optional[Path] = None,
        probe_versions: bool = True,
    ) -> None:
        self.config_path = (
            Path(config_path).expanduser().resolve()
            if config_path
            else (PROJECT_ROOT / DEFAULT_CONFIG_FILENAME)
        )
        self.env: Mapping[str, str] = env if env is not None else os.environ
        self.platform_norm = _normalize_platform(platform_name)
        self.which_fn = which_fn or shutil.which
        self.home_dir = Path(home_dir) if home_dir else Path.home()
        self.probe_versions = probe_versions

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def resolve(
        self,
        kicad_override: Optional[str] = None,
        ltspice_override: Optional[str] = None,
        force_rediscover: bool = False,
        persist_overrides: bool = False,
        save_config: bool = True,
    ) -> ToolDiscoveryResult:
        """Resolve KiCad CLI and LTspice paths using overrides, cache, or discovery.

        Resolution order per tool:
        1. Explicit override (raises FileNotFoundError if invalid).
        2. Existing valid path in config.json (unless ``force_rediscover=True``).
        3. Auto-discovery from PATH and standard OS installation directories.
        """
        existing = self.load_config()
        existing_tools = existing.get("tools", {}) if isinstance(existing, dict) else {}
        existing_defaults = (
            existing.get("defaults")
            if isinstance(existing, dict) and isinstance(existing.get("defaults"), dict)
            else None
        )

        kicad_entry = self._resolve_single_tool(
            tool_name="kicad_cli",
            override=kicad_override,
            cached_data=existing_tools.get("kicad_cli"),
            force_rediscover=force_rediscover,
            discover_fn=self.discover_kicad_cli,
        )
        ltspice_entry = self._resolve_single_tool(
            tool_name="ltspice",
            override=ltspice_override,
            cached_data=existing_tools.get("ltspice"),
            force_rediscover=force_rediscover,
            discover_fn=self.discover_ltspice,
        )
        ngspice_entry = self._resolve_single_tool(
            tool_name="ngspice",
            override=None,
            cached_data=existing_tools.get("ngspice"),
            force_rediscover=force_rediscover,
            discover_fn=self.discover_ngspice,
        )

        now_iso = datetime.now(timezone.utc).isoformat()
        result = ToolDiscoveryResult(
            kicad_cli=kicad_entry,
            ltspice=ltspice_entry,
            ngspice=ngspice_entry,
            config_path=self.config_path,
            last_discovered_at=now_iso,
        )
        if existing_defaults:
            result.defaults.update(existing_defaults)

        if save_config:
            to_save = self._prepare_config_for_save(
                result=result,
                existing_tools=existing_tools,
                kicad_override=kicad_override,
                ltspice_override=ltspice_override,
                persist_overrides=persist_overrides,
            )
            self.save_config(to_save)

        return result

    def load_config(self) -> Dict[str, object]:
        """Load existing config.json if present and valid JSON."""
        if not self.config_path.is_file():
            return {}
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def save_config(self, result: ToolDiscoveryResult) -> Path:
        """Persist tool discovery result to config.json."""
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(result.to_config_dict(), indent=2) + "\n"
        self.config_path.write_text(payload, encoding="utf-8")
        return self.config_path

    def discover_kicad_cli(self) -> ToolEntry:
        """Search PATH and OS standard directories for kicad-cli."""
        # 1. Check PATH
        for exe_name in self._kicad_executable_names():
            found = self.which_fn(exe_name)
            if found:
                candidate = Path(found).expanduser()
                if _is_valid_executable(candidate, self.platform_norm):
                    version = _probe_kicad_version(candidate) if self.probe_versions else None
                    return ToolEntry(
                        name="kicad_cli",
                        path=str(candidate.resolve()),
                        source="path",
                        version=version,
                        verified=True,
                    )

        # 2. Check OS standard installation directories
        for candidate in self._kicad_standard_candidates():
            if _is_valid_executable(candidate, self.platform_norm):
                version = _probe_kicad_version(candidate) if self.probe_versions else None
                return ToolEntry(
                    name="kicad_cli",
                    path=str(candidate.resolve()),
                    source="standard_dir",
                    version=version,
                    verified=True,
                )

        return ToolEntry(name="kicad_cli", source="not_found", verified=False)

    def discover_ltspice(self) -> ToolEntry:
        """Search PATH, standard OS directories, and Wine prefixes for LTspice."""
        wine_bin = self._find_wine_binary()

        # 1. Check PATH
        for exe_name in self._ltspice_executable_names():
            found = self.which_fn(exe_name)
            if found:
                candidate = Path(found).expanduser()
                if _is_valid_executable(candidate, self.platform_norm):
                    needs_wine = (
                        self.platform_norm != "windows"
                        and candidate.suffix.lower() == ".exe"
                    )
                    return ToolEntry(
                        name="ltspice",
                        path=str(candidate.resolve()),
                        source="path",
                        needs_wine=needs_wine,
                        wine_path=wine_bin if needs_wine else None,
                        verified=True,
                    )

        # 2. Check native OS standard installation directories
        for candidate in self._ltspice_standard_candidates():
            if _is_valid_executable(candidate, self.platform_norm):
                needs_wine = (
                    self.platform_norm != "windows"
                    and candidate.suffix.lower() == ".exe"
                )
                return ToolEntry(
                    name="ltspice",
                    path=str(candidate.resolve()),
                    source="standard_dir",
                    needs_wine=needs_wine,
                    wine_path=wine_bin if needs_wine else None,
                    verified=True,
                )

        # 3. On Linux/macOS, also check Wine prefixes for LTspice.exe / XVIIx64.exe
        if self.platform_norm != "windows":
            for candidate in self._ltspice_wine_candidates():
                if candidate.is_file():
                    return ToolEntry(
                        name="ltspice",
                        path=str(candidate.resolve()),
                        source="wine",
                        needs_wine=True,
                        wine_path=wine_bin,
                        verified=True,
                    )

        return ToolEntry(name="ltspice", source="not_found", verified=False)

    def discover_ngspice(self) -> ToolEntry:
        """Search PATH and OS standard directories for ngspice."""
        exe_names = (
            ["ngspice_con.exe", "ngspice.exe", "ngspice"]
            if self.platform_norm == "windows"
            else ["ngspice"]
        )
        for exe_name in exe_names:
            found = self.which_fn(exe_name)
            if found:
                candidate = Path(found).expanduser()
                if _is_valid_executable(candidate, self.platform_norm):
                    version = _probe_kicad_version(candidate) if self.probe_versions else None
                    return ToolEntry(
                        name="ngspice",
                        path=str(candidate.resolve()),
                        source="path",
                        version=version,
                        verified=True,
                    )

        for candidate in self._ngspice_standard_candidates():
            if _is_valid_executable(candidate, self.platform_norm):
                version = _probe_kicad_version(candidate) if self.probe_versions else None
                return ToolEntry(
                    name="ngspice",
                    path=str(candidate.resolve()),
                    source="standard_dir",
                    version=version,
                    verified=True,
                )

        return ToolEntry(name="ngspice", source="not_found", verified=False)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _resolve_single_tool(
        self,
        tool_name: str,
        override: Optional[str],
        cached_data: object,
        force_rediscover: bool,
        discover_fn: Callable[[], ToolEntry],
    ) -> ToolEntry:
        if override:
            override_path = Path(override).expanduser()
            if not _is_valid_executable(override_path, self.platform_norm):
                raise FileNotFoundError(
                    f"Provided override path for {tool_name} does not exist or is not executable: {override}"
                )
            needs_wine = (
                self.platform_norm != "windows"
                and override_path.suffix.lower() == ".exe"
            )
            wine_bin = self._find_wine_binary() if needs_wine else None
            version = (
                _probe_kicad_version(override_path)
                if (tool_name == "kicad_cli" and self.probe_versions)
                else None
            )
            return ToolEntry(
                name=tool_name,
                path=str(override_path.resolve()),
                source="override",
                version=version,
                needs_wine=needs_wine,
                wine_path=wine_bin,
                verified=True,
            )

        if not force_rediscover and isinstance(cached_data, dict):
            cached_path_str = cached_data.get("path")
            if isinstance(cached_path_str, str) and cached_path_str:
                cached_path = Path(cached_path_str)
                if _is_valid_executable(cached_path, self.platform_norm):
                    return ToolEntry(
                        name=tool_name,
                        path=str(cached_path),
                        source=str(cached_data.get("source") or "config"),
                        version=cached_data.get("version"),
                        needs_wine=bool(cached_data.get("needs_wine", False)),
                        wine_path=cached_data.get("wine_path"),
                        verified=True,
                    )

        return discover_fn()

    def _prepare_config_for_save(
        self,
        result: ToolDiscoveryResult,
        existing_tools: object,
        kicad_override: Optional[str],
        ltspice_override: Optional[str],
        persist_overrides: bool,
    ) -> ToolDiscoveryResult:
        """Avoid overwriting auto-discovered paths with transient CLI overrides unless requested."""
        if persist_overrides or (not kicad_override and not ltspice_override):
            return result

        # If a transient override was passed, run discovery or preserve existing entry for disk save
        saved_kicad = result.kicad_cli
        if kicad_override and not persist_overrides:
            cached = existing_tools.get("kicad_cli") if isinstance(existing_tools, dict) else None
            saved_kicad = self._resolve_single_tool(
                "kicad_cli", None, cached, False, self.discover_kicad_cli
            )

        saved_ltspice = result.ltspice
        if ltspice_override and not persist_overrides:
            cached = existing_tools.get("ltspice") if isinstance(existing_tools, dict) else None
            saved_ltspice = self._resolve_single_tool(
                "ltspice", None, cached, False, self.discover_ltspice
            )

        return ToolDiscoveryResult(
            kicad_cli=saved_kicad,
            ltspice=saved_ltspice,
            ngspice=result.ngspice,
            config_path=result.config_path,
            last_discovered_at=result.last_discovered_at,
            defaults=dict(result.defaults),
        )

    def _find_wine_binary(self) -> Optional[str]:
        return self.which_fn("wine") or self.which_fn("wine64")

    def _kicad_executable_names(self) -> List[str]:
        if self.platform_norm == "windows":
            return ["kicad-cli.exe", "kicad-cli"]
        return ["kicad-cli"]

    def _ltspice_executable_names(self) -> List[str]:
        if self.platform_norm == "windows":
            return ["LTspice.exe", "XVIIx64.exe", "XVIIx86.exe", "scad3.exe"]
        if self.platform_norm == "darwin":
            return ["LTspice", "ltspice"]
        return ["ltspice", "LTspice", "LTspice.exe", "XVIIx64.exe"]

    def _windows_base_dirs(self) -> List[Path]:
        candidates: List[Optional[str]] = [
            self.env.get("ProgramFiles"),
            self.env.get("ProgramW6432"),
            self.env.get("ProgramFiles(x86)"),
            self.env.get("LOCALAPPDATA"),
        ]
        dirs: List[Path] = []
        seen: set[str] = set()
        for raw in candidates:
            if not raw:
                continue
            p = Path(raw)
            key = str(p).lower()
            if key not in seen:
                seen.add(key)
                dirs.append(p)
        # Standard fallbacks if env vars were stripped
        for fallback in (
            Path("C:/Program Files"),
            Path("C:/Program Files (x86)"),
            self.home_dir / "AppData" / "Local",
        ):
            key = str(fallback).lower()
            if key not in seen:
                seen.add(key)
                dirs.append(fallback)
        return dirs

    def _kicad_standard_candidates(self) -> List[Path]:
        candidates: List[Path] = []
        if self.platform_norm == "windows":
            roots: List[Path] = []
            for base in self._windows_base_dirs():
                roots.append(base / "KiCad")
                roots.append(base / "Programs" / "KiCad")
                try:
                    for kdir in base.glob("KiCad*"):
                        if kdir.is_dir():
                            roots.append(kdir)
                    for kdir in (base / "Programs").glob("KiCad*"):
                        if kdir.is_dir():
                            roots.append(kdir)
                except OSError:
                    pass
            roots.append(Path("C:/KiCad"))
            versioned_bins: List[Path] = []
            unversioned_bins: List[Path] = []
            for root in roots:
                if not root.is_dir():
                    continue
                direct = root / "bin" / "kicad-cli.exe"
                unversioned_bins.append(direct)
                try:
                    for sub in root.iterdir():
                        if sub.is_dir():
                            versioned_bins.append(sub / "bin" / "kicad-cli.exe")
                except OSError:
                    continue
            unversioned_bins.extend(
                [
                    self.home_dir / "scoop" / "apps" / "kicad" / "current" / "bin" / "kicad-cli.exe",
                    Path("C:/ProgramData/chocolatey/bin/kicad-cli.exe"),
                ]
            )
            versioned_bins.sort(key=_version_sort_key, reverse=True)
            candidates.extend(versioned_bins)
            candidates.extend(unversioned_bins)
        elif self.platform_norm == "darwin":
            candidates.extend(
                [
                    Path("/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli"),
                    self.home_dir / "Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
                    Path("/opt/homebrew/bin/kicad-cli"),
                    Path("/usr/local/bin/kicad-cli"),
                ]
            )
            apps_dir = Path("/Applications")
            if apps_dir.is_dir():
                try:
                    extra = sorted(
                        apps_dir.glob("KiCad*/KiCad.app/Contents/MacOS/kicad-cli"),
                        key=_version_sort_key,
                        reverse=True,
                    )
                    candidates.extend(extra)
                except OSError:
                    pass
        else:
            candidates.extend(
                [
                    Path("/usr/bin/kicad-cli"),
                    Path("/usr/local/bin/kicad-cli"),
                    Path("/snap/bin/kicad-cli"),
                    Path("/app/bin/kicad-cli"),
                    self.home_dir / ".local/bin/kicad-cli",
                ]
            )
        return _dedupe_paths(candidates)

    def _ltspice_standard_candidates(self) -> List[Path]:
        candidates: List[Path] = []
        if self.platform_norm == "windows":
            rel_paths = [
                Path("ADI/LTspice/LTspice.exe"),
                Path("Programs/ADI/LTspice/LTspice.exe"),
                Path("LTC/LTspiceXVII/XVIIx64.exe"),
                Path("LTC/LTspiceXVII/XVIIx86.exe"),
                Path("LTC/LTspiceIV/scad3.exe"),
                Path("Programs/LTC/LTspiceXVII/XVIIx64.exe"),
            ]
            for base in self._windows_base_dirs():
                for rel in rel_paths:
                    candidates.append(base / rel)
        elif self.platform_norm == "darwin":
            candidates.extend(
                [
                    Path("/Applications/LTspice.app/Contents/MacOS/LTspice"),
                    self.home_dir / "Applications/LTspice.app/Contents/MacOS/LTspice",
                    Path("/usr/local/bin/ltspice"),
                ]
            )
        else:
            candidates.extend(
                [
                    Path("/usr/bin/ltspice"),
                    Path("/usr/local/bin/ltspice"),
                    Path("/opt/ltspice/ltspice"),
                    self.home_dir / ".local/bin/ltspice",
                ]
            )
        return _dedupe_paths(candidates)

    def _ngspice_standard_candidates(self) -> List[Path]:
        candidates: List[Path] = []
        if self.platform_norm == "windows":
            rel_paths = [
                Path("Spice64/bin/ngspice_con.exe"),
                Path("Spice64/bin/ngspice.exe"),
                Path("ngspice/bin/ngspice_con.exe"),
                Path("ngspice/bin/ngspice.exe"),
            ]
            for base in self._windows_base_dirs():
                for rel in rel_paths:
                    candidates.append(base / rel)
        elif self.platform_norm == "darwin":
            candidates.extend(
                [
                    Path("/opt/homebrew/bin/ngspice"),
                    Path("/usr/local/bin/ngspice"),
                    Path("/Applications/ngspice/bin/ngspice"),
                ]
            )
        else:
            candidates.extend(
                [
                    Path("/usr/bin/ngspice"),
                    Path("/usr/local/bin/ngspice"),
                    self.home_dir / ".local/bin/ngspice",
                ]
            )
        return _dedupe_paths(candidates)

    def _ltspice_wine_candidates(self) -> List[Path]:
        prefixes: List[Path] = []
        wine_env = self.env.get("WINEPREFIX")
        if wine_env:
            prefixes.append(Path(wine_env).expanduser())
        prefixes.append(self.home_dir / ".wine")
        prefixes.append(self.home_dir / ".ltspice" / "wine")
        wine_bottles = self.home_dir / ".local" / "share" / "wineprefixes"
        if wine_bottles.is_dir():
            try:
                prefixes.extend(p for p in wine_bottles.iterdir() if p.is_dir())
            except OSError:
                pass

        rel_candidates = [
            Path("drive_c/Program Files/ADI/LTspice/LTspice.exe"),
            Path("drive_c/Program Files/LTC/LTspiceXVII/XVIIx64.exe"),
            Path("drive_c/Program Files (x86)/LTC/LTspiceXVII/XVIIx86.exe"),
            Path("drive_c/Program Files (x86)/LTC/LTspiceIV/scad3.exe"),
        ]

        candidates: List[Path] = []
        for prefix in _dedupe_paths(prefixes):
            for rel in rel_candidates:
                candidates.append(prefix / rel)
            # Also check user AppData inside the Wine prefix
            users_dir = prefix / "drive_c" / "users"
            if users_dir.is_dir():
                try:
                    for user_dir in users_dir.iterdir():
                        if user_dir.is_dir():
                            candidates.append(
                                user_dir
                                / "AppData/Local/Programs/ADI/LTspice/LTspice.exe"
                            )
                except OSError:
                    pass
        return _dedupe_paths(candidates)


def _dedupe_paths(paths: Iterable[Path]) -> List[Path]:
    out: List[Path] = []
    seen: set[str] = set()
    for p in paths:
        key = str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def discover_and_save_tools(
    config_path: Optional[Path] = None,
    kicad_override: Optional[str] = None,
    ltspice_override: Optional[str] = None,
    force_rediscover: bool = False,
    persist_overrides: bool = False,
) -> ToolDiscoveryResult:
    """Convenience function to discover EDA tools and persist config.json."""
    finder = ToolFinder(config_path=config_path)
    return finder.resolve(
        kicad_override=kicad_override,
        ltspice_override=ltspice_override,
        force_rediscover=force_rediscover,
        persist_overrides=persist_overrides,
        save_config=True,
    )
