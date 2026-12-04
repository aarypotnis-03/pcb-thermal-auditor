"""FastAPI backend wrapping core.analyze_schematic() and ToolFinder."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import tempfile
from typing import Any, Dict, List, Optional
import uuid

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from core.ltspice_synthesizer import synthesize_ltspice_circuit
from core.models import AuditSettings
from core.pipeline import analyze_schematic, run_audit_and_export, run_autonomous_ltspice_audit
from core.project_loader import (
    DEFAULT_UPLOADS_DIR,
    LoadedProject,
    ingest_uploaded_files,
    resolve_session_workspace,
)
from core.thermal_analyzer import load_component_ratings
from core.tool_finder import ToolFinder


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = PROJECT_ROOT / "samples"
STATIC_DIR = Path(__file__).resolve().parent / "static"
UPLOADS_DIR = DEFAULT_UPLOADS_DIR
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
DOWNLOADS_DIR = Path(tempfile.gettempdir()) / "pcb_thermal_auditor_reports"
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_EXTENSIONS = {".kicad_sch", ".asc"}

# In-memory cache mapping report_id -> metadata & generated artifact paths
_REPORT_CACHE: Dict[str, Dict[str, Any]] = {}
# Session-scoped recent uploaded user boards (most recent first)
_RECENT_UPLOADS: List[Dict[str, Any]] = []

app = FastAPI(
    title="PCB Thermal & Fabrication Auditor",
    version="0.3.0",
    description="LTspice x ANSYS Multiphysics EDA Workbench UI wrapping core.analyze_schematic()",
)

if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _safe_sample_path(sample_name: str) -> Path:
    """Resolve a filename inside samples/ safely without path traversal."""
    clean_name = Path(sample_name).name
    if not clean_name or clean_name != sample_name:
        raise HTTPException(status_code=400, detail="Invalid sample filename.")
    candidate = (SAMPLES_DIR / clean_name).resolve()
    if candidate.parent != SAMPLES_DIR.resolve() or not candidate.is_file():
        raise HTTPException(status_code=404, detail=f"Sample not found: {clean_name}")
    if candidate.suffix.lower() not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Unsupported sample format.")
    return candidate


def _run_staged_analysis(
    staged_input: Path,
    orig_name: str,
    report_id: str,
    ambient_temp: float,
    copper_oz: float = 1.0,
    board_layers: int = 2,
) -> Dict[str, Any]:
    """Execute analyze_schematic on a staged file and cache the generated .xlsx."""
    orig_stem = Path(orig_name).stem
    cached_xlsx = DOWNLOADS_DIR / f"{report_id}_{orig_stem}_thermal_fab_report.xlsx"
    cached_schematic = DOWNLOADS_DIR / f"{report_id}_{orig_name}"
    shutil.copy2(staged_input, cached_schematic)

    settings = AuditSettings(
        ambient_temp_c=float(ambient_temp),
        copper_oz=float(copper_oz),
        board_layers=int(board_layers),
    )
    result = analyze_schematic(
        input_path=staged_input,
        ambient_temp=float(ambient_temp),
        output_xlsx=cached_xlsx,
        settings=settings,
    )

    download_filename = f"{orig_stem}_thermal_fab_report.xlsx"
    _REPORT_CACHE[report_id] = {
        "xlsx_path": cached_xlsx,
        "download_name": download_filename,
        "schematic_path": cached_schematic,
        "orig_name": orig_name,
        "settings": {
            "ambient_temp_c": float(ambient_temp),
            "copper_oz": float(copper_oz),
            "board_layers": int(board_layers),
        },
    }

    result["report_id"] = report_id
    result["download_url"] = f"/api/download/{report_id}"
    result["download_asc_url"] = f"/api/download-asc/{report_id}"
    result["input_filename"] = orig_name
    return result


@app.get("/", response_class=HTMLResponse)
def serve_index() -> FileResponse:
    """Serve the single-page LTspice x ANSYS EDA Workbench interface."""
    index_file = STATIC_DIR / "index.html"
    if not index_file.is_file():
        raise HTTPException(status_code=404, detail="Frontend index.html not found.")
    return FileResponse(str(index_file), media_type="text/html")


@app.get("/api/status")
def get_tool_status() -> Dict[str, Any]:
    """Check config.json via ToolFinder and return KiCad CLI, LTspice, and ngspice status."""
    finder = ToolFinder()
    resolved = finder.resolve(save_config=True)
    tools_payload = {
        "kicad_cli": asdict(resolved.kicad_cli),
        "ltspice": asdict(resolved.ltspice),
        "ngspice": asdict(resolved.ngspice),
    }
    for entry in tools_payload.values():
        entry["available"] = bool(entry.get("path") and Path(entry["path"]).is_file())
    return {
        "status": "ok",
        "config_path": str(resolved.config_path),
        "last_discovered_at": resolved.last_discovered_at,
        "tools": tools_payload,
    }


@app.get("/api/ratings")
def get_component_ratings() -> Dict[str, Any]:
    """Return standard package thermal/power ratings from data/component_ratings.json."""
    return {"packages": load_component_ratings()}


@app.get("/api/samples")
def list_samples() -> Dict[str, List[Dict[str, Any]]]:
    """List available .kicad_sch and .asc files under samples/."""
    samples: List[Dict[str, Any]] = []
    if SAMPLES_DIR.is_dir():
        for file_path in sorted(SAMPLES_DIR.iterdir(), key=lambda p: p.name.lower()):
            if file_path.is_file() and file_path.suffix.lower() in ALLOWED_EXTENSIONS:
                fmt = "kicad_sch" if file_path.suffix.lower() == ".kicad_sch" else "ltspice_asc"
                samples.append(
                    {
                        "name": file_path.name,
                        "format": fmt,
                        "size_bytes": file_path.stat().st_size,
                        "label": file_path.stem.replace("_", " ").title(),
                    }
                )
    return {"samples": samples}


@app.post("/api/analyze")
async def analyze_endpoint(
    file: Optional[UploadFile] = File(None),
    sample_name: Optional[str] = Form(None),
    ambient_temp: float = Form(25.0),
    copper_oz: float = Form(1.0),
    board_layers: int = Form(2),
) -> Dict[str, Any]:
    """Analyze an uploaded schematic or a sample schematic and return full audit JSON + report_id."""
    if file is None and not sample_name:
        raise HTTPException(
            status_code=400,
            detail="Provide either a schematic file upload or a sample_name.",
        )

    report_id = uuid.uuid4().hex[:12]
    work_dir = Path(tempfile.mkdtemp(prefix=f"pcb_audit_{report_id}_"))

    try:
        if file is not None and file.filename:
            orig_name = Path(file.filename).name
            suffix = Path(orig_name).suffix.lower()
            if suffix not in ALLOWED_EXTENSIONS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported file extension '{suffix}'. Expected .kicad_sch or .asc.",
                )
            staged_input = work_dir / orig_name
            content = await file.read()
            staged_input.write_bytes(content)
        else:
            sample_path = _safe_sample_path(sample_name or "")
            orig_name = sample_path.name
            staged_input = work_dir / orig_name
            shutil.copy2(sample_path, staged_input)

        return _run_staged_analysis(
            staged_input=staged_input,
            orig_name=orig_name,
            report_id=report_id,
            ambient_temp=ambient_temp,
            copper_oz=copper_oz,
            board_layers=board_layers,
        )
    except HTTPException:
        raise
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


@app.post("/api/analyze-sample")
async def analyze_sample_endpoint(request: Request) -> Dict[str, Any]:
    """Run one-click analysis on a sample schematic from samples/ without manual upload."""
    sample_name: Optional[str] = request.query_params.get("sample_name")
    ambient_temp: float = 25.0
    copper_oz: float = 1.0
    board_layers: int = 2

    if "ambient_temp" in request.query_params:
        try:
            ambient_temp = float(request.query_params["ambient_temp"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid ambient_temp query value.") from exc

    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        try:
            body = await request.json()
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON payload.") from exc
        if isinstance(body, dict):
            sample_name = body.get("sample_name") or body.get("name") or sample_name
            if body.get("ambient_temp") is not None:
                ambient_temp = float(body["ambient_temp"])
            if body.get("copper_oz") is not None:
                copper_oz = float(body["copper_oz"])
            if body.get("board_layers") is not None:
                board_layers = int(body["board_layers"])
    elif "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        sample_name = str(form.get("sample_name") or form.get("name") or sample_name or "")
        if form.get("ambient_temp") is not None:
            ambient_temp = float(str(form.get("ambient_temp")))
        if form.get("copper_oz") is not None:
            copper_oz = float(str(form.get("copper_oz")))
        if form.get("board_layers") is not None:
            board_layers = int(str(form.get("board_layers")))

    if not sample_name:
        raise HTTPException(status_code=400, detail="sample_name is required.")

    sample_path = _safe_sample_path(sample_name)
    report_id = uuid.uuid4().hex[:12]
    work_dir = Path(tempfile.mkdtemp(prefix=f"pcb_sample_{report_id}_"))
    try:
        staged_input = work_dir / sample_path.name
        shutil.copy2(sample_path, staged_input)
        return _run_staged_analysis(
            staged_input=staged_input,
            orig_name=sample_path.name,
            report_id=report_id,
            ambient_temp=ambient_temp,
            copper_oz=copper_oz,
            board_layers=board_layers,
        )
    except HTTPException:
        raise
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


@app.post("/api/export-modified")
async def export_modified_report(request: Request) -> FileResponse:
    """Re-run thermal & fab analysis with What-If package overrides and stream updated .xlsx."""
    try:
        body = await request.json()
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.") from exc

    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object.")

    report_id = str(body.get("report_id") or "").strip()
    sample_name = str(body.get("sample_name") or "").strip()
    raw_overrides = body.get("package_overrides")
    if raw_overrides is None:
        raw_overrides = body.get("overrides") or {}
    if not isinstance(raw_overrides, dict):
        raise HTTPException(status_code=400, detail="package_overrides must be a mapping of ref -> package.")

    clean_overrides: Dict[str, str] = {
        str(k).strip(): str(v).strip()
        for k, v in raw_overrides.items()
        if str(k).strip() and str(v).strip()
    }

    work_dir: Optional[Path] = None
    try:
        if report_id:
            entry = _REPORT_CACHE.get(report_id)
            if not entry:
                raise HTTPException(status_code=404, detail="Report ID not found or expired.")
            schematic_path = Path(entry["schematic_path"])
            if not schematic_path.is_file():
                raise HTTPException(status_code=404, detail="Cached schematic source missing on disk.")
            orig_name = str(entry["orig_name"])
            cached_cfg = entry.get("settings") or {}
        elif sample_name:
            sample_path = _safe_sample_path(sample_name)
            work_dir = Path(tempfile.mkdtemp(prefix="pcb_mod_"))
            schematic_path = work_dir / sample_path.name
            shutil.copy2(sample_path, schematic_path)
            orig_name = sample_path.name
            cached_cfg = {}
        else:
            raise HTTPException(
                status_code=400,
                detail="Provide report_id or sample_name to export a modified report.",
            )

        ambient_temp = float(
            body.get("ambient_temp")
            if body.get("ambient_temp") is not None
            else cached_cfg.get("ambient_temp_c", 25.0)
        )
        copper_oz = float(
            body.get("copper_oz")
            if body.get("copper_oz") is not None
            else cached_cfg.get("copper_oz", 1.0)
        )
        board_layers = int(
            body.get("board_layers")
            if body.get("board_layers") is not None
            else cached_cfg.get("board_layers", 2)
        )

        settings = AuditSettings(
            ambient_temp_c=ambient_temp,
            copper_oz=copper_oz,
            board_layers=board_layers,
        )
        orig_stem = Path(orig_name).stem
        suffix_tag = "modified_thermal_fab_report" if clean_overrides else "thermal_fab_report"
        export_id = uuid.uuid4().hex[:8]
        out_xlsx = DOWNLOADS_DIR / f"{export_id}_{orig_stem}_{suffix_tag}.xlsx"

        cached_entry = _REPORT_CACHE.get(report_id) or {}
        raw_rail_overrides = body.get("rail_overrides")
        if raw_rail_overrides is None:
            raw_rail_overrides = cached_entry.get("rail_overrides")
        clean_rail_overrides: Optional[Dict[str, float]] = None
        if isinstance(raw_rail_overrides, dict) and raw_rail_overrides:
            clean_rail_overrides = {
                str(k).strip(): float(v)
                for k, v in raw_rail_overrides.items()
                if str(k).strip()
            }

        if cached_entry.get("synthesized") or clean_rail_overrides or cached_entry.get("component_overrides") or cached_entry.get("paired_pcb_path"):
            raw_comp_overrides = body.get("component_overrides")
            if raw_comp_overrides is None:
                raw_comp_overrides = cached_entry.get("component_overrides")
            clean_comp_overrides: Optional[Dict[str, float]] = None
            if isinstance(raw_comp_overrides, dict) and raw_comp_overrides:
                clean_comp_overrides = {
                    str(k).strip(): float(v)
                    for k, v in raw_comp_overrides.items()
                    if str(k).strip()
                }
            _, _, _, written = run_autonomous_ltspice_audit(
                input_path=schematic_path,
                ambient_temp=ambient_temp,
                output_xlsx=out_xlsx,
                settings=settings,
                rail_overrides=clean_rail_overrides,
                package_overrides=clean_overrides or None,
                component_overrides=clean_comp_overrides,
                paired_pcb_path=cached_entry.get("paired_pcb_path"),
                local_model_files=cached_entry.get("local_model_files"),
                work_dir=DOWNLOADS_DIR / f"exp_{export_id}",
            )
        else:
            _, written = run_audit_and_export(
                schematic_path=schematic_path,
                output_path=out_xlsx,
                settings=settings,
                package_overrides=clean_overrides,
            )

        return FileResponse(
            path=str(written),
            filename=f"{orig_stem}_{suffix_tag}.xlsx",
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except HTTPException:
        raise
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)


@app.post("/api/whatif")
async def whatif_reanalyze(request: Request) -> Dict[str, Any]:
    """Re-run full audit on a cached schematic with updated ambient_temp or package_overrides."""
    try:
        body = await request.json()
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.") from exc

    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object.")

    report_id = str(body.get("report_id") or "").strip()
    if not report_id:
        raise HTTPException(status_code=400, detail="report_id is required.")

    entry = _REPORT_CACHE.get(report_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Report ID not found or expired.")
    schematic_path = Path(entry["schematic_path"])
    if not schematic_path.is_file():
        raise HTTPException(status_code=404, detail="Cached schematic source missing on disk.")

    cached_cfg = entry.get("settings") or {}
    ambient_temp = float(
        body.get("ambient_temp")
        if body.get("ambient_temp") is not None
        else cached_cfg.get("ambient_temp_c", 25.0)
    )
    copper_oz = float(
        body.get("copper_oz")
        if body.get("copper_oz") is not None
        else cached_cfg.get("copper_oz", 1.0)
    )
    board_layers = int(
        body.get("board_layers")
        if body.get("board_layers") is not None
        else cached_cfg.get("board_layers", 2)
    )
    raw_overrides = body.get("package_overrides") or {}
    if not isinstance(raw_overrides, dict):
        raise HTTPException(status_code=400, detail="package_overrides must be a mapping.")
    clean_overrides: Dict[str, str] = {
        str(k).strip(): str(v).strip()
        for k, v in raw_overrides.items()
        if str(k).strip() and str(v).strip()
    }

    orig_name = str(entry["orig_name"])
    orig_stem = Path(orig_name).stem
    new_report_id = uuid.uuid4().hex[:12]
    new_xlsx = DOWNLOADS_DIR / f"{new_report_id}_{orig_stem}_thermal_fab_report.xlsx"
    new_schematic = DOWNLOADS_DIR / f"{new_report_id}_{orig_name}"
    shutil.copy2(schematic_path, new_schematic)

    settings = AuditSettings(
        ambient_temp_c=ambient_temp,
        copper_oz=copper_oz,
        board_layers=board_layers,
    )
    result = analyze_schematic(
        input_path=new_schematic,
        ambient_temp=ambient_temp,
        output_xlsx=new_xlsx,
        settings=settings,
        package_overrides=clean_overrides or None,
    )

    _REPORT_CACHE[new_report_id] = {
        "xlsx_path": new_xlsx,
        "download_name": f"{orig_stem}_thermal_fab_report.xlsx",
        "schematic_path": new_schematic,
        "orig_name": orig_name,
        "settings": {
            "ambient_temp_c": ambient_temp,
            "copper_oz": copper_oz,
            "board_layers": board_layers,
        },
    }
    result["report_id"] = new_report_id
    result["download_url"] = f"/api/download/{new_report_id}"
    result["input_filename"] = orig_name
    return result


def _parse_json_mapping(raw: Optional[str]) -> Dict[str, Any]:
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON override payload: {exc}") from exc


def _record_recent_upload(entry: Dict[str, Any]) -> None:
    sid = entry.get("session_id")
    _RECENT_UPLOADS[:] = [item for item in _RECENT_UPLOADS if item.get("session_id") != sid]
    _RECENT_UPLOADS.insert(0, entry)
    if len(_RECENT_UPLOADS) > 20:
        del _RECENT_UPLOADS[20:]


@app.get("/api/recent-uploads")
def list_recent_uploads() -> Dict[str, List[Dict[str, Any]]]:
    """Return recently uploaded user projects/boards for quick switching."""
    active = [
        item for item in _RECENT_UPLOADS
        if Path(item.get("session_dir", "")).is_dir()
    ]
    return {"uploads": active}


@app.post("/api/upload-analyze")
async def upload_analyze_endpoint(
    files: List[UploadFile] = File(default=[]),
    file: Optional[UploadFile] = File(None),
    session_id: Optional[str] = Form(None),
    ambient_temp: float = Form(25.0),
    copper_oz: float = Form(1.0),
    board_layers: int = Form(2),
    rail_overrides: Optional[str] = Form(None),
    component_overrides: Optional[str] = Form(None),
    package_overrides: Optional[str] = Form(None),
) -> Dict[str, Any]:
    """Upload single files, companion file sets, or .zip archives and run full thermal/LTspice audit."""
    incoming: List[UploadFile] = list(files or [])
    if file is not None and file.filename:
        incoming.append(file)

    clean_rails: Dict[str, float] = {
        str(k).strip(): float(v)
        for k, v in _parse_json_mapping(rail_overrides).items()
        if str(k).strip() and v is not None and str(v).strip() != ""
    }
    clean_comps: Dict[str, float] = {
        str(k).strip(): float(v)
        for k, v in _parse_json_mapping(component_overrides).items()
        if str(k).strip() and v is not None and str(v).strip() != ""
    }
    clean_pkgs: Dict[str, str] = {
        str(k).strip(): str(v).strip()
        for k, v in _parse_json_mapping(package_overrides).items()
        if str(k).strip() and str(v).strip()
    }

    try:
        loaded: LoadedProject
        if incoming:
            items: List[tuple[str, bytes]] = []
            for uf in incoming:
                if uf.filename:
                    items.append((uf.filename, await uf.read()))
            if not items:
                raise HTTPException(status_code=400, detail="Uploaded file list is empty.")
            loaded = ingest_uploaded_files(items, uploads_root=UPLOADS_DIR)
        elif session_id:
            clean_sid = Path(session_id).name
            s_dir = (UPLOADS_DIR / clean_sid).resolve()
            if s_dir.parent != UPLOADS_DIR.resolve() or not s_dir.is_dir():
                raise HTTPException(status_code=404, detail=f"Upload session not found: {clean_sid}")
            loaded = resolve_session_workspace(s_dir, clean_sid)
        else:
            raise HTTPException(
                status_code=400,
                detail="Upload one or more files (.kicad_sch, .kicad_pcb, .asc, .cir, .lib, .zip) or provide session_id.",
            )

        report_id = uuid.uuid4().hex[:12]
        orig_name = loaded.entry_path.name
        orig_stem = loaded.entry_path.stem
        cached_xlsx = DOWNLOADS_DIR / f"{report_id}_{orig_stem}_thermal_fab_report.xlsx"
        cached_asc = DOWNLOADS_DIR / f"{report_id}_{orig_stem}_synthesized.asc"
        sim_work_dir = loaded.session_dir / "_sim" / report_id

        settings = AuditSettings(
            ambient_temp_c=float(ambient_temp),
            copper_oz=float(copper_oz),
            board_layers=int(board_layers),
        )
        result, circuit, _, _ = run_autonomous_ltspice_audit(
            input_path=loaded.entry_path,
            ambient_temp=ambient_temp,
            output_xlsx=cached_xlsx,
            output_asc=cached_asc if loaded.entry_type != "kicad_pcb" else None,
            settings=settings,
            rail_overrides=clean_rails or None,
            package_overrides=clean_pkgs or None,
            component_overrides=clean_comps or None,
            paired_pcb_path=loaded.paired_pcb_path,
            local_model_files=loaded.local_model_files,
            work_dir=sim_work_dir,
        )

        has_asc = circuit is not None and cached_asc.is_file()
        _REPORT_CACHE[report_id] = {
            "xlsx_path": cached_xlsx,
            "download_name": f"{orig_stem}_thermal_fab_report.xlsx",
            "asc_path": cached_asc if has_asc else None,
            "asc_download_name": f"{orig_stem}_synthesized.asc",
            "schematic_path": loaded.entry_path,
            "orig_name": orig_name,
            "session_id": loaded.session_id,
            "paired_pcb_path": loaded.paired_pcb_path,
            "local_model_files": loaded.local_model_files,
            "synthesized": circuit is not None,
            "rail_overrides": clean_rails,
            "component_overrides": clean_comps,
            "settings": {
                "ambient_temp_c": float(ambient_temp),
                "copper_oz": float(copper_oz),
                "board_layers": int(board_layers),
            },
        }

        _record_recent_upload(
            {
                "session_id": loaded.session_id,
                "session_dir": str(loaded.session_dir),
                "report_id": report_id,
                "entry_filename": orig_name,
                "entry_type": loaded.entry_type,
                "has_pcb_layout": bool(loaded.paired_pcb_path),
                "uploaded_files": loaded.all_files,
                "ambient_temp_c": float(ambient_temp),
                "feasibility_verdict": result.get("feasibility_verdict"),
                "uploaded_at": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
            }
        )

        result["report_id"] = report_id
        result["session_id"] = loaded.session_id
        result["uploaded_files"] = loaded.all_files
        result["has_pcb_layout"] = bool(loaded.paired_pcb_path)
        result["download_url"] = f"/api/download/{report_id}"
        result["download_asc_url"] = f"/api/download-asc/{report_id}" if has_asc else None
        result["input_filename"] = orig_name
        return result
    except HTTPException:
        raise
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/synthesize-and-run")
async def synthesize_and_run_endpoint(request: Request) -> Dict[str, Any]:
    """Synthesize an LTspice .asc schematic, run headless simulation, and return thermal/fab audit."""
    sample_name: Optional[str] = request.query_params.get("sample_name")
    report_id_in: Optional[str] = None
    ambient_temp: float = 25.0
    copper_oz: float = 1.0
    board_layers: int = 2
    rail_overrides: Dict[str, float] = {}
    package_overrides: Dict[str, str] = {}
    component_overrides: Dict[str, float] = {}
    upload_file: Optional[UploadFile] = None

    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        try:
            body = await request.json()
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON payload.") from exc
        if isinstance(body, dict):
            sample_name = body.get("sample_name") or body.get("name") or sample_name
            report_id_in = body.get("report_id")
            if body.get("ambient_temp") is not None:
                ambient_temp = float(body["ambient_temp"])
            if body.get("copper_oz") is not None:
                copper_oz = float(body["copper_oz"])
            if body.get("board_layers") is not None:
                board_layers = int(body["board_layers"])
            if isinstance(body.get("rail_overrides"), dict):
                rail_overrides = {
                    str(k).strip(): float(v)
                    for k, v in body["rail_overrides"].items()
                    if str(k).strip() and v is not None and str(v).strip() != ""
                }
            if isinstance(body.get("package_overrides"), dict):
                package_overrides = {
                    str(k).strip(): str(v).strip()
                    for k, v in body["package_overrides"].items()
                    if str(k).strip() and str(v).strip()
                }
            if isinstance(body.get("component_overrides"), dict):
                component_overrides = {
                    str(k).strip(): float(v)
                    for k, v in body["component_overrides"].items()
                    if str(k).strip() and v is not None and str(v).strip() != ""
                }
    elif "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        maybe_file = form.get("file")
        if hasattr(maybe_file, "filename") and getattr(maybe_file, "filename", None):
            upload_file = maybe_file  # type: ignore[assignment]
        sample_name = str(form.get("sample_name") or form.get("name") or sample_name or "").strip() or None
        report_id_in = str(form.get("report_id") or "").strip() or None
        if form.get("ambient_temp") is not None:
            ambient_temp = float(str(form.get("ambient_temp")))
        if form.get("copper_oz") is not None:
            copper_oz = float(str(form.get("copper_oz")))
        if form.get("board_layers") is not None:
            board_layers = int(str(form.get("board_layers")))
        raw_rails = form.get("rail_overrides")
        if raw_rails:
            parsed_r = json.loads(str(raw_rails))
            if isinstance(parsed_r, dict):
                rail_overrides = {str(k).strip(): float(v) for k, v in parsed_r.items() if str(k).strip()}
        raw_pkgs = form.get("package_overrides")
        if raw_pkgs:
            parsed_p = json.loads(str(raw_pkgs))
            if isinstance(parsed_p, dict):
                package_overrides = {str(k).strip(): str(v).strip() for k, v in parsed_p.items() if str(k).strip()}

    report_id = uuid.uuid4().hex[:12]
    work_dir = Path(tempfile.mkdtemp(prefix=f"pcb_syn_{report_id}_"))
    try:
        paired_pcb_in: Optional[Path] = None
        local_models_in: Optional[List[Path]] = None
        session_id_in: Optional[str] = None
        if upload_file is not None and upload_file.filename:
            orig_name = Path(upload_file.filename).name
            suffix = Path(orig_name).suffix.lower()
            if suffix not in ALLOWED_EXTENSIONS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported file extension '{suffix}'. Expected .kicad_sch or .asc.",
                )
            staged_input = work_dir / orig_name
            staged_input.write_bytes(await upload_file.read())
        elif report_id_in and report_id_in in _REPORT_CACHE:
            entry = _REPORT_CACHE[report_id_in]
            cached_src = Path(entry["schematic_path"])
            if not cached_src.is_file():
                raise HTTPException(status_code=404, detail="Cached schematic source missing on disk.")
            orig_name = str(entry["orig_name"])
            staged_input = work_dir / orig_name
            shutil.copy2(cached_src, staged_input)
            paired_pcb_in = entry.get("paired_pcb_path")
            local_models_in = entry.get("local_model_files")
            session_id_in = entry.get("session_id")
        elif sample_name:
            sample_path = _safe_sample_path(sample_name)
            orig_name = sample_path.name
            staged_input = work_dir / orig_name
            shutil.copy2(sample_path, staged_input)
        else:
            raise HTTPException(
                status_code=400,
                detail="Provide a file upload, sample_name, or valid report_id.",
            )

        orig_stem = Path(orig_name).stem
        cached_schematic = DOWNLOADS_DIR / f"{report_id}_{orig_name}"
        cached_xlsx = DOWNLOADS_DIR / f"{report_id}_{orig_stem}_thermal_fab_report.xlsx"
        cached_asc = DOWNLOADS_DIR / f"{report_id}_{orig_stem}_synthesized.asc"
        shutil.copy2(staged_input, cached_schematic)

        settings = AuditSettings(
            ambient_temp_c=float(ambient_temp),
            copper_oz=float(copper_oz),
            board_layers=int(board_layers),
        )
        result, circuit, _, _ = run_autonomous_ltspice_audit(
            input_path=staged_input,
            ambient_temp=ambient_temp,
            output_xlsx=cached_xlsx,
            output_asc=cached_asc,
            settings=settings,
            rail_overrides=rail_overrides or None,
            package_overrides=package_overrides or None,
            component_overrides=component_overrides or None,
            paired_pcb_path=paired_pcb_in,
            local_model_files=local_models_in,
            work_dir=work_dir / "sim",
        )

        has_asc = circuit is not None and cached_asc.is_file()
        _REPORT_CACHE[report_id] = {
            "xlsx_path": cached_xlsx,
            "download_name": f"{orig_stem}_thermal_fab_report.xlsx",
            "asc_path": cached_asc if has_asc else None,
            "asc_download_name": f"{orig_stem}_synthesized.asc",
            "schematic_path": cached_schematic,
            "orig_name": orig_name,
            "session_id": session_id_in,
            "paired_pcb_path": paired_pcb_in,
            "local_model_files": local_models_in,
            "synthesized": circuit is not None,
            "rail_overrides": rail_overrides,
            "component_overrides": component_overrides,
            "settings": {
                "ambient_temp_c": float(ambient_temp),
                "copper_oz": float(copper_oz),
                "board_layers": int(board_layers),
            },
        }
        result["report_id"] = report_id
        if session_id_in:
            result["session_id"] = session_id_in
        result["download_url"] = f"/api/download/{report_id}"
        result["download_asc_url"] = f"/api/download-asc/{report_id}" if has_asc else None
        result["input_filename"] = orig_name
        return result
    except HTTPException:
        raise
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


@app.get("/api/download-asc/{report_id}")
def download_synthesized_asc(report_id: str) -> FileResponse:
    """Stream the synthesized valid LTspice Version 4 .asc schematic."""
    entry = _REPORT_CACHE.get(report_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Report ID not found or expired.")
    orig_stem = Path(str(entry.get("orig_name") or "circuit")).stem
    asc_path_raw = entry.get("asc_path")
    asc_path = Path(asc_path_raw) if asc_path_raw else DOWNLOADS_DIR / f"{report_id}_{orig_stem}_synthesized.asc"

    if not asc_path.is_file():
        schematic_path = Path(entry["schematic_path"])
        if not schematic_path.is_file():
            raise HTTPException(status_code=404, detail="Cached schematic source missing on disk.")
        cfg = entry.get("settings") or {}
        synthesize_ltspice_circuit(
            schematic_path,
            rail_overrides=entry.get("rail_overrides"),
            ambient_temp_c=float(cfg.get("ambient_temp_c", 25.0)),
            output_asc_path=asc_path,
        )
        entry["asc_path"] = asc_path
        entry["asc_download_name"] = f"{orig_stem}_synthesized.asc"

    return FileResponse(
        path=str(asc_path),
        filename=entry.get("asc_download_name") or f"{orig_stem}_synthesized.asc",
        media_type="text/plain; charset=utf-8",
    )


@app.get("/api/download/{report_id}")
def download_report(report_id: str) -> FileResponse:
    """Stream the generated .xlsx report with the original schematic filename."""
    entry = _REPORT_CACHE.get(report_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Report ID not found or expired.")
    xlsx_path = Path(entry["xlsx_path"])
    if not xlsx_path.is_file():
        raise HTTPException(status_code=404, detail="Generated Excel workbook missing on disk.")
    return FileResponse(
        path=str(xlsx_path),
        filename=entry["download_name"],
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
