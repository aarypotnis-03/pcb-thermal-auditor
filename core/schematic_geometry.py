"""Full Schematic Wiring, Junction, Label & Symbol Pin Geometry Extractor.

Extracts all graphical and electrical primitives from KiCad (.kicad_sch) and
LTspice (.asc) schematics, traces connected nets via union-find across wire
segments, junctions, and labels, and returns JSON-ready schematic_geometry for
authentic interactive EDA rendering and live net-voltage probing.
"""

from __future__ import annotations

import math
from pathlib import Path
import re
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from core.models import ComponentCategory, ComponentRecord, ParsedSchematic


def _sanitize_net_lookup(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_+.-]", "_", (name or "").strip().lstrip("/"))
    return cleaned.strip("_") or name.strip()


def _parse_xy(node: List[Any]) -> Optional[Tuple[float, float]]:
    from core.parsers.kicad_parser import _as_str

    if len(node) < 3:
        return None
    try:
        return float(_as_str(node[1])), float(_as_str(node[2]))
    except (TypeError, ValueError):
        return None


def _build_union_find() -> Tuple[Any, Any, Dict[Tuple[int, int], Tuple[int, int]]]:
    parent: Dict[Tuple[int, int], Tuple[int, int]] = {}

    def _pt(x: float, y: float) -> Tuple[int, int]:
        return (round(x * 100), round(y * 100))

    def _find(p: Tuple[int, int]) -> Tuple[int, int]:
        parent.setdefault(p, p)
        while parent[p] != p:
            parent[p] = parent[parent[p]]
            p = parent[p]
        return p

    def _union(a: Tuple[int, int], b: Tuple[int, int]) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    return _pt, (_find, _union), parent


def _attach_point_to_segments(
    pt: Tuple[int, int],
    segments: List[Tuple[Tuple[int, int], Tuple[int, int]]],
    find_fn: Any,
    union_fn: Any,
    tol: int = 8,
) -> None:
    """Attach a junction/label/pin point to any wire segment passing within tolerance."""
    px, py = pt
    find_fn(pt)
    for a, b in segments:
        ax, ay = a
        bx, by = b
        if not (min(ax, bx) - tol <= px <= max(ax, bx) + tol and min(ay, by) - tol <= py <= max(ay, by) + tol):
            continue
        dx, dy = bx - ax, by - ay
        if dx == 0 and dy == 0:
            if abs(px - ax) <= tol and abs(py - ay) <= tol:
                union_fn(pt, a)
        else:
            cross = abs((px - ax) * dy - (py - ay) * dx)
            seg_len = math.hypot(dx, dy)
            if seg_len > 0 and cross / seg_len <= tol:
                union_fn(pt, a)


def _kicad_local_to_world(
    px_raw: float,
    py_raw: float,
    sx: float,
    sy: float,
    rot_deg: float,
    mirror_axis: str,
) -> Tuple[float, float]:
    """Transform KiCad symbol-local Y-up point into sheet Y-down world coordinates."""
    px, py = px_raw, py_raw
    if mirror_axis == "x":
        py = -py
    elif mirror_axis == "y":
        px = -px
    rad = math.radians(rot_deg)
    rx = px * math.cos(rad) - py * math.sin(rad)
    ry = px * math.sin(rad) + py * math.cos(rad)
    return round(sx + rx, 3), round(sy - ry, 3)


def extract_kicad_schematic_geometry(
    root: List[Any],
    components: List[ComponentRecord],
) -> Dict[str, Any]:
    """Extract wires, buses, junctions, no-connects, labels, power ports, and pin stubs from KiCad root."""
    from core.parsers.kicad_parser import _as_str, _find_child, _find_children, _head

    # 1. Extract library symbol shapes & pin definitions (coordinate + inward length + name + number)
    lib_pins: Dict[str, List[Dict[str, Any]]] = {}
    lib_bodies: Dict[str, Dict[str, Any]] = {}

    lib_syms_node = _find_child(root, "lib_symbols")
    if lib_syms_node:
        for sym in _find_children(lib_syms_node, "symbol"):
            if len(sym) < 2:
                continue
            lib_id = _as_str(sym[1])
            pins: List[Dict[str, Any]] = []
            body_rects: List[Tuple[float, float, float, float]] = []
            body_polys: List[List[Tuple[float, float]]] = []
            body_circles: List[Tuple[float, float, float]] = []

            def _walk_lib(node: List[Any]) -> None:
                for ch in node[1:]:
                    if not isinstance(ch, list) or not ch:
                        continue
                    h = _head(ch)
                    if h == "pin":
                        at_n = _find_child(ch, "at")
                        len_n = _find_child(ch, "length")
                        name_n = _find_child(ch, "name")
                        num_n = _find_child(ch, "number")
                        if at_n and len(at_n) >= 3:
                            try:
                                px = float(_as_str(at_n[1]))
                                py = float(_as_str(at_n[2]))
                                prot = float(_as_str(at_n[3])) if len(at_n) >= 4 else 0.0
                            except ValueError:
                                continue
                            plen = 2.54
                            if len_n and len(len_n) >= 2:
                                try:
                                    plen = float(_as_str(len_n[1]))
                                except ValueError:
                                    pass
                            pname = _as_str(name_n[1]) if (name_n and len(name_n) >= 2) else "~"
                            pnum = _as_str(num_n[1]) if (num_n and len(num_n) >= 2) else str(len(pins) + 1)
                            prad = math.radians(prot)
                            ix = px + plen * math.cos(prad)
                            iy = py + plen * math.sin(prad)
                            pins.append(
                                {
                                    "number": pnum,
                                    "name": pname,
                                    "px": px,
                                    "py": py,
                                    "ix": ix,
                                    "iy": iy,
                                    "length": plen,
                                    "angle": prot,
                                }
                            )
                    elif h == "rectangle":
                        sn = _find_child(ch, "start")
                        en = _find_child(ch, "end")
                        if sn and en and len(sn) >= 3 and len(en) >= 3:
                            try:
                                body_rects.append(
                                    (
                                        float(_as_str(sn[1])),
                                        float(_as_str(sn[2])),
                                        float(_as_str(en[1])),
                                        float(_as_str(en[2])),
                                    )
                                )
                            except ValueError:
                                pass
                    elif h == "polyline":
                        pts_n = _find_child(ch, "pts")
                        if pts_n:
                            poly = []
                            for xy in _find_children(pts_n, "xy"):
                                parsed_xy = _parse_xy(xy)
                                if parsed_xy is not None:
                                    poly.append(parsed_xy)
                            if len(poly) >= 2:
                                body_polys.append(poly)
                    elif h == "circle":
                        cn = _find_child(ch, "center")
                        rn = _find_child(ch, "radius")
                        if cn and rn and len(cn) >= 3 and len(rn) >= 2:
                            try:
                                body_circles.append(
                                    (float(_as_str(cn[1])), float(_as_str(cn[2])), float(_as_str(rn[1])))
                                )
                            except ValueError:
                                pass
                    elif h == "symbol":
                        _walk_lib(ch)

            _walk_lib(sym)
            lib_pins[lib_id] = pins
            lib_bodies[lib_id] = {
                "rects": body_rects,
                "polys": body_polys,
                "circles": body_circles,
            }

    # 2. Extract wires, buses, graphic polylines, junctions, and no-connects
    _pt, (find_fn, union_fn), _ = _build_union_find()
    raw_wires: List[Dict[str, Any]] = []
    uf_segments: List[Tuple[Tuple[int, int], Tuple[int, int]]] = []

    for w_tag, is_bus in (("wire", False), ("bus", True), ("polyline", False)):
        for node in _find_children(root, w_tag):
            pts_n = _find_child(node, "pts")
            if not pts_n:
                continue
            pts = [p for p in (_parse_xy(xy) for xy in _find_children(pts_n, "xy")) if p is not None]
            for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
                if abs(x1 - x2) < 1e-4 and abs(y1 - y2) < 1e-4:
                    continue
                if w_tag != "polyline":
                    p1, p2 = _pt(x1, y1), _pt(x2, y2)
                    union_fn(p1, p2)
                    uf_segments.append((p1, p2))
                raw_wires.append(
                    {
                        "x1": round(x1, 3),
                        "y1": round(y1, 3),
                        "x2": round(x2, 3),
                        "y2": round(y2, 3),
                        "is_bus": is_bus,
                        "is_graphic": w_tag == "polyline",
                        "net": None,
                        "voltage": None,
                        "_pt1": _pt(x1, y1),
                    }
                )

    junctions: List[Dict[str, Any]] = []
    for jn in _find_children(root, "junction"):
        at_n = _find_child(jn, "at")
        if at_n and len(at_n) >= 3:
            try:
                jx, jy = float(_as_str(at_n[1])), float(_as_str(at_n[2]))
            except ValueError:
                continue
            jpt = _pt(jx, jy)
            _attach_point_to_segments(jpt, uf_segments, find_fn, union_fn)
            junctions.append({"x": round(jx, 3), "y": round(jy, 3), "net": None, "voltage": None, "_pt": jpt})

    no_connects: List[Dict[str, Any]] = []
    for nc in _find_children(root, "no_connect"):
        at_n = _find_child(nc, "at")
        if at_n and len(at_n) >= 3:
            try:
                nx, ny = float(_as_str(at_n[1])), float(_as_str(at_n[2]))
            except ValueError:
                continue
            no_connects.append({"x": round(nx, 3), "y": round(ny, 3)})

    # 3. Extract labels & power ports to name union-find roots
    labels: List[Dict[str, Any]] = []
    root_to_net: Dict[Tuple[int, int], str] = {}

    for l_tag, kind in (("label", "local"), ("global_label", "global"), ("hierarchical_label", "hierarchical")):
        for lbl in _find_children(root, l_tag):
            at_n = _find_child(lbl, "at")
            if len(lbl) < 2 or not at_n or len(at_n) < 3:
                continue
            l_text = _as_str(lbl[1]).strip()
            try:
                lx = float(_as_str(at_n[1]))
                ly = float(_as_str(at_n[2]))
                lrot = float(_as_str(at_n[3])) if len(at_n) >= 4 else 0.0
            except ValueError:
                continue
            lpt = _pt(lx, ly)
            _attach_point_to_segments(lpt, uf_segments, find_fn, union_fn)
            if l_text:
                root_to_net[find_fn(lpt)] = l_text
            labels.append(
                {
                    "text": l_text,
                    "x": round(lx, 3),
                    "y": round(ly, 3),
                    "rotation_deg": lrot,
                    "kind": kind,
                    "net": l_text,
                    "voltage": None,
                    "_pt": lpt,
                }
            )

    comp_by_ref: Dict[str, ComponentRecord] = {c.reference: c for c in components}
    power_ports: List[Dict[str, Any]] = []
    geo_components: List[Dict[str, Any]] = []

    for sym in _find_children(root, "symbol"):
        lib_n = _find_child(sym, "lib_id")
        at_n = _find_child(sym, "at")
        if not lib_n or not at_n or len(at_n) < 3:
            continue
        lib_id = _as_str(lib_n[1])
        try:
            sx = float(_as_str(at_n[1]))
            sy = float(_as_str(at_n[2]))
            rot_deg = float(_as_str(at_n[3])) if len(at_n) >= 4 else 0.0
        except ValueError:
            continue
        mirror_n = _find_child(sym, "mirror")
        mirror_axis = _as_str(mirror_n[1]).lower() if (mirror_n and len(mirror_n) >= 2) else ""

        props = {
            _as_str(p[1]): _as_str(p[2])
            for p in _find_children(sym, "property")
            if len(p) >= 3
        }
        ref = props.get("Reference", "").strip()
        inst_n = _find_child(sym, "instances")
        if inst_n:
            for proj in _find_children(inst_n, "project"):
                for pnode in _find_children(proj, "path"):
                    rn = _find_child(pnode, "reference")
                    if rn and len(rn) >= 2 and _as_str(rn[1]).strip():
                        ref = _as_str(rn[1]).strip()
                        break
        if not ref:
            continue

        val = props.get("Value", "").strip()
        if ref.startswith("#PWR") or ref.startswith("#FLG") or lib_id.lower().startswith("power:"):
            ppt = _pt(sx, sy)
            _attach_point_to_segments(ppt, uf_segments, find_fn, union_fn)
            port_net = val or lib_id.split(":")[-1]
            if port_net and port_net.upper() != "PWR_FLAG":
                root_to_net[find_fn(ppt)] = port_net
            power_ports.append(
                {
                    "reference": ref,
                    "net": port_net,
                    "is_gnd": "GND" in port_net.upper() or port_net == "0",
                    "is_flag": port_net.upper() == "PWR_FLAG",
                    "x": round(sx, 3),
                    "y": round(sy, 3),
                    "rotation_deg": rot_deg,
                    "voltage": 0.0 if "GND" in port_net.upper() else None,
                    "_pt": ppt,
                }
            )
            continue

        comp = comp_by_ref.get(ref)
        if comp is None or comp.is_virtual or comp.dnp or not comp.in_bom:
            continue

        # Transform pins to world sheet coordinates & map connected net
        pin_entries: List[Dict[str, Any]] = []
        for pdef in lib_pins.get(lib_id, []):
            wx, wy = _kicad_local_to_world(pdef["px"], pdef["py"], sx, sy, rot_deg, mirror_axis)
            bx, by = _kicad_local_to_world(pdef["ix"], pdef["iy"], sx, sy, rot_deg, mirror_axis)
            wpt = _pt(wx, wy)
            _attach_point_to_segments(wpt, uf_segments, find_fn, union_fn)
            pin_entries.append(
                {
                    "number": pdef["number"],
                    "name": pdef["name"],
                    "x": wx,
                    "y": wy,
                    "bx": bx,
                    "by": by,
                    "net": None,
                    "voltage": None,
                    "_pt": wpt,
                }
            )

        # Transform symbol body bbox & shapes for ICs/custom symbols
        body_def = lib_bodies.get(lib_id, {})
        body_xs: List[float] = []
        body_ys: List[float] = []
        world_rects: List[Dict[str, float]] = []
        for x1, y1, x2, y2 in body_def.get("rects", []):
            wx1, wy1 = _kicad_local_to_world(x1, y1, sx, sy, rot_deg, mirror_axis)
            wx2, wy2 = _kicad_local_to_world(x2, y2, sx, sy, rot_deg, mirror_axis)
            world_rects.append(
                {
                    "x": round(min(wx1, wx2), 3),
                    "y": round(min(wy1, wy2), 3),
                    "w": round(abs(wx2 - wx1), 3),
                    "h": round(abs(wy2 - wy1), 3),
                }
            )
            body_xs.extend([wx1, wx2])
            body_ys.extend([wy1, wy2])
        world_polys: List[List[List[float]]] = []
        for poly in body_def.get("polys", []):
            wpoly = []
            for lx, ly in poly:
                wx, wy = _kicad_local_to_world(lx, ly, sx, sy, rot_deg, mirror_axis)
                wpoly.append([wx, wy])
                body_xs.append(wx)
                body_ys.append(wy)
            if wpoly:
                world_polys.append(wpoly)
        world_circles: List[Dict[str, float]] = []
        for cx_l, cy_l, r_l in body_def.get("circles", []):
            wcx, wcy = _kicad_local_to_world(cx_l, cy_l, sx, sy, rot_deg, mirror_axis)
            world_circles.append({"x": wcx, "y": wcy, "r": round(r_l, 3)})
            body_xs.extend([wcx - r_l, wcx + r_l])
            body_ys.extend([wcy - r_l, wcy + r_l])

        if not body_xs and pin_entries:
            body_xs = [p["bx"] for p in pin_entries]
            body_ys = [p["by"] for p in pin_entries]
        if body_xs and body_ys:
            bbox = {
                "x1": round(min(body_xs), 3),
                "y1": round(min(body_ys), 3),
                "x2": round(max(body_xs), 3),
                "y2": round(max(body_ys), 3),
            }
        else:
            bbox = {"x1": round(sx - 3.8, 3), "y1": round(sy - 3.8, 3), "x2": round(sx + 3.8, 3), "y2": round(sy + 3.8, 3)}

        geo_components.append(
            {
                "reference": ref,
                "value": comp.value,
                "category": comp.category.value,
                "lib_id": lib_id,
                "package": comp.package,
                "x": round(sx, 3),
                "y": round(sy, 3),
                "rotation_deg": rot_deg,
                "mirror": mirror_axis,
                "bbox": bbox,
                "rects": world_rects,
                "polys": world_polys,
                "circles": world_circles,
                "pins": pin_entries,
            }
        )

    # 4. Final union-find net resolution for every wire, junction, label, and pin
    net_counter = 1

    def _resolve_pt(pt: Tuple[int, int]) -> str:
        nonlocal net_counter
        root_pt = find_fn(pt)
        if root_pt not in root_to_net:
            root_to_net[root_pt] = f"N_{net_counter:03d}"
            net_counter += 1
        return root_to_net[root_pt]

    for w in raw_wires:
        pt = w.pop("_pt1")
        if not w["is_graphic"]:
            w["net"] = _resolve_pt(pt)

    for j in junctions:
        pt = j.pop("_pt")
        j["net"] = _resolve_pt(pt)

    for lb in labels:
        pt = lb.pop("_pt")
        lb["net"] = root_to_net.get(find_fn(pt)) or lb["net"]

    for pp in power_ports:
        pt = pp.pop("_pt")
        if not pp["is_flag"] and not pp["net"]:
            pp["net"] = _resolve_pt(pt)

    for gc in geo_components:
        for pin in gc["pins"]:
            pt = pin.pop("_pt")
            pin["net"] = _resolve_pt(pt)

    return _finalize_bounds(
        {
            "format": "kicad_sch",
            "wires": raw_wires,
            "junctions": junctions,
            "no_connects": no_connects,
            "labels": labels,
            "power_ports": power_ports,
            "components": geo_components,
        }
    )


def extract_ltspice_schematic_geometry(
    text: str,
    components: List[ComponentRecord],
) -> Dict[str, Any]:
    """Extract WIRE segments, FLAG net ports, inferred T-junctions, and SYMBOL coordinates from .asc."""
    _pt, (find_fn, union_fn), _ = _build_union_find()
    raw_wires: List[Dict[str, Any]] = []
    uf_segments: List[Tuple[Tuple[int, int], Tuple[int, int]]] = []
    endpoint_counts: Dict[Tuple[int, int], int] = {}
    root_to_net: Dict[Tuple[int, int], str] = {}
    labels: List[Dict[str, Any]] = []
    power_ports: List[Dict[str, Any]] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        upper = line.upper()
        if upper.startswith("WIRE "):
            parts = line.split()
            if len(parts) >= 5:
                try:
                    x1, y1, x2, y2 = float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4])
                except ValueError:
                    continue
                p1, p2 = _pt(x1, y1), _pt(x2, y2)
                union_fn(p1, p2)
                uf_segments.append((p1, p2))
                endpoint_counts[p1] = endpoint_counts.get(p1, 0) + 1
                endpoint_counts[p2] = endpoint_counts.get(p2, 0) + 1
                raw_wires.append(
                    {
                        "x1": x1,
                        "y1": y1,
                        "x2": x2,
                        "y2": y2,
                        "is_bus": False,
                        "is_graphic": False,
                        "net": None,
                        "voltage": None,
                        "_pt1": p1,
                    }
                )
        elif upper.startswith("FLAG "):
            parts = line.split(None, 3)
            if len(parts) >= 4:
                try:
                    fx, fy = float(parts[1]), float(parts[2])
                except ValueError:
                    continue
                net = "GND" if parts[3].strip() == "0" else parts[3].strip()
                fpt = _pt(fx, fy)
                _attach_point_to_segments(fpt, uf_segments, find_fn, union_fn, tol=200)
                root_to_net[find_fn(fpt)] = net
                is_gnd = net.upper() == "GND"
                if is_gnd:
                    power_ports.append(
                        {
                            "reference": "GND",
                            "net": "GND",
                            "is_gnd": True,
                            "is_flag": False,
                            "x": fx,
                            "y": fy,
                            "rotation_deg": 0.0,
                            "voltage": 0.0,
                            "_pt": fpt,
                        }
                    )
                else:
                    labels.append(
                        {
                            "text": net,
                            "x": fx,
                            "y": fy,
                            "rotation_deg": 0.0,
                            "kind": "flag",
                            "net": net,
                            "voltage": None,
                            "_pt": fpt,
                        }
                    )

    # Detect LTspice implicit solder dots (T-junctions where >=3 wire endpoints meet, or endpoint inside wire)
    junction_pts: Set[Tuple[int, int]] = {pt for pt, cnt in endpoint_counts.items() if cnt >= 3}
    for pt in endpoint_counts:
        px, py = pt
        for a, b in uf_segments:
            if pt == a or pt == b:
                continue
            ax, ay = a
            bx, by = b
            if (ax == bx == px and min(ay, by) < py < max(ay, by)) or (ay == by == py and min(ax, bx) < px < max(ax, bx)):
                junction_pts.add(pt)
                union_fn(pt, a)

    junctions = [
        {"x": round(pt[0] / 100.0, 2), "y": round(pt[1] / 100.0, 2), "net": None, "voltage": None, "_pt": pt}
        for pt in sorted(junction_pts)
    ]

    net_counter = 1

    def _resolve_pt(pt: Tuple[int, int]) -> str:
        nonlocal net_counter
        rpt = find_fn(pt)
        if rpt not in root_to_net:
            root_to_net[rpt] = f"N_{net_counter:03d}"
            net_counter += 1
        return root_to_net[rpt]

    for w in raw_wires:
        w["net"] = _resolve_pt(w.pop("_pt1"))
    for j in junctions:
        j["net"] = _resolve_pt(j.pop("_pt"))
    for lb in labels:
        lb.pop("_pt", None)
    for pp in power_ports:
        pp.pop("_pt", None)

    geo_components: List[Dict[str, Any]] = []
    for c in components:
        if c.sch_x is None or c.sch_y is None:
            continue
        sym_raw = str(c.properties.get("symbol_type") or c.symbol_name or "")
        rot_str = str(c.properties.get("_rot") or "")
        mirror = "y" if rot_str.upper().startswith("M") else ""
        # LTspice standard grid is ~16 units per KiCad 2.54mm step; keep raw coordinates
        half = 26.0
        geo_components.append(
            {
                "reference": c.reference,
                "value": c.value,
                "category": c.category.value,
                "lib_id": sym_raw,
                "package": c.package,
                "x": round(c.sch_x, 2),
                "y": round(c.sch_y, 2),
                "rotation_deg": float(c.sch_rotation_deg or 0.0),
                "mirror": mirror,
                "bbox": {
                    "x1": round(c.sch_x - half, 2),
                    "y1": round(c.sch_y - half, 2),
                    "x2": round(c.sch_x + half, 2),
                    "y2": round(c.sch_y + half, 2),
                },
                "rects": [],
                "polys": [],
                "circles": [],
                "pins": [],
            }
        )

    return _finalize_bounds(
        {
            "format": "ltspice_asc",
            "wires": raw_wires,
            "junctions": junctions,
            "no_connects": [],
            "labels": labels,
            "power_ports": power_ports,
            "components": geo_components,
        }
    )


def _finalize_bounds(geo: Dict[str, Any]) -> Dict[str, Any]:
    xs: List[float] = []
    ys: List[float] = []
    for w in geo.get("wires", []):
        xs.extend([w["x1"], w["x2"]])
        ys.extend([w["y1"], w["y2"]])
    for lb in geo.get("labels", []):
        xs.append(lb["x"])
        ys.append(lb["y"])
    for pp in geo.get("power_ports", []):
        xs.append(pp["x"])
        ys.append(pp["y"])
    for c in geo.get("components", []):
        bb = c.get("bbox") or {}
        if "x1" in bb:
            xs.extend([bb["x1"], bb["x2"]])
            ys.extend([bb["y1"], bb["y2"]])
        else:
            xs.append(c["x"])
            ys.append(c["y"])
    if xs and ys:
        geo["bounds"] = {
            "min_x": round(min(xs), 3),
            "max_x": round(max(xs), 3),
            "min_y": round(min(ys), 3),
            "max_y": round(max(ys), 3),
            "width": round(max(1.0, max(xs) - min(xs)), 3),
            "height": round(max(1.0, max(ys) - min(ys)), 3),
        }
    else:
        geo["bounds"] = {"min_x": 0.0, "max_x": 100.0, "min_y": 0.0, "max_y": 100.0, "width": 100.0, "height": 100.0}
    return geo


def _lookup_net_voltage(
    net_name: Optional[str],
    voltage_map: Mapping[str, float],
    sanitized_map: Mapping[str, float],
) -> Optional[float]:
    if not net_name:
        return None
    raw = net_name.strip()
    if raw.upper() in {"GND", "0", "PGND", "AGND", "DGND", "VSS"}:
        return 0.0
    if raw in voltage_map:
        return round(float(voltage_map[raw]), 4)
    stripped = raw.lstrip("/")
    if stripped in voltage_map:
        return round(float(voltage_map[stripped]), 4)
    s_key = _sanitize_net_lookup(raw)
    if s_key in sanitized_map:
        return round(float(sanitized_map[s_key]), 4)
    return None


def attach_voltages_to_geometry(
    parsed: ParsedSchematic,
    node_voltages: Optional[Mapping[str, float]] = None,
    pin_voltages: Optional[Mapping[Tuple[str, str], Tuple[str, float]]] = None,
) -> None:
    """Attach solved DC node voltages (and power-rail fallback) onto schematic_geometry & pcb_geometry."""
    combined_v: Dict[str, float] = {}
    for k, v in (parsed.power_rails or {}).items():
        combined_v[k] = float(v)
    if node_voltages:
        for k, v in node_voltages.items():
            combined_v[k] = float(v)

    s_geo = parsed.schematic_geometry
    unnamed_override_v: Dict[str, float] = {}
    if isinstance(s_geo, dict) and pin_voltages:
        for comp in s_geo.get("components", []):
            ref = comp.get("reference", "")
            for pin in comp.get("pins", []):
                pnum = str(pin.get("number", ""))
                pv = pin_voltages.get((ref, pnum))
                net_local = str(pin.get("net") or "")
                if pv is not None and net_local:
                    if re.match(r"^N_\d+$", net_local):
                        unnamed_override_v[net_local] = float(pv[1])
                    elif net_local not in combined_v:
                        combined_v[net_local] = float(pv[1])

    sanitized_v: Dict[str, float] = {_sanitize_net_lookup(k): v for k, v in combined_v.items()}

    def _get_v(net_n: Optional[str]) -> Optional[float]:
        if net_n and net_n in unnamed_override_v:
            return round(unnamed_override_v[net_n], 4)
        return _lookup_net_voltage(net_n, combined_v, sanitized_v)

    if isinstance(s_geo, dict):
        for w in s_geo.get("wires", []):
            w["voltage"] = _get_v(w.get("net"))
        for j in s_geo.get("junctions", []):
            j["voltage"] = _get_v(j.get("net"))
        for lb in s_geo.get("labels", []):
            lb["voltage"] = _get_v(lb.get("net") or lb.get("text"))
        for pp in s_geo.get("power_ports", []):
            pp["voltage"] = _get_v(pp.get("net"))
        for comp in s_geo.get("components", []):
            for pin in comp.get("pins", []):
                pin["voltage"] = _get_v(pin.get("net"))

    p_geo = parsed.pcb_geometry
    if isinstance(p_geo, dict):
        for tr in p_geo.get("tracks", []):
            tr["voltage"] = _lookup_net_voltage(tr.get("net"), combined_v, sanitized_v)
        for via in p_geo.get("vias", []):
            via["voltage"] = _lookup_net_voltage(via.get("net"), combined_v, sanitized_v)
        for zn in p_geo.get("zones", []):
            zn["voltage"] = _lookup_net_voltage(zn.get("net"), combined_v, sanitized_v)
        for pad in p_geo.get("pads", []):
            pad["voltage"] = _lookup_net_voltage(pad.get("net"), combined_v, sanitized_v)
