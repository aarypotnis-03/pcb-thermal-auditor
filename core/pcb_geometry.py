"""Full KiCad PCB (.kicad_pcb) Copper Traces, Vias, Zones, and Footprint Pad Extractor.

Parses routed copper segments, arcs, vias, copper pour zones, and global-space
footprint pads alongside Edge.Cuts outline geometry so the web CAD viewport can
render real F.Cu / B.Cu copper traces underneath live thermal overlays.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _build_net_id_map(root: List[Any]) -> Dict[int, str]:
    from core.parsers.kicad_parser import _as_str, _find_children

    net_map: Dict[int, str] = {}
    for net_n in _find_children(root, "net"):
        if len(net_n) >= 3:
            try:
                nid = int(_as_str(net_n[1]))
            except ValueError:
                continue
            name = _as_str(net_n[2]).strip()
            net_map[nid] = name
    return net_map


def _pcb_local_to_world(
    lx: float,
    ly: float,
    fx: float,
    fy: float,
    f_rot_deg: float,
) -> Tuple[float, float]:
    """Rotate footprint-local Y-down coordinates by CCW f_rot_deg into board coordinates."""
    rad = math.radians(f_rot_deg)
    gx = fx + lx * math.cos(rad) + ly * math.sin(rad)
    gy = fy - lx * math.sin(rad) + ly * math.cos(rad)
    return round(gx, 3), round(gy, 3)


def _extract_fp_ref(fp: List[Any]) -> str:
    from core.parsers.kicad_parser import _as_str, _find_children

    for fpt in _find_children(fp, "fp_text"):
        if len(fpt) >= 3 and _as_str(fpt[1]).lower() == "reference":
            val = _as_str(fpt[2]).strip()
            if val:
                return val
    for prop in _find_children(fp, "property"):
        if len(prop) >= 3 and _as_str(prop[1]).lower() == "reference":
            val = _as_str(prop[2]).strip()
            if val:
                return val
    return ""


def _approx_arc_segments(
    sx: float,
    sy: float,
    mx: float,
    my: float,
    ex: float,
    ey: float,
    steps: int = 6,
) -> List[Tuple[float, float, float, float]]:
    """Convert 3-point KiCad PCB arc (start, mid, end) into short polyline segments."""
    d = 2.0 * (sx * (my - ey) + mx * (ey - sy) + ex * (sy - my))
    if abs(d) < 1e-6:
        return [(sx, sy, ex, ey)]
    ux = (
        (sx * sx + sy * sy) * (my - ey)
        + (mx * mx + my * my) * (ey - sy)
        + (ex * ex + ey * ey) * (sy - my)
    ) / d
    uy = (
        (sx * sx + sy * sy) * (ex - mx)
        + (mx * mx + my * my) * (sx - ex)
        + (ex * ex + ey * ey) * (mx - sx)
    ) / d
    r = math.hypot(sx - ux, sy - uy)
    if r < 1e-5:
        return [(sx, sy, ex, ey)]

    a0 = math.atan2(sy - uy, sx - ux)
    am = math.atan2(my - uy, mx - ux)
    a1 = math.atan2(ey - uy, ex - ux)

    def _norm(a: float) -> float:
        while a < 0:
            a += 2.0 * math.pi
        while a >= 2.0 * math.pi:
            a -= 2.0 * math.pi
        return a

    # Choose sweep direction that passes through am
    da_ccw = _norm(a1 - a0)
    dm_ccw = _norm(am - a0)
    if dm_ccw <= da_ccw:
        sweep = da_ccw
    else:
        sweep = da_ccw - 2.0 * math.pi

    pts: List[Tuple[float, float]] = []
    for i in range(steps + 1):
        ang = a0 + sweep * (i / steps)
        pts.append((round(ux + r * math.cos(ang), 3), round(uy + r * math.sin(ang), 3)))
    return [(ax, ay, bx, by) for (ax, ay), (bx, by) in zip(pts, pts[1:])]


def extract_pcb_geometry(
    pcb_path: Path,
    board_outline: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Extract tracks, vias, copper zones, and footprint pads from a .kicad_pcb file."""
    from core.parsers.kicad_parser import _as_str, _find_child, _find_children, _head, parse_sexp
    from core.parsers.kicad_pcb_parser import _extract_pts, _polygon_area_mm2

    resolved = pcb_path.expanduser().resolve()
    text = resolved.read_text(encoding="utf-8", errors="replace")
    nodes = parse_sexp(text)
    root = next((n for n in nodes if _head(n) == "kicad_pcb"), None)
    if root is None:
        raise ValueError(f"Invalid KiCad PCB file (missing kicad_pcb root): {resolved}")

    net_id_map = _build_net_id_map(root)

    def _resolve_net_name(node: List[Any]) -> Tuple[Optional[int], str]:
        nn_name = _find_child(node, "net_name")
        net_n = _find_child(node, "net")
        nid: Optional[int] = None
        name = ""
        if net_n and len(net_n) >= 2:
            try:
                nid = int(_as_str(net_n[1]))
            except ValueError:
                nid = None
            if len(net_n) >= 3:
                name = _as_str(net_n[2]).strip()
        if nn_name and len(nn_name) >= 2 and _as_str(nn_name[1]).strip():
            name = _as_str(nn_name[1]).strip()
        if not name and nid is not None:
            name = net_id_map.get(nid, "")
        return nid, name

    # 1. Copper track segments & arcs
    tracks: List[Dict[str, Any]] = []
    for seg in _find_children(root, "segment"):
        st = _find_child(seg, "start")
        en = _find_child(seg, "end")
        wd = _find_child(seg, "width")
        ly = _find_child(seg, "layer")
        if not st or not en or len(st) < 3 or len(en) < 3:
            continue
        try:
            x1, y1 = float(_as_str(st[1])), float(_as_str(st[2]))
            x2, y2 = float(_as_str(en[1])), float(_as_str(en[2]))
            width = float(_as_str(wd[1])) if (wd and len(wd) >= 2) else 0.25
        except ValueError:
            continue
        layer = _as_str(ly[1]).strip() if (ly and len(ly) >= 2) else "F.Cu"
        nid, net_name = _resolve_net_name(seg)
        tracks.append(
            {
                "x1": round(x1, 3),
                "y1": round(y1, 3),
                "x2": round(x2, 3),
                "y2": round(y2, 3),
                "width": round(width, 3),
                "layer": layer,
                "net": net_name,
                "net_id": nid,
                "voltage": None,
            }
        )

    for arc in _find_children(root, "arc"):
        st = _find_child(arc, "start")
        md = _find_child(arc, "mid")
        en = _find_child(arc, "end")
        wd = _find_child(arc, "width")
        ly = _find_child(arc, "layer")
        if not st or not md or not en or len(st) < 3 or len(md) < 3 or len(en) < 3:
            continue
        try:
            sx, sy = float(_as_str(st[1])), float(_as_str(st[2]))
            mx, my = float(_as_str(md[1])), float(_as_str(md[2]))
            ex, ey = float(_as_str(en[1])), float(_as_str(en[2]))
            width = float(_as_str(wd[1])) if (wd and len(wd) >= 2) else 0.25
        except ValueError:
            continue
        layer = _as_str(ly[1]).strip() if (ly and len(ly) >= 2) else "F.Cu"
        nid, net_name = _resolve_net_name(arc)
        for ax, ay, bx, by in _approx_arc_segments(sx, sy, mx, my, ex, ey):
            tracks.append(
                {
                    "x1": ax,
                    "y1": ay,
                    "x2": bx,
                    "y2": by,
                    "width": round(width, 3),
                    "layer": layer,
                    "net": net_name,
                    "net_id": nid,
                    "voltage": None,
                }
            )

    # 2. Vias
    vias: List[Dict[str, Any]] = []
    for via in _find_children(root, "via"):
        at_n = _find_child(via, "at")
        sz_n = _find_child(via, "size")
        dr_n = _find_child(via, "drill")
        ly_n = _find_child(via, "layers")
        if not at_n or len(at_n) < 3:
            continue
        try:
            vx, vy = float(_as_str(at_n[1])), float(_as_str(at_n[2]))
            vsize = float(_as_str(sz_n[1])) if (sz_n and len(sz_n) >= 2) else 0.6
            vdrill = float(_as_str(dr_n[1])) if (dr_n and len(dr_n) >= 2) else 0.3
        except ValueError:
            continue
        layers = [_as_str(x).strip() for x in (ly_n[1:] if ly_n else [])]
        _, net_name = _resolve_net_name(via)
        vias.append(
            {
                "x": round(vx, 3),
                "y": round(vy, 3),
                "size": round(vsize, 3),
                "drill": round(vdrill, 3),
                "layers": layers or ["F.Cu", "B.Cu"],
                "net": net_name,
                "voltage": None,
            }
        )

    # 3. Copper pour zones (filled polygons preferred over raw outlines)
    zones: List[Dict[str, Any]] = []
    for zn in _find_children(root, "zone"):
        _, net_name = _resolve_net_name(zn)
        ly_n = _find_child(zn, "layer")
        lys_n = _find_child(zn, "layers")
        layer = (
            _as_str(ly_n[1]).strip()
            if (ly_n and len(ly_n) >= 2)
            else (_as_str(lys_n[1]).strip() if (lys_n and len(lys_n) >= 2) else "F.Cu")
        )
        filled = _find_children(zn, "filled_polygon")
        polys = filled if filled else _find_children(zn, "polygon")
        for poly in polys[:24]:
            poly_ly_n = _find_child(poly, "layer")
            poly_layer = _as_str(poly_ly_n[1]).strip() if (poly_ly_n and len(poly_ly_n) >= 2) else layer
            pts = _extract_pts(_find_child(poly, "pts"))
            if len(pts) < 3:
                continue
            area = round(_polygon_area_mm2(pts), 2)
            # Downsample very dense filled polygons while preserving outer contour
            if len(pts) > 120:
                step = max(1, len(pts) // 80)
                pts = pts[::step]
            zones.append(
                {
                    "net": net_name,
                    "layer": poly_layer,
                    "area_mm2": area,
                    "points": [[round(px, 3), round(py, 3)] for px, py in pts],
                    "voltage": None,
                }
            )

    # 4. Footprint pads transformed to world PCB coordinates
    pads: List[Dict[str, Any]] = []
    fp_nodes = _find_children(root, "footprint") + _find_children(root, "module")
    for fp in fp_nodes:
        ref = _extract_fp_ref(fp)
        at_n = _find_child(fp, "at")
        layer_n = _find_child(fp, "layer")
        fp_layer = _as_str(layer_n[1]).strip() if (layer_n and len(layer_n) >= 2) else "F.Cu"
        try:
            fx = float(_as_str(at_n[1])) if (at_n and len(at_n) >= 3) else 0.0
            fy = float(_as_str(at_n[2])) if (at_n and len(at_n) >= 3) else 0.0
            frot = float(_as_str(at_n[3])) if (at_n and len(at_n) >= 4) else 0.0
        except ValueError:
            fx, fy, frot = 0.0, 0.0, 0.0

        for pad in _find_children(fp, "pad"):
            p_num = _as_str(pad[1]) if len(pad) >= 2 else ""
            p_type = _as_str(pad[2]) if len(pad) >= 3 else "smd"
            p_shape = _as_str(pad[3]) if len(pad) >= 4 else "rect"
            pat = _find_child(pad, "at")
            psz = _find_child(pad, "size")
            ply = _find_child(pad, "layers")
            if not pat or len(pat) < 3:
                continue
            try:
                px = float(_as_str(pat[1]))
                py = float(_as_str(pat[2]))
                prot = float(_as_str(pat[3])) if len(pat) >= 4 else frot
                sw = float(_as_str(psz[1])) if (psz and len(psz) >= 3) else 0.8
                sh = float(_as_str(psz[2])) if (psz and len(psz) >= 3) else 0.8
            except ValueError:
                continue
            gx, gy = _pcb_local_to_world(px, py, fx, fy, frot)
            _, net_name = _resolve_net_name(pad)
            layers = [_as_str(x).strip() for x in (ply[1:] if ply else [])]
            if any(x in ("*.Cu", "F.Cu") for x in layers):
                primary_layer = "F.Cu" if (p_type != "thru_hole" and fp_layer == "F.Cu") or "F.Cu" in layers else fp_layer
            elif "B.Cu" in layers:
                primary_layer = "B.Cu"
            else:
                primary_layer = fp_layer
            pads.append(
                {
                    "ref": ref,
                    "number": p_num,
                    "type": p_type,
                    "shape": p_shape,
                    "x_mm": gx,
                    "y_mm": gy,
                    "width_mm": round(sw, 3),
                    "height_mm": round(sh, 3),
                    "rotation_deg": round(prot, 2),
                    "layer": primary_layer,
                    "layers": layers,
                    "net": net_name,
                    "voltage": None,
                }
            )

    return {
        "board_outline": dict(board_outline or {}),
        "tracks": tracks,
        "vias": vias,
        "zones": zones,
        "pads": pads,
    }
