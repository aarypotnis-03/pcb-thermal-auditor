"""KiCad (.kicad_pcb) S-expression layout parser for coordinates, footprints, and copper pours."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from core.models import ComponentCategory, ComponentRecord, ParsedSchematic, SchematicFormat
from core.parsers.common import (
    classify_component,
    extract_package_from_footprint,
    parse_capacitance_and_voltage,
    parse_rail_voltage,
)
from core.parsers.kicad_parser import _as_str, _find_child, _find_children, _head, parse_sexp


@dataclass
class PcbComponentPlacement:
    """Extracted placement, footprint, and copper-pour attachment for one PCB component."""

    reference: str
    value: str
    footprint: str
    package: str
    x_mm: float
    y_mm: float
    rotation_deg: float
    layer: str
    pad_nets: Set[str]
    width_mm: float = 3.2
    height_mm: float = 2.0
    copper_pour_area_mm2: float = 0.0


_DEFAULT_PKG_DIMS_MM: Dict[str, Tuple[float, float]] = {
    "0201": (0.8, 0.5),
    "0402": (1.2, 0.7),
    "0603": (1.8, 1.0),
    "0805": (2.2, 1.4),
    "1206": (3.4, 1.8),
    "1210": (3.4, 2.7),
    "1812": (4.8, 3.4),
    "2010": (5.2, 2.7),
    "2512": (6.5, 3.4),
    "SOT-23": (3.0, 2.5),
    "SOT-223": (6.7, 7.0),
    "TO-252 (DPAK)": (6.8, 10.0),
    "TO-263 (D2PAK)": (10.5, 15.0),
    "TO-220": (10.2, 4.6),
    "SOIC-8": (5.2, 6.2),
    "SMA (DO-214AC)": (5.0, 2.8),
    "SMB (DO-214AA)": (5.4, 3.8),
    "SMC (DO-214AB)": (8.0, 6.0),
}


def _compute_footprint_bbox(fp: List[Any], pkg_name: str) -> Tuple[float, float]:
    """Compute physical footprint (width_mm, height_mm) from Courtyard, Pads, or package fallback."""
    crtyd_xs: List[float] = []
    crtyd_ys: List[float] = []
    for tag in ("fp_rect", "fp_line", "fp_poly"):
        for item in _find_children(fp, tag):
            layer_n = _find_child(item, "layer")
            layer = _as_str(layer_n[1]) if (layer_n and len(layer_n) >= 2) else ""
            if "CrtYd" not in layer and "Fab" not in layer:
                continue
            for pt_tag in ("start", "end"):
                pn = _find_child(item, pt_tag)
                if pn and len(pn) >= 3:
                    try:
                        crtyd_xs.append(float(_as_str(pn[1])))
                        crtyd_ys.append(float(_as_str(pn[2])))
                    except ValueError:
                        pass
            for px, py in _extract_pts(_find_child(item, "pts")):
                crtyd_xs.append(px)
                crtyd_ys.append(py)
    if crtyd_xs and crtyd_ys:
        w = round(max(crtyd_xs) - min(crtyd_xs), 2)
        h = round(max(crtyd_ys) - min(crtyd_ys), 2)
        if w >= 0.4 and h >= 0.4:
            return w, h

    pad_xs: List[float] = []
    pad_ys: List[float] = []
    for pad in _find_children(fp, "pad"):
        at_n = _find_child(pad, "at")
        sz_n = _find_child(pad, "size")
        if at_n and len(at_n) >= 3:
            try:
                px = float(_as_str(at_n[1]))
                py = float(_as_str(at_n[2]))
                pw = float(_as_str(sz_n[1])) if (sz_n and len(sz_n) >= 3) else 0.8
                ph = float(_as_str(sz_n[2])) if (sz_n and len(sz_n) >= 3) else 0.8
                pad_xs.extend([px - pw * 0.5, px + pw * 0.5])
                pad_ys.extend([py - ph * 0.5, py + ph * 0.5])
            except ValueError:
                pass
    if pad_xs and pad_ys:
        w = round(max(1.2, max(pad_xs) - min(pad_xs)), 2)
        h = round(max(1.0, max(pad_ys) - min(pad_ys)), 2)
        return w, h

    for key, (dw, dh) in _DEFAULT_PKG_DIMS_MM.items():
        if key.upper() == (pkg_name or "").upper():
            return dw, dh
    if "QFN" in (pkg_name or "").upper() or "DFN" in (pkg_name or "").upper():
        return 4.5, 4.5
    return 3.4, 2.2


def _polygon_area_mm2(pts: List[Tuple[float, float]]) -> float:
    """Compute planar polygon area using the Shoelace formula."""
    if len(pts) < 3:
        return 0.0
    area = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        area += x1 * y2 - x2 * y1
    return abs(area) * 0.5


def _extract_pts(pts_node: Optional[List[Any]]) -> List[Tuple[float, float]]:
    if not pts_node:
        return []
    coords: List[Tuple[float, float]] = []
    for xy in _find_children(pts_node, "xy"):
        if len(xy) >= 3:
            try:
                coords.append((float(_as_str(xy[1])), float(_as_str(xy[2]))))
            except ValueError:
                continue
    return coords


def _parse_pcb_geometry(
    pcb_path: Path,
) -> Tuple[str, Dict[str, float], List[PcbComponentPlacement], Dict[str, float], Set[str]]:
    """Parse board outline, copper pour areas per net, and footprint placements."""
    resolved = pcb_path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"KiCad PCB file not found: {resolved}")

    text = resolved.read_text(encoding="utf-8", errors="replace")
    nodes = parse_sexp(text)
    root = next((n for n in nodes if _head(n) == "kicad_pcb"), None)
    if root is None:
        raise ValueError(f"Invalid KiCad PCB file (missing kicad_pcb root): {resolved}")

    title = resolved.stem
    tb = _find_child(root, "title_block")
    if tb:
        t_node = _find_child(tb, "title")
        if t_node and len(t_node) >= 2 and _as_str(t_node[1]).strip():
            title = _as_str(t_node[1]).strip()

    # 1. Board outline from Edge.Cuts graphic primitives
    edge_xs: List[float] = []
    edge_ys: List[float] = []
    outline_segments: List[Dict[str, float]] = []
    for g_tag in ("gr_line", "gr_rect", "gr_poly", "gr_arc"):
        for g in _find_children(root, g_tag):
            layer_n = _find_child(g, "layer")
            layer_name = _as_str(layer_n[1]) if (layer_n and len(layer_n) >= 2) else ""
            if layer_name != "Edge.Cuts":
                continue
            start_n = _find_child(g, "start")
            end_n = _find_child(g, "end")
            if start_n and end_n and len(start_n) >= 3 and len(end_n) >= 3:
                try:
                    x1, y1 = float(_as_str(start_n[1])), float(_as_str(start_n[2]))
                    x2, y2 = float(_as_str(end_n[1])), float(_as_str(end_n[2]))
                    if g_tag == "gr_rect":
                        outline_segments.extend(
                            [
                                {"x1": x1, "y1": y1, "x2": x2, "y2": y1},
                                {"x1": x2, "y1": y1, "x2": x2, "y2": y2},
                                {"x1": x2, "y1": y2, "x2": x1, "y2": y2},
                                {"x1": x1, "y1": y2, "x2": x1, "y2": y1},
                            ]
                        )
                    else:
                        outline_segments.append({"x1": x1, "y1": y1, "x2": x2, "y2": y2})
                except ValueError:
                    pass
            for pt_tag in ("start", "end", "mid"):
                pn = _find_child(g, pt_tag)
                if pn and len(pn) >= 3:
                    try:
                        edge_xs.append(float(_as_str(pn[1])))
                        edge_ys.append(float(_as_str(pn[2])))
                    except ValueError:
                        pass
            pts_n = _find_child(g, "pts")
            poly_pts = _extract_pts(pts_n)
            for px, py in poly_pts:
                edge_xs.append(px)
                edge_ys.append(py)
            if len(poly_pts) >= 2:
                for (ax, ay), (bx, by) in zip(poly_pts, poly_pts[1:]):
                    outline_segments.append({"x1": ax, "y1": ay, "x2": bx, "y2": by})
                if g_tag == "gr_poly" and len(poly_pts) >= 3:
                    ax, ay = poly_pts[-1]
                    bx, by = poly_pts[0]
                    outline_segments.append({"x1": ax, "y1": ay, "x2": bx, "y2": by})

    # 2. Copper zone areas per net
    zone_area_by_net: Dict[str, float] = {}
    all_nets: Set[str] = set()
    for net_n in _find_children(root, "net"):
        if len(net_n) >= 3:
            n_name = _as_str(net_n[2]).strip()
            if n_name:
                all_nets.add(n_name)

    for zone in _find_children(root, "zone"):
        nn = _find_child(zone, "net_name")
        net_name = _as_str(nn[1]).strip() if (nn and len(nn) >= 2) else ""
        if not net_name:
            continue
        all_nets.add(net_name)
        filled = _find_children(zone, "filled_polygon")
        polys = filled if filled else _find_children(zone, "polygon")
        total_zone_area = 0.0
        for poly in polys:
            pts = _extract_pts(_find_child(poly, "pts"))
            total_zone_area += _polygon_area_mm2(pts)
        if total_zone_area > 0:
            zone_area_by_net[net_name] = zone_area_by_net.get(net_name, 0.0) + total_zone_area

    # 3. Footprints (KiCad 6-9 'footprint' or KiCad 5 'module')
    placements: List[PcbComponentPlacement] = []
    fp_nodes = _find_children(root, "footprint") + _find_children(root, "module")

    for fp in fp_nodes:
        fp_name = _as_str(fp[1]).strip() if len(fp) >= 2 else ""
        layer_n = _find_child(fp, "layer")
        layer = _as_str(layer_n[1]).strip() if (layer_n and len(layer_n) >= 2) else "F.Cu"
        at_n = _find_child(fp, "at")
        x_mm = float(_as_str(at_n[1])) if (at_n and len(at_n) >= 3) else 0.0
        y_mm = float(_as_str(at_n[2])) if (at_n and len(at_n) >= 3) else 0.0
        rot = float(_as_str(at_n[3])) if (at_n and len(at_n) >= 4) else 0.0

        ref = ""
        val = ""
        # KiCad 8/9 (property "Reference" "U1")
        for prop in _find_children(fp, "property"):
            if len(prop) >= 3:
                pk = _as_str(prop[1]).strip()
                pv = _as_str(prop[2]).strip()
                if pk == "Reference":
                    ref = pv
                elif pk == "Value":
                    val = pv
        # KiCad 5/6/7 (fp_text reference "U1" ...)
        for fpt in _find_children(fp, "fp_text"):
            if len(fpt) >= 3:
                kind = _as_str(fpt[1]).strip().lower()
                txt = _as_str(fpt[2]).strip()
                if kind == "reference" and not ref:
                    ref = txt
                elif kind == "value" and not val:
                    val = txt

        if not ref or ref.startswith("#"):
            continue

        pad_nets: Set[str] = set()
        for pad in _find_children(fp, "pad"):
            net_n = _find_child(pad, "net")
            if net_n and len(net_n) >= 3:
                pnet = _as_str(net_n[2]).strip()
                if pnet:
                    pad_nets.add(pnet)
                    all_nets.add(pnet)

        # Attribute thermal copper pour area connected to component pads
        pour_area = 0.0
        for pnet in pad_nets:
            z_area = zone_area_by_net.get(pnet, 0.0)
            if z_area <= 0:
                continue
            if pnet.upper() in {"GND", "AGND", "DGND", "PGND", "VSS"}:
                # Shared ground plane contributes local thermal spreading cap
                pour_area += min(z_area * 0.15, 250.0)
            else:
                pour_area += z_area

        pkg_name = extract_package_from_footprint(fp_name)
        bbox_w, bbox_h = _compute_footprint_bbox(fp, pkg_name)
        placements.append(
            PcbComponentPlacement(
                reference=ref,
                value=val,
                footprint=fp_name,
                package=pkg_name,
                x_mm=round(x_mm, 3),
                y_mm=round(y_mm, 3),
                rotation_deg=round(rot, 1),
                layer=layer,
                pad_nets=pad_nets,
                width_mm=bbox_w,
                height_mm=bbox_h,
                copper_pour_area_mm2=round(pour_area, 2),
            )
        )

    if edge_xs and edge_ys:
        min_x, max_x = min(edge_xs), max(edge_xs)
        min_y, max_y = min(edge_ys), max(edge_ys)
    elif placements:
        xs = [p.x_mm for p in placements]
        ys = [p.y_mm for p in placements]
        min_x, max_x = min(xs) - 8.0, max(xs) + 8.0
        min_y, max_y = min(ys) - 8.0, max(ys) + 8.0
    else:
        min_x, min_y, max_x, max_y = 0.0, 0.0, 100.0, 80.0

    outline = {
        "min_x": round(min_x, 2),
        "min_y": round(min_y, 2),
        "max_x": round(max_x, 2),
        "max_y": round(max_y, 2),
        "width_mm": round(max(10.0, max_x - min_x), 2),
        "height_mm": round(max(10.0, max_y - min_y), 2),
        "segments": outline_segments,
    }
    return title, outline, placements, zone_area_by_net, all_nets


def parse_kicad_pcb(pcb_path: Path) -> ParsedSchematic:
    """Parse a standalone .kicad_pcb file for static BOM, footprint, and copper-pour thermal audit."""
    resolved = pcb_path.expanduser().resolve()
    title, outline, placements, zone_areas, all_nets = _parse_pcb_geometry(resolved)

    power_rails: Dict[str, float] = {}
    for net_name in all_nets:
        rv = parse_rail_voltage(net_name)
        if rv is not None:
            power_rails[net_name] = rv

    components: List[ComponentRecord] = []
    for p in placements:
        cat = classify_component(p.reference, p.footprint, p.value)
        cap_uf: Optional[float] = None
        cap_vr: Optional[float] = None
        if cat == ComponentCategory.CAPACITOR:
            cap_uf, cap_vr = parse_capacitance_and_voltage(p.value, None, None, p.footprint, p.package)
        components.append(
            ComponentRecord(
                reference=p.reference,
                value=p.value or p.footprint or "?",
                category=cat,
                footprint=p.footprint,
                package=p.package,
                symbol_name=p.footprint,
                power_source="heuristic",
                capacitance_uf=cap_uf,
                voltage_rating_v=cap_vr,
                pcb_x_mm=p.x_mm,
                pcb_y_mm=p.y_mm,
                pcb_rotation_deg=p.rotation_deg,
                pcb_layer=p.layer,
                pcb_width_mm=p.width_mm,
                pcb_height_mm=p.height_mm,
                copper_pour_area_mm2=p.copper_pour_area_mm2,
                properties={"pcb_nets": ", ".join(sorted(p.pad_nets))},
            )
        )

    notes = [
        "Standalone .kicad_pcb audit: extracted footprints, (X, Y) coordinates, and copper pour areas. "
        "Electrical net simulation requires the companion .kicad_sch or SPICE netlist.",
        f"Board outline: {outline['width_mm']:.1f} x {outline['height_mm']:.1f} mm ({len(placements)} footprints).",
    ]
    if zone_areas:
        zone_desc = ", ".join(f"{k}={v:.1f}mm2" for k, v in sorted(zone_areas.items()))
        notes.append(f"Copper zones detected: {zone_desc}.")

    net_lines = [
        f"* Standalone KiCad PCB Layout Extract: {title}",
        f"* Board Dimensions: {outline['width_mm']:.1f} x {outline['height_mm']:.1f} mm",
        "",
    ]
    for c in components:
        net_lines.append(
            f"{c.reference:<8} {c.value:<16} {c.footprint or '<unassigned>':<32} @ ({c.pcb_x_mm:.2f}, {c.pcb_y_mm:.2f}) mm  pour={c.copper_pour_area_mm2:.1f}mm2"
        )

    from core.pcb_geometry import extract_pcb_geometry

    pcb_geo = extract_pcb_geometry(resolved, board_outline=outline)
    return ParsedSchematic(
        source_path=resolved,
        schematic_format=SchematicFormat.KICAD_PCB,
        title=title,
        components=components,
        nets=sorted(all_nets),
        power_rails=power_rails,
        parser_notes=notes,
        netlist_text="\n".join(net_lines),
        execution_log="\n".join(["[kicad_pcb_parser] " + n for n in notes]),
        pcb_board_outline=outline,
        paired_pcb_path=resolved,
        pcb_geometry=pcb_geo,
    )


def enrich_schematic_with_pcb(parsed: ParsedSchematic, pcb_path: Path) -> ParsedSchematic:
    """Pair a .kicad_pcb layout with an already-parsed schematic, merging coordinates & copper pours."""
    resolved = pcb_path.expanduser().resolve()
    _, outline, placements, zone_areas, pcb_nets = _parse_pcb_geometry(resolved)
    by_ref = {p.reference.upper(): p for p in placements}

    matched = 0
    for comp in parsed.components:
        if comp.is_virtual:
            continue
        p = by_ref.get(comp.reference.upper())
        if not p:
            continue
        matched += 1
        comp.pcb_x_mm = p.x_mm
        comp.pcb_y_mm = p.y_mm
        comp.pcb_rotation_deg = p.rotation_deg
        comp.pcb_layer = p.layer
        comp.pcb_width_mm = p.width_mm
        comp.pcb_height_mm = p.height_mm
        comp.copper_pour_area_mm2 = p.copper_pour_area_mm2
        if not comp.footprint and p.footprint:
            comp.footprint = p.footprint
        if not comp.package and p.package:
            comp.package = p.package

    parsed.pcb_board_outline = outline
    parsed.paired_pcb_path = resolved
    from core.pcb_geometry import extract_pcb_geometry
    from core.schematic_geometry import attach_voltages_to_geometry

    parsed.pcb_geometry = extract_pcb_geometry(resolved, board_outline=outline)
    attach_voltages_to_geometry(parsed)
    merged_nets = set(parsed.nets) | pcb_nets
    parsed.nets = sorted(merged_nets)
    parsed.parser_notes.append(
        f"Paired PCB layout '{resolved.name}': matched {matched} component coordinates "
        f"({outline['width_mm']:.1f} x {outline['height_mm']:.1f} mm)."
    )
    if zone_areas:
        parsed.parser_notes.append(
            "PCB copper pours: " + ", ".join(f"{k}={v:.1f}mm2" for k, v in sorted(zone_areas.items()))
        )
    return parsed
