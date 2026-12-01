# coding=utf-8
"""Helpers around FilaMan spool records: slim representation and length->weight."""
from __future__ import absolute_import, division, print_function, unicode_literals

import math
import re

DEFAULT_DIAMETER_MM = 1.75
DEFAULT_DENSITY = 1.24

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")


def num(value):
    """Finite float or None (bool and strings are rejected)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    if math.isnan(value) or math.isinf(value):
        return None
    return value


def pos_num(value):
    value = num(value)
    return value if value is not None and value > 0 else None


def _text(value, limit=200):
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    return value[:limit]


def hex_color(value):
    if not isinstance(value, str):
        return None
    m = _HEX_RE.match(value.strip())
    return "#" + m.group(1).lower() if m else None


def diameter_and_density(spool):
    """Diameter (mm) and density (g/cm3) of a raw spool, with fallbacks."""
    filament = spool.get("filament") if isinstance(spool, dict) else None
    filament = filament if isinstance(filament, dict) else {}
    return (
        pos_num(filament.get("diameter_mm")) or DEFAULT_DIAMETER_MM,
        pos_num(filament.get("density_g_cm3")) or DEFAULT_DENSITY,
    )


def length_to_weight_g(length_mm, diameter_mm=DEFAULT_DIAMETER_MM, density=DEFAULT_DENSITY):
    """Weight in grams of ``length_mm`` of filament."""
    volume_cm3 = math.pi * (diameter_mm / 2.0) ** 2 * length_mm / 1000.0
    return volume_cm3 * density


def slim_spool(raw):
    """Reduce a FilaMan spool record to the slim form of the plugin API.

    Returns None when ``raw`` is not a usable spool. Texts are length-limited but
    not escaped: the frontend must treat them as untrusted.
    """
    if not isinstance(raw, dict):
        return None
    spool_id = raw.get("id")
    if isinstance(spool_id, bool) or not isinstance(spool_id, int):
        return None
    filament = raw.get("filament")
    filament = filament if isinstance(filament, dict) else {}
    manufacturer = filament.get("manufacturer")
    manufacturer = manufacturer.get("name") if isinstance(manufacturer, dict) else None

    colors = []
    color_name = _text(filament.get("manufacturer_color_name"))
    raw_colors = filament.get("colors")
    entries = [c for c in raw_colors if isinstance(c, dict)] if isinstance(raw_colors, list) else []

    def _pos(c):
        p = num(c.get("position"))
        return p if p is not None else 0.0

    for entry in sorted(entries, key=_pos):
        color = entry.get("color")
        color = color if isinstance(color, dict) else {}
        hexv = hex_color(color.get("hex_code"))
        if hexv:
            colors.append(hexv)
        if not color_name:
            color_name = _text(entry.get("display_name_override")) or _text(color.get("name"))

    location_id = raw.get("location_id")
    if isinstance(location_id, bool) or not isinstance(location_id, int):
        location_id = None
    diameter, density = diameter_and_density(raw)
    return {
        "id": spool_id,
        "name": _text(filament.get("designation")),
        "manufacturer": _text(manufacturer),
        "material": _text(filament.get("material_type")),
        "subgroup": _text(filament.get("material_subgroup")),
        "color_name": color_name or None,
        "colors": colors,
        "remaining_g": num(raw.get("remaining_weight_g")),
        "initial_g": num(raw.get("initial_total_weight_g")),
        "low_threshold_g": num(raw.get("low_weight_threshold_g")),
        "location_id": location_id,
        "lot_number": _text(raw.get("lot_number")),
        "diameter_mm": diameter,
        "density_g_cm3": density,
    }
