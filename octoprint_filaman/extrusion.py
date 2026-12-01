# coding=utf-8
"""Filament length accounting from sent G-code (pure Python, no OctoPrint imports).

The counter follows the modal state of a Marlin-like firmware (absolute/relative
extruder mode, units, volumetric mode, flow, active tool, E position) from *every*
command it is fed, but only adds extrusion to the per-tool totals when the caller
says the command should be counted (``count=True``).

All lengths are millimetres of filament. Retractions are negative.
"""
from __future__ import absolute_import, division, print_function, unicode_literals

import math
import re
import threading

# A single move longer than this (in mm of filament) is treated as garbage and not
# counted (the E position still follows it). 100 m of filament in one G1 is not real.
MAX_SINGLE_MOVE_MM = 100000.0

_INCH_MM = 25.4

_LINENO_RE = re.compile(r"^\s*N\s*\d+\s*", re.IGNORECASE)
_CHECKSUM_RE = re.compile(r"\*\s*\d*\s*$")
_PAREN_COMMENT_RE = re.compile(r"\([^)]*\)?")
_WORD_RE = re.compile(r"([A-Za-z])[ \t]*([-+]?(?:\d+\.?\d*|\.\d+))")
# Scientific notation is only accepted for the value of the E word itself. For every
# other word "E" starts a new word ("G1X1E-2" is X=1, E=-2, not X=0.01).
_EXPONENT_RE = re.compile(r"[eE][-+]?\d+")


def _finite(value):
    return value is not None and not math.isnan(value) and not math.isinf(value)


def _strip(line):
    """Remove comments, line number and checksum; return stripped text."""
    if not line:
        return ""
    idx = line.find(";")
    if idx >= 0:
        line = line[:idx]
    line = _PAREN_COMMENT_RE.sub(" ", line)
    line = line.strip()
    line = _CHECKSUM_RE.sub("", line)
    line = _LINENO_RE.sub("", line)
    return line.strip()


def parse_words(text):
    """Split a stripped G-code line into a list of ``(LETTER, float|None)`` words.

    Words whose number overflows (``E1e999``) or that are not finite give ``None``.
    """
    words = []
    pos = 0
    n = len(text)
    while pos < n:
        m = _WORD_RE.search(text, pos)
        if not m:
            break
        letter = m.group(1).upper()
        number = m.group(2)
        end = m.end()
        if letter == "E":
            em = _EXPONENT_RE.match(text, end)
            if em:
                number += em.group(0)
                end = em.end()
        try:
            value = float(number)
        except (ValueError, OverflowError):
            value = None
        if value is not None and not _finite(value):
            value = None
        words.append((letter, value))
        pos = end
    return words


class ExtrusionCounter(object):
    """Tracks modal state and accumulates net filament length per tool."""

    def __init__(self, g90_influences_extruder=False):
        self.g90_influences_extruder = bool(g90_influences_extruder)
        self._lock = threading.RLock()
        self._net = {}
        self.reset_modal()

    # ---- state -----------------------------------------------------------

    def reset_modal(self):
        """Reset the modal state to firmware power-on defaults (not the totals)."""
        with self._lock:
            self.e_relative = False
            self.xyz_relative = False
            self.unit_factor = 1.0
            self.e_pos = 0.0  # shared across tools, in mm (or mm^3 in volumetric mode)
            self.active_tool = 0
            self._volumetric = {}  # tool -> filament diameter (mm) when volumetric
            self._flow = {}  # tool -> percent

    def set_g90_influences_extruder(self, flag):
        """Change the G90/G91 behaviour without touching any other state."""
        with self._lock:
            self.g90_influences_extruder = bool(flag)

    def reset_accumulation(self):
        """Forget accumulated lengths, keep modal state."""
        with self._lock:
            self._net = {}

    def peek(self):
        """Copy of the raw net per tool (may contain negative values)."""
        with self._lock:
            return dict(self._net)

    def restore(self, tool, length_mm):
        """Add length back (e.g. after a failed queue write)."""
        if not _finite(length_mm):
            return
        with self._lock:
            self._net[tool] = self._net.get(tool, 0.0) + length_mm

    def take(self, tools=None):
        """Return and clear the positive net per tool.

        Tools with a negative or zero net keep their value (a negative remainder
        carries to the next take unless :meth:`drop_negative` is called).
        """
        out = {}
        with self._lock:
            keys = list(self._net.keys()) if tools is None else [
                t for t in tools if t in self._net
            ]
            for tool in keys:
                value = self._net[tool]
                if value > 0:
                    out[tool] = value
                    self._net[tool] = 0.0
        return out

    def drop_negative(self, tool):
        with self._lock:
            if self._net.get(tool, 0.0) < 0:
                self._net[tool] = 0.0

    # ---- parsing ---------------------------------------------------------

    def process(self, line, count=True):
        """Feed one sent command. Returns True when the counted totals changed."""
        if not line:
            return False
        if not isinstance(line, str):
            try:
                line = line.decode("utf-8", "replace")
            except Exception:
                return False
        text = _strip(line)
        if not text:
            return False
        words = parse_words(text)
        if not words:
            return False
        letter, number = words[0]
        if number is None:
            return False
        code = int(number)
        if float(code) != number:
            return False  # e.g. "G92.1", "M221.5": not a command we model
        with self._lock:
            if letter == "G":
                if code in (0, 1, 2, 3):
                    return self._move(words[1:], count)
                if code == 20:
                    self.unit_factor = _INCH_MM
                elif code == 21:
                    self.unit_factor = 1.0
                elif code == 90:
                    self.xyz_relative = False
                    if self.g90_influences_extruder:
                        self.e_relative = False
                elif code == 91:
                    self.xyz_relative = True
                    if self.g90_influences_extruder:
                        self.e_relative = True
                elif code == 92:
                    self._g92(words[1:])
            elif letter == "M":
                if code == 82:
                    self.e_relative = False
                elif code == 83:
                    self.e_relative = True
                elif code == 200:
                    self._m200(words[1:])
                elif code == 221:
                    self._m221(words[1:])
            elif letter == "T":
                # "T1" selects tool 1. Marlin ignores the tool change for the E position.
                if number >= 0 and float(code) == number:
                    self.active_tool = code
        return False

    # ---- command handlers (lock held) --------------------------------------

    def _factor(self, tool):
        """Return (factor to mm or mm^3, filament area or None)."""
        dia = self._volumetric.get(tool)
        if dia:
            return self.unit_factor ** 3, math.pi * (dia / 2.0) ** 2
        return self.unit_factor, None

    def _move(self, words, count):
        e_value = None
        for letter, value in words:
            if letter == "E":
                e_value = value  # last E word wins; None when not finite
                if value is None:
                    return False
        if e_value is None:
            return False
        tool = self.active_tool
        factor, area = self._factor(tool)
        native = e_value * factor
        if self.e_relative:
            delta = native
        else:
            delta = native - self.e_pos
        new_pos = self.e_pos + delta
        if not _finite(new_pos) or not _finite(delta):
            return False
        self.e_pos = new_pos
        if area:
            delta = delta / area
        delta *= self._flow.get(tool, 100.0) / 100.0
        if not count or not _finite(delta) or delta == 0.0:
            return False
        if abs(delta) > MAX_SINGLE_MOVE_MM:
            return False
        self._net[tool] = self._net.get(tool, 0.0) + delta
        return True

    def _g92(self, words):
        if not words:
            # G92 without arguments: the extruder position is reset to 0.
            self.e_pos = 0.0
            return
        for letter, value in words:
            if letter == "E" and value is not None:
                factor, _area = self._factor(self.active_tool)
                self.e_pos = value * factor

    def _m200(self, words):
        tool = self.active_tool
        diameter = None
        enable = None
        for letter, value in words:
            if value is None:
                continue
            if letter == "T" and value >= 0:
                tool = int(value)
            elif letter == "D":
                diameter = value
            elif letter == "S":
                enable = value != 0
        if diameter is not None:
            if diameter > 0:
                if enable is False:
                    self._volumetric.pop(tool, None)
                else:
                    self._volumetric[tool] = diameter
            else:
                self._volumetric.pop(tool, None)
        elif enable is False:
            self._volumetric.pop(tool, None)

    def _m221(self, words):
        tool = self.active_tool
        percent = None
        for letter, value in words:
            if value is None:
                continue
            if letter == "T" and value >= 0:
                tool = int(value)
            elif letter == "S":
                percent = value
        if percent is not None and percent >= 0:
            self._flow[tool] = percent
