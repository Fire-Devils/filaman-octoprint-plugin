# coding=utf-8
import math

import pytest

from octoprint_filaman.extrusion import ExtrusionCounter, parse_words


def feed(counter, *lines, **kw):
    for line in lines:
        counter.process(line, **kw)
    return counter


def total(counter, tool=0):
    return counter.peek().get(tool, 0.0)


def test_absolute_basic():
    c = feed(ExtrusionCounter(), "G1 X1 E1", "G1 X2 E3.5")
    assert total(c) == pytest.approx(3.5)


def test_absolute_is_delta_based_and_retraction_negative():
    c = feed(ExtrusionCounter(), "G1 E10", "G1 E8", "G1 E10")
    assert total(c) == pytest.approx(10.0)  # +10 -2 +2


def test_relative_mode_m83():
    c = feed(ExtrusionCounter(), "M83", "G1 E1", "G1 E1", "G1 E-0.5")
    assert total(c) == pytest.approx(1.5)


def test_switch_back_to_absolute_uses_accumulated_position():
    c = feed(ExtrusionCounter(), "M83", "G1 E5", "M82", "G1 E7")
    assert total(c) == pytest.approx(7.0)  # relative 5, then absolute 5 -> 7


def test_g92_e0_resets_position_without_extrusion():
    c = feed(ExtrusionCounter(), "G1 E10", "G92 E0", "G1 E2")
    assert total(c) == pytest.approx(12.0)


def test_g92_e_value():
    c = feed(ExtrusionCounter(), "G92 E5", "G1 E6")
    assert total(c) == pytest.approx(1.0)


def test_g92_without_args_resets_e():
    c = feed(ExtrusionCounter(), "G1 E10", "G92", "G1 E1")
    assert total(c) == pytest.approx(11.0)


def test_g92_other_axes_leave_e_alone():
    c = feed(ExtrusionCounter(), "G1 E10", "G92 X0 Y0", "G1 E11")
    assert total(c) == pytest.approx(11.0)


def test_compact_lowercase_and_comments():
    c = feed(ExtrusionCounter(), "G1X1E2", "g1 x1 e3 ; comment E99", "G1 E4 (E50) F300")
    assert total(c) == pytest.approx(4.0)


def test_compact_negative_e_is_not_scientific_notation():
    c = feed(ExtrusionCounter(), "G1E5", "G1X1E-2")  # E-2 means e=-2, X1 stays 1
    # absolute: 5 then -2 -> net -2
    assert total(c) == pytest.approx(-2.0)
    assert parse_words("G1X1E-2") == [("G", 1.0), ("X", 1.0), ("E", -2.0)]


def test_scientific_notation_for_e():
    c = feed(ExtrusionCounter(), "M83", "G1 E1.5e-3", "G1 E2E1")
    assert total(c) == pytest.approx(0.0015 + 20.0)


def test_line_number_and_checksum():
    c = feed(ExtrusionCounter(), "N12 G1 X1 E2*57", "N13 G1 E3 *12")
    assert total(c) == pytest.approx(3.0)


def test_whitespace_between_letter_and_number():
    c = feed(ExtrusionCounter(), "G 1 X 1 E 2.5")
    assert total(c) == pytest.approx(2.5)


def test_arcs_g2_g3_count_e():
    c = feed(ExtrusionCounter(), "G2 X1 Y1 I1 J0 E1", "G3 X0 Y0 I-1 J0 E2")
    assert total(c) == pytest.approx(2.0)


def test_g0_with_e_counts():
    c = feed(ExtrusionCounter(), "G0 X1 E1")
    assert total(c) == pytest.approx(1.0)


def test_nan_inf_ignored_and_position_unchanged():
    c = feed(ExtrusionCounter(), "G1 E1", "G1 E nan", "G1 Einf", "G1 E1e999", "G1 E2")
    assert total(c) == pytest.approx(2.0)
    assert math.isfinite(c.e_pos)


def test_garbage_does_not_raise():
    c = ExtrusionCounter()
    for line in ["", "   ", ";", "G", "G1 E", "G1 E--1", "M221 S", "M200 D", "T", "T-1",
                 "G1 E1e", b"G1 E1\xff", None, "((((", "*", "N", "G1 E1 E", "\x00\x01"]:
        c.process(line)
    assert all(math.isfinite(v) for v in c.peek().values())


def test_huge_move_not_counted_but_position_follows():
    c = feed(ExtrusionCounter(), "M83", "G1 E1e9", "M82", "G92 E0", "G1 E1")
    assert total(c) == pytest.approx(1.0)


def test_count_false_tracks_state_but_adds_nothing():
    c = ExtrusionCounter()
    feed(c, "M83", "G1 E5", count=False)
    assert total(c) == 0.0
    feed(c, "G1 E2")  # still relative mode
    assert total(c) == pytest.approx(2.0)


def test_count_false_keeps_position_in_sync():
    c = ExtrusionCounter()
    feed(c, "G1 E100", count=False)  # e.g. start script prime, absolute
    feed(c, "G1 E101")
    assert total(c) == pytest.approx(1.0)


def test_modal_state_from_non_counted_commands():
    c = ExtrusionCounter()
    c.process("M83", count=False)
    c.process("G92 E0", count=False)
    c.process("G1 E1", count=True)
    assert total(c) == pytest.approx(1.0)


def test_g90_g91_ignored_unless_configured():
    c = feed(ExtrusionCounter(), "M83", "G90", "G1 E1", "G1 E1")
    assert total(c) == pytest.approx(2.0)
    c = feed(ExtrusionCounter(g90_influences_extruder=True), "M83", "G90", "G1 E1", "G1 E1")
    assert total(c) == pytest.approx(1.0)  # G90 made E absolute
    c = feed(ExtrusionCounter(g90_influences_extruder=True), "G91", "G1 E1", "G1 E1")
    assert total(c) == pytest.approx(2.0)


def test_units_inch():
    c = feed(ExtrusionCounter(), "G20", "G1 E1", "G21", "G92 E0", "G1 E1")
    assert total(c) == pytest.approx(25.4 + 1.0)


def test_volumetric_per_tool():
    d = 1.75
    area = math.pi * (d / 2) ** 2
    c = feed(ExtrusionCounter(), "M200 D1.75", "G1 E%f" % area)
    assert total(c) == pytest.approx(1.0, rel=1e-4)
    feed(c, "M200 D0", "G1 E%f" % (area + 5))  # volumetric off: 5 mm linear
    assert total(c) == pytest.approx(1.0 + 5.0, rel=1e-3)


def test_volumetric_off_returns_to_linear():
    c = feed(ExtrusionCounter(), "M83", "M200 D2", "G1 E%f" % math.pi, "M200 D0", "G1 E2")
    assert total(c) == pytest.approx(1.0 + 2.0)


def test_volumetric_is_per_tool():
    c = feed(ExtrusionCounter(), "M83", "T1", "M200 D2", "G1 E%f" % math.pi, "T0", "G1 E3")
    assert total(c, 1) == pytest.approx(1.0)
    assert total(c, 0) == pytest.approx(3.0)


def test_m200_with_t_parameter():
    c = feed(ExtrusionCounter(), "M83", "M200 T1 D2", "T1", "G1 E%f" % math.pi)
    assert total(c, 1) == pytest.approx(1.0)


def test_flow_m221_scales_extrusion():
    c = feed(ExtrusionCounter(), "M83", "M221 S50", "G1 E10", "M221 S100", "G1 E10")
    assert total(c) == pytest.approx(5.0 + 10.0)


def test_flow_per_tool_with_t_param():
    c = feed(ExtrusionCounter(), "M83", "M221 S200 T1", "G1 E1", "T1", "G1 E1")
    assert total(c, 0) == pytest.approx(1.0)
    assert total(c, 1) == pytest.approx(2.0)


def test_flow_negative_or_nan_ignored():
    c = feed(ExtrusionCounter(), "M83", "M221 S-5", "M221 Snan", "G1 E1")
    assert total(c) == pytest.approx(1.0)


def test_tool_change_nets_per_tool_and_shared_e_position():
    c = feed(ExtrusionCounter(), "G1 E10", "T1", "G1 E12", "T0", "G1 E15")
    assert total(c, 0) == pytest.approx(10.0 + 3.0)
    assert total(c, 1) == pytest.approx(2.0)


def test_tool_change_with_other_words_is_not_confused():
    c = feed(ExtrusionCounter(), "M104 T1 S200", "G1 E1")
    assert c.active_tool == 0
    assert total(c, 0) == pytest.approx(1.0)


def test_take_returns_positive_and_clears():
    c = feed(ExtrusionCounter(), "G1 E5")
    assert c.take() == {0: pytest.approx(5.0)}
    assert c.take() == {}
    assert total(c) == 0.0


def test_negative_remainder_carries_until_dropped():
    c = feed(ExtrusionCounter(), "M83", "G1 E-2")
    assert c.take() == {}
    feed(c, "G1 E5")
    assert c.take() == {0: pytest.approx(3.0)}
    feed(c, "G1 E-2")
    c.drop_negative(0)
    feed(c, "G1 E5")
    assert c.take() == {0: pytest.approx(5.0)}


def test_take_selected_tools_only():
    c = feed(ExtrusionCounter(), "M83", "G1 E1", "T1", "G1 E2")
    assert c.take([1]) == {1: pytest.approx(2.0)}
    assert c.peek()[0] == pytest.approx(1.0)


def test_reset_accumulation_keeps_modal_state():
    c = feed(ExtrusionCounter(), "M83", "G1 E5")
    c.reset_accumulation()
    assert c.peek() == {}
    feed(c, "G1 E1")
    assert total(c) == pytest.approx(1.0)  # still relative


def test_restore_adds_back():
    c = ExtrusionCounter()
    c.restore(0, 4.0)
    c.restore(0, float("nan"))
    assert total(c) == 4.0


def test_non_command_fractional_codes_ignored():
    c = feed(ExtrusionCounter(), "G1 E5", "G92.1 E0", "G1 E6")
    assert total(c) == pytest.approx(6.0)


def test_m117_message_does_not_change_state():
    c = feed(ExtrusionCounter(), "M117 G92 E0 M83", "G1 E1", "G1 E2")
    assert total(c) == pytest.approx(2.0)


def test_process_returns_whether_counted():
    c = ExtrusionCounter()
    assert c.process("G1 E1") is True
    assert c.process("G1 X5") is False
    assert c.process("G1 E1", count=True) is False  # no change
