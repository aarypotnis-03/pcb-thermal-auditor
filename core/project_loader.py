"""Multi-format & project archive ingestion for user schematics, PCBs, and SPICE libraries."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import time
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple
import uuid
import zipfile


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_UPLOADS_DIR = PROJECT_ROOT / "uploads"

SUPPORTED_UPLOAD_EXTENSIONS: Set[str] = {
    ".kicad_sch",
    ".kicad_pcb",
    ".asc",
    ".cir",
    ".net",
    ".sp",
    ".lib",
    ".mod",
    ".sub",
    ".asy",
    ".txt",
    ".zip",
}

MODEL_EXTENSIONS: Set[str] = {".lib", ".mod", ".sub", ".cir", ".txt"}


@dataclass
class LoadedProject:
    """Resolved project workspace containing primary entry file, paired PCB, and model libraries."""

    session_id: str
    session_dir: Path
    entry_path: Path
    entry_type: str  # kicad_sch | kicad_pcb | ltspice_asc | spice_netlist
    paired_pcb_path: Optional[Path] = None
    local_model_files: List[Path] = field(default_factory=list)
    symbol_files: List[Path] = field(default_factory=list)
    all_files: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


def cleanup_old_uploads(
    uploads_root: Path = DEFAULT_UPLOADS_DIR,
    max_age_hours: float = 24.0,
    max_sessions: int = 40,
) -> int:
    """Delete expired upload session directories under uploads/ safely."""
    if not uploads_root.is_dir():
        return 0
    now = time.time()
    cutoff = now - (max_age_hours * 3600.0)
    dirs = [d for d in uploads_root.iterdir() if d.is_dir()]
    dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    removed = 0
    for idx, d in enumerate(dirs):
        try:
            mtime = d.stat().st_mtime
            if idx >= max_sessions or mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> List[Path]:
    """Safely extract a .zip project archive preventing path-traversal (zip-slip)."""
    extracted: List[Path] = []
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            if member.is_dir():
                continue
            rel = Path(member.filename)
            if rel.is_absolute() or ".." in rel.parts:
                continue
            # Skip macOS metadata & git folders
            if any(part in {"__MACOSX", ".git"} for part in rel.parts):
                continue
            target = (dest_resolved / rel).resolve()
            if dest_resolved != target and dest_resolved not in target.parents:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member, "r") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted.append(target)
    return extracted


def _find_kicad_root_schematic(sch_files: Sequence[Path]) -> Path:
    """Pick the top-level .kicad_sch (not referenced as a hierarchical sub-sheet)."""
    if len(sch_files) == 1:
        return sch_files[0]

    referenced_subsheets: Set[str] = set()
    sheetfile_re = re.compile(r'\(property\s+"Sheetfile"\s+"([^"]+)"', re.IGNORECASE)
    for sch in sch_files:
        try:
            txt = sch.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in sheetfile_re.finditer(txt):
            referenced_subsheets.add(Path(m.group(1)).name.lower())

    roots = [s for s in sch_files if s.name.lower() not in referenced_subsheets]
    candidates = roots if roots else list(sch_files)
    # Prefer shallowest path, then shortest filename
    candidates.sort(key=lambda p: (len(p.parts), len(p.name), p.name.lower()))
    return candidates[0]


def _pick_matching_pcb(entry_path: Path, pcb_files: Sequence[Path]) -> Optional[Path]:
    if not pcb_files:
        return None
    stem = entry_path.stem.lower()
    for p in pcb_files:
        if p.stem.lower() == stem:
            return p
    return sorted(pcb_files, key=lambda p: (len(p.parts), p.name.lower()))[0]


def resolve_session_workspace(
    session_dir: Path,
    session_id: str,
    notes: Optional[List[str]] = None,
) -> LoadedProject:
    """Scan a session directory and resolve primary entry file, paired PCB, and model libraries."""
    all_paths = sorted(
        (p for p in session_dir.rglob("*") if p.is_file()),
        key=lambda p: (len(p.parts), p.name.lower()),
    )
    if not all_paths:
        raise ValueError("Uploaded project contains no readable files.")

    sch_files = [p for p in all_paths if p.suffix.lower() == ".kicad_sch"]
    pcb_files = [p for p in all_paths if p.suffix.lower() == ".kicad_pcb"]
    asc_files = [p for p in all_paths if p.suffix.lower() == ".asc"]
    cir_files = [p for p in all_paths if p.suffix.lower() in {".cir", ".net", ".sp"}]
    model_files = [p for p in all_paths if p.suffix.lower() in MODEL_EXTENSIONS]
    symbol_files = [p for p in all_paths if p.suffix.lower() == ".asy"]

    resolved_notes = list(notes or [])
    entry_path: Optional[Path] = None
    entry_type = ""
    paired_pcb: Optional[Path] = None

    if sch_files:
        entry_path = _find_kicad_root_schematic(sch_files)
        entry_type = "kicad_sch"
        paired_pcb = _pick_matching_pcb(entry_path, pcb_files)
        if len(sch_files) > 1:
            resolved_notes.append(
                f"Detected {len(sch_files)} KiCad sheets; selected root schematic '{entry_path.name}'."
            )
    elif asc_files:
        entry_path = asc_files[0]
        entry_type = "ltspice_asc"
    elif cir_files:
        entry_path = cir_files[0]
        entry_type = "spice_netlist"
    elif pcb_files:
        entry_path = pcb_files[0]
        entry_type = "kicad_pcb"
        paired_pcb = pcb_files[0]
    else:
        raise ValueError(
            "No supported entry file found (.kicad_sch, .kicad_pcb, .asc, .cir, .net, or .sp)."
        )

    # Exclude the entry_path itself from local_model_files if it was a .cir entry
    local_models = [m for m in model_files if m.resolve() != entry_path.resolve()]
    if paired_pcb and entry_type == "kicad_sch":
        resolved_notes.append(f"Paired layout '{paired_pcb.name}' with schematic '{entry_path.name}'.")
    if local_models:
        resolved_notes.append(
            "Discovered local SPICE libraries: " + ", ".join(m.name for m in local_models[:8])
        )

    rel_files = [str(p.relative_to(session_dir)).replace("\\", "/") for p in all_paths]
    return LoadedProject(
        session_id=session_id,
        session_dir=session_dir,
        entry_path=entry_path,
        entry_type=entry_type,
        paired_pcb_path=paired_pcb,
        local_model_files=local_models,
        symbol_files=symbol_files,
        all_files=rel_files,
        notes=resolved_notes,
    )


def ingest_uploaded_files(
    file_items: Sequence[Tuple[str, bytes]],
    *,
    session_id: Optional[str] = None,
    uploads_root: Optional[Path] = None,
) -> LoadedProject:
    """Persist uploaded files or .zip archives into uploads/<session_id>/ and resolve project."""
    root = uploads_root or DEFAULT_UPLOADS_DIR
    root.mkdir(parents=True, exist_ok=True)
    cleanup_old_uploads(root)

    sid = session_id or uuid.uuid4().hex[:12]
    session_dir = root / sid
    session_dir.mkdir(parents=True, exist_ok=True)

    notes: List[str] = []
    for raw_name, content in file_items:
        clean_name = Path(raw_name).name
        if not clean_name:
            continue
        suffix = Path(clean_name).suffix.lower()
        if suffix not in SUPPORTED_UPLOAD_EXTENSIONS:
            raise ValueError(
                f"Unsupported file extension '{suffix}' on '{clean_name}'. "
                "Supported: .kicad_sch, .kicad_pcb, .asc, .cir, .net, .sp, .lib, .mod, .sub, .asy, .txt, .zip."
            )
        target = session_dir / clean_name
        target.write_bytes(content)
        if suffix == ".zip":
            extracted = _safe_extract_zip(target, session_dir)
            target.unlink(missing_ok=True)
            notes.append(f"Extracted {len(extracted)} file(s) from archive '{clean_name}'.")

    return resolve_session_workspace(session_dir, sid, notes=notes)


def load_project_from_path(
    input_path: Path,
    *,
    uploads_root: Optional[Path] = None,
) -> LoadedProject:
    """Load a user file or .zip archive from anywhere on the filesystem (for CLI / API)."""
    resolved = Path(input_path).expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Input file not found: {resolved}")

    suffix = resolved.suffix.lower()
    if suffix == ".zip":
        return ingest_uploaded_files(
            [(resolved.name, resolved.read_bytes())],
            uploads_root=uploads_root,
        )

    # Single file on disk: discover companion .kicad_pcb and .lib/.mod/.sub in same folder
    parent_dir = resolved.parent
    companion_models = sorted(
        p for p in parent_dir.iterdir()
        if p.is_file() and p.suffix.lower() in MODEL_EXTENSIONS and p.resolve() != resolved
    )
    paired_pcb: Optional[Path] = None
    if suffix == ".kicad_sch":
        pcb_candidate = resolved.with_suffix(".kicad_pcb")
        if pcb_candidate.is_file():
            paired_pcb = pcb_candidate
        else:
            pcbs = sorted(parent_dir.glob("*.kicad_pcb"))
            if len(pcbs) == 1:
                paired_pcb = pcbs[0]
        entry_type = "kicad_sch"
    elif suffix == ".kicad_pcb":
        entry_type = "kicad_pcb"
        paired_pcb = resolved
    elif suffix == ".asc":
        entry_type = "ltspice_asc"
    elif suffix in {".cir", ".net", ".sp"}:
        entry_type = "spice_netlist"
    else:
        raise ValueError(
            f"Unsupported input format '{resolved.suffix}'. Expected .kicad_sch, .kicad_pcb, .asc, .cir, .net, .sp, or .zip."
        )

    notes: List[str] = []
    if paired_pcb and entry_type == "kicad_sch":
        notes.append(f"Paired sibling PCB layout '{paired_pcb.name}'.")
    if companion_models:
        notes.append("Discovered sibling model libraries: " + ", ".join(m.name for m in companion_models[:8]))

    return LoadedProject(
        session_id="local",
        session_dir=parent_dir,
        entry_path=resolved,
        entry_type=entry_type,
        paired_pcb_path=paired_pcb,
        local_model_files=companion_models,
        all_files=[resolved.name],
        notes=notes,
    )
