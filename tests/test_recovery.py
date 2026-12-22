import httpx
import pytest
from pathlib import Path

from quinde_u1_mcp import recovery
from quinde_u1_mcp.moonraker import Printer
from quinde_u1_mcp.slicer import breakdown_gcode

# Excerpt of a real U1 klippy.log after a power loss whose restore failed.
LOG = """10-24 11:53:09.151:Power loss env is valid
10-24 11:53:16.555:current_line: 681228
10-24 11:53:16.556:cur_file_pos: 18524374
10-24 11:53:16.556:last_file_pos: 18524371
10-24 11:53:16.556:extruder_id: T1
10-24 11:53:16.566:power_loss start print, filename:/home/lava/printer_data/gcodes/figura_PLA_6h22m.gcode
10-24 11:56:48.594:Failed to restore pl_print, error: {"coded": "0002-0523-   3-0042", "oneshot": 0, "msg":"Extruder extruder3 malfunction after parking, extruder3 failed to return to park position. state: ACTIVATE [FTT]", "action"
10-24 11:56:48.689:Failed to restore pl_print, Extruder extruder3 malfunction after parking, extruder3 failed to return to park position. state: ACTIVATE [FTT]
"""


def _orca_gcode(path):
    """Three-layer job: header, start, layer 1 (T3), layer 2 with a tool change and a tower that starts on
    the bed, layer 3. Layer heights 0.25 / 0.41 / 0.57."""
    text = "\n".join([
        "; HEADER",
        "; estimated printing time (normal mode) = 1h 0m 0s",
        "; filament used [g] = 0.00, 1.00, 0.00, 3.00",
        "; total filament used [g] = 4.00",
        "; total layer number: 3",
        "; EXECUTABLE_BLOCK_START",
        "M73 P0 R60",
        "SET_PRINT_STATS_INFO TOTAL_LAYER=3 CURRENT_LAYER=0",
        "M106 S0",
        "T3",
        "M83",
        "G1 Z.25 F30000",
        ";LAYER_CHANGE", ";Z:0.25", ";HEIGHT:0.25",
        "SET_PRINT_STATS_INFO TOTAL_LAYER=3 CURRENT_LAYER=1",
        "EXCLUDE_OBJECT_START NAME=part",
        "G1 X10 Y10 E400",
        "M106 S255",
        "M106 P2 S178",
        "SET_VELOCITY_LIMIT ACCEL=10000 ACCEL_TO_DECEL=5000",
        "M104 S215 T3",
        "M73 P30 R40",
        ";LAYER_CHANGE", ";Z:0.41", ";HEIGHT:0.16",
        "G1 E-1.2 F1800",
        "EXCLUDE_OBJECT_END NAME=part",
        ";AFTER_LAYER_CHANGE",
        "SET_PRINT_STATS_INFO TOTAL_LAYER=3 CURRENT_LAYER=2",
        "G1 X20 Y20 Z.25 F30000",  # travel ramp starting at the previous layer
        "G1 Z.41",
        "EXCLUDE_OBJECT_START NAME=part",
        "G1 X21 Y20 E400",
        "M106 S200",
        "G91", "G1 Z1.5", "G90",
        "T1",
        "G1 X80 Y75", "G1 Z.16",  # prime tower: starts on the bed, far below the model layer
        ";TYPE:Prime tower",
        "; CP TOOLCHANGE START",
        "G1 X81 Y75 E.5",
        "G1 Z.81",
        ";TYPE:Outer wall",
        "M73 P60 R20",
        ";LAYER_CHANGE", ";Z:0.57", ";HEIGHT:0.16",
        "SET_PRINT_STATS_INFO TOTAL_LAYER=3 CURRENT_LAYER=3",
        "G1 X22 Y20 Z.57 E400",
        "G1 X80 Y75 Z.32",
        ";TYPE:Prime tower",
        "G1 X81 Y75 E.5",
        "M73 P100 R0",
        "",
    ])
    path.write_bytes(text.encode("utf-8"))  # exact bytes: offsets must not shift with \r\n on Windows
    return path


def test_parse_power_loss_reads_position_file_and_failure():
    pl = recovery.parse_power_loss(LOG)
    assert pl["archivo"] == "figura_PLA_6h22m.gcode" and pl["linea"] == 681228
    assert pl["byte"] == 18524371 and pl["herramienta"] == "T1"
    assert "failed to return to park position" in pl["fallo"] and "0002-0523" in pl["fallo"]


EXIT_LOG = """10-24 06:59:43.637:extruder3 -> extruder1
10-24 06:59:50.206:Extruder extruder3 malfunction after parking, extruder3 failed to return to park position. state: ACTIVATE [FTT]
10-24 06:59:50.207:exit_print: lines=681228, current_line_gcode=M400, file_position=18524371
10-24 06:59:50.207:Pausing...
10-24 06:59:50.239:Raising exception: id:523 index:3 code:42 oneshot:0 level:2 is_persistent:0, message: Extruder extruder3 malfunction after parking, extruder3 failed to return to park position. state: ACTIVATE [FTT]
10-24 06:59:50.650:Exiting SD card print, lines=681228, current_line_gcode=M400, file_position=18524371
10-24 06:59:50.650:file: /home/lava/printer_data/gcodes/figura_PLA_6h22m.gcode
"""


def test_parse_print_exit_reads_stop_position_and_reason():
    ex = recovery.parse_print_exit(EXIT_LOG)
    assert ex["archivo"] == "figura_PLA_6h22m.gcode" and ex["linea"] == 681228 and ex["byte"] == 18524371
    assert "failed to return to park position" in ex["fallo"] and "523-3-42" in ex["fallo"]
    assert ex["hora_utc"] == "10-24 06:59:50.650" and ex["evento"] == "impresion_detenida"
    assert recovery.parse_print_exit("10-24 nothing\n") is None


FINISHED_LOG = """12-22 18:51:55.189:Finished SD card print, file: /home/lava/printer_data/gcodes/Barra1.gcode
12-22 18:51:55.190:Exiting SD card print, lines=0, current_line_gcode=, file_position=682464
12-22 18:51:55.190:[print_task_config] reset print info
"""


def test_parse_print_exit_marks_a_finished_print():
    ex = recovery.parse_print_exit(FINISHED_LOG)
    assert ex["evento"] == "impresion_terminada" and ex["archivo"] == "Barra1.gcode" and ex["byte"] == 682464


def test_parse_print_exit_picks_the_requested_file():
    log = EXIT_LOG + FINISHED_LOG
    assert recovery.parse_print_exit(log)["archivo"] == "Barra1.gcode"
    ex = recovery.parse_print_exit(log, archivo="figura_pla_6h22m.gcode")
    assert ex["archivo"] == "figura_PLA_6h22m.gcode" and ex["evento"] == "impresion_detenida" and ex["byte"] == 18524371
    assert recovery.parse_print_exit(log, archivo="figura_PLA_6h22m")["archivo"] == "figura_PLA_6h22m.gcode"
    assert recovery.parse_print_exit(log, archivo="otro.gcode") is None


def test_parse_power_loss_returns_none_without_event():
    assert recovery.parse_power_loss("10-24 12:00:00.000:Stats 1.0: gcodein=0\n") is None


def test_locate_offset(tmp_path):
    g = _orca_gcode(tmp_path / "j.gcode")
    data = g.read_bytes()
    off = data.index(b"T1\n")
    loc = recovery.locate_offset(g, off)
    assert loc["capa"] == 2 and loc["capas_totales"] == 3 and loc["z"] == 0.41
    assert loc["herramienta_activa"] == "T3" and loc["linea_texto"] == "T1"


def test_breakdown_until_byte_counts_only_printed_part(tmp_path):
    g = _orca_gcode(tmp_path / "j.gcode")
    off = g.read_bytes().index(b";LAYER_CHANGE\n;Z:0.41")
    assert breakdown_gcode(g, until_byte=off)["gramos_total"] < breakdown_gcode(g)["gramos_total"]


def test_top_part_lowers_model_keeps_tower_and_softens_first_layer(tmp_path):
    g = _orca_gcode(tmp_path / "j.gcode")
    out = tmp_path / "top.gcode"
    res = recovery.top_part(g, out, 2)
    text = out.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert res["capas"] == 2 and res["desplazamiento_mm"] == 0.25 and res["z_minima"] >= 0.16
    assert ";Z:0.16" in lines and ";Z:0.32" in lines
    assert "G1 X20 Y20 Z0.16 F30000" in lines  # ramp from the previous layer clamped to the layer height
    assert "G1 Z.16" in lines and "G1 X80 Y75 Z.32" in lines  # tower heights untouched
    assert "G1 Z1.5" in lines  # relative hop untouched
    assert "G1 X10 Y10 E400" not in lines  # skipped layer
    first = lines[lines.index(";Z:0.16"):lines.index("; quinde-u1-mcp: restore normal settings after the new first layer")]
    assert "M220 S50" in first and "SET_VELOCITY_LIMIT ACCEL=500 ACCEL_TO_DECEL=250" in first
    assert not any(l.startswith("M106") for l in first)  # fans held off on the new first layer
    assert not any(l.startswith("EXCLUDE_OBJECT_END") for l in first[:first.index("G1 X20 Y20 Z0.16 F30000")])
    restore = lines[lines.index(";Z:0.32") - 8:lines.index(";Z:0.32")]
    assert "M220 S100" in restore and "M106 S200" in restore and "M104 S215 T3" in restore
    assert "SET_PRINT_STATS_INFO TOTAL_LAYER=2 CURRENT_LAYER=1" in lines
    assert "M73 P0 R40" in lines and "M73 P43 R20" in lines and "M73 P100 R0" in lines
    assert "; total layer number: 2" in lines and "; estimated printing time (normal mode) = 0h 40m 0s" in lines


def _tower_gcode(path, tower, extra=None):
    """Six 0.2 mm layers with the prime tower printed at ``tower[layer]``: below the model when
    ``wipe_tower_no_sparse_layers`` skipped layers. Each visit has a travel hop, like real Orca files."""
    out = ["; max_z_height: 1.20", "; total layer number: 6", "M73 P0 R60", "M83", "G90", "G1 Z.2 F30000"]
    for n in range(1, 7):
        z = round(0.2 * n, 2)
        out += [";LAYER_CHANGE", f";Z:{z}", ";HEIGHT:0.2", f"G1 X10 Y10 Z{z + 0.4:.2f}", f"G1 Z{z}",
                ";TYPE:Outer wall", "G1 X20 Y10 E1"]
        if n in tower:
            t = tower[n]
            out += [f"G1 X80 Y75 Z{z + 0.4:.2f}", f"G1 Z{z}", f"G1 Z{t}", ";HEIGHT:0.2", ";TYPE:Prime tower",
                    "M220 B", "M220 S100", "G1 X90 Y75 E1", f"G1 X80 Y75 Z{t + 0.4:.2f}", "G91", "G1 Z1.5", "G90",
                    f"G1 Z{t}", ";TYPE:Prime tower", "G1 X90 Y76 E1", "M220 R", f"G1 Z{z}"]
        out += (extra or {}).get(n, [])
    path.write_bytes("\n".join(out + [""]).encode("utf-8"))
    return path


def _extruded(path):
    """[(layer, "tower"/"model", z)] of every XY extrusion, following G90/G91."""
    layer, kind, z, absolute, out = 0, "model", None, True, []
    for l in path.read_text(encoding="utf-8").splitlines():
        if l.startswith(";LAYER_CHANGE"):
            layer += 1
        elif l.startswith(";TYPE:"):
            kind = "tower" if l == ";TYPE:Prime tower" else "model"
        elif l in ("G90", "G91"):
            absolute = l == "G90"
        elif l.startswith("G1 "):
            words = {w[0]: float(w[1:]) for w in l.split(";")[0].split()[1:]}
            if "Z" in words:
                z = words["Z"] if absolute else z + words["Z"]
            if layer and words.get("E", 0) > 0 and "X" in words:
                out.append((layer, kind, round(z, 3)))
    return out


def _heights(path, kind):
    return sorted({(layer, z) for layer, k, z in _extruded(path) if k == kind})


@pytest.mark.parametrize("tower, expected", [
    # far below the model (Charmeleon: it was extruded in mid-air)
    ({1: 0.2, 4: 0.4, 5: 0.6, 6: 0.8}, [(1, 0.2), (2, 0.4), (3, 0.6)]),
    # one layer below: it was lowered as if it were the model, so two layers came out at the same height
    ({1: 0.2, 2: 0.4, 4: 0.6, 5: 0.8, 6: 1.0}, [(1, 0.2), (2, 0.4), (3, 0.6)]),
    # level with the model, as before
    ({n: round(0.2 * n, 2) for n in range(1, 7)}, [(1, 0.2), (2, 0.4), (3, 0.6)]),
    # starts on the bed after the cut (a real part), as before
    ({4: 0.2, 5: 0.4, 6: 0.6}, [(1, 0.2), (2, 0.4), (3, 0.6)]),
])
def test_top_part_prints_the_tower_from_the_bed(tmp_path, tower, expected):
    g, out = _tower_gcode(tmp_path / "j.gcode", tower), tmp_path / "top.gcode"
    recovery.top_part(g, out, 4)
    assert _heights(out, "tower") == expected
    assert _heights(out, "model") == [(1, 0.2), (2, 0.4), (3, 0.6)]


def test_top_part_moves_the_hops_of_a_lowered_tower_with_it_and_reports_it(tmp_path):
    g, out = _tower_gcode(tmp_path / "j.gcode", {1: 0.2, 4: 0.4, 5: 0.6, 6: 0.8}), tmp_path / "top.gcode"
    res = recovery.top_part(g, out, 4)
    lines = out.read_text(encoding="utf-8").splitlines()
    visit = lines[lines.index(";TYPE:Prime tower"):]
    assert "G1 X80 Y75 Z0.6" in visit[:20]  # hop: tower layer (0.2) + 0.4
    assert "G1 Z1.5" in visit  # relative hop untouched
    assert res["desplazamiento_torre_mm"] == 0.2
    assert any("torre" in a and "falda" in a for a in res["avisos"])


@pytest.mark.parametrize("tower, first_layer", [
    ({n: round(0.2 * n, 2) for n in range(1, 7)}, 1),
    ({1: 0.2, 2: 0.4, 3: 0.6, 5: 0.8, 6: 1.0}, 2),  # same shift as the model, but it starts one layer later
])
def test_top_part_warns_that_a_tower_lowered_with_the_model_has_no_brim(tmp_path, tower, first_layer):
    g, out = _tower_gcode(tmp_path / "j.gcode", tower), tmp_path / "top.gcode"
    res = recovery.top_part(g, out, 4)
    assert res["desplazamiento_torre_mm"] == res["desplazamiento_mm"] == 0.6
    assert any("falda" in a for a in res["avisos"])
    assert _heights(out, "tower")[0] == (first_layer, 0.2)
    slow = "; quinde-u1-mcp: first tower layer on the bed, gentle for adhesion" in out.read_text(encoding="utf-8")
    assert slow == (first_layer > 1)


def test_top_part_does_not_report_a_tower_that_already_starts_on_the_bed(tmp_path):
    g = _tower_gcode(tmp_path / "j.gcode", {4: 0.2, 5: 0.4, 6: 0.6})
    res = recovery.top_part(g, tmp_path / "top.gcode", 4)
    assert "desplazamiento_torre_mm" not in res and "avisos" not in res


def test_top_part_slows_down_a_lowered_tower_that_starts_after_the_first_layer(tmp_path):
    g, out = _tower_gcode(tmp_path / "j.gcode", {1: 0.2, 5: 0.4, 6: 0.6}), tmp_path / "top.gcode"
    recovery.top_part(g, out, 4, velocidad_pct=80)
    assert _heights(out, "tower") == [(2, 0.2), (3, 0.4)]
    lines = out.read_text(encoding="utf-8").splitlines()
    layers = [i for i, l in enumerate(lines) if l.startswith(";LAYER_CHANGE")]
    speed, at = None, {}
    for i, l in enumerate(lines):
        if l.startswith("M220 S"):
            speed = int(l[6:])
        elif l.startswith("G1 X90"):
            at.setdefault(sum(i > n for n in layers), set()).add(speed)
    assert at[2] == {50}  # also inside the tool change, which sets M220 S100
    before_third = [l for l in lines[layers[1]:layers[2]] if l.startswith("M220 S")]
    assert before_third[-1] == "M220 S80"  # normal speed again from the next layer


@pytest.mark.parametrize("tower, extra", [
    ({}, {5: ["G1 Z.2", "G1 X80 Y75 E1"]}),  # low extrusion that is not labelled as the tower
    ({4: 0.4, 5: 0.8, 6: 1.0}, {}),  # a missing tower layer leaves a gap
    ({1: 0.2, 5: 1.0, 6: 1.2}, {}),  # first tower layer higher than the model at the cut: no safe shift
])
def test_top_part_writes_nothing_when_the_tower_cannot_be_placed_safely(tmp_path, tower, extra):
    g, out = _tower_gcode(tmp_path / "j.gcode", tower, extra), tmp_path / "top.gcode"
    with pytest.raises(ValueError, match="torre"):
        recovery.top_part(g, out, 4)
    assert not out.exists()


def _speeds(path):
    """([(layer, "tower"/"model", M220 %)] of every XY extrusion, final M220 %), following M220 B/R."""
    layer, kind, speed, saved, out = 0, "model", 100, 100, []
    for l in path.read_text(encoding="utf-8").splitlines():
        if l.startswith(";LAYER_CHANGE"):
            layer += 1
        elif l.startswith(";TYPE:"):
            kind = "tower" if l == ";TYPE:Prime tower" else "model"
        elif l == "M220 B":
            saved = speed
        elif l == "M220 R":
            speed = saved
        elif l.startswith("M220 S"):
            speed = int(l[6:])
        elif layer and l.startswith("G1 X") and " E" in l:
            out.append((layer, kind, speed))
    return out, speed


def test_top_part_slow_tower_layer_never_exceeds_the_requested_speed(tmp_path):
    g, out = _tower_gcode(tmp_path / "j.gcode", {1: 0.2, 5: 0.4, 6: 0.6}), tmp_path / "top.gcode"
    recovery.top_part(g, out, 4, velocidad_pct=30)
    moves, final = _speeds(out)
    assert {s for layer, _, s in moves if layer == 2} == {30} and final == 30


def test_top_part_slow_tower_layer_respects_the_flow_limit(tmp_path):
    g, out = _tower_gcode(tmp_path / "j.gcode", {1: 0.2, 5: 0.4, 6: 0.6}), tmp_path / "top.gcode"
    text = g.read_text(encoding="utf-8").replace("G1 X20 Y10 E1", "G1 X20 Y10 E1 F600")
    text = text.replace("G1 X90 Y75 E1", "G1 X90 Y75 E1 F6000")  # the tower sets the peak, after the first layer
    g.write_bytes(text.encode("utf-8"))
    res = recovery.top_part(g, out, 4, max_volumetrico=2)
    assert res["velocidad_pct"] < res["velocidad_primera_capa_pct"]
    assert {s for layer, _, s in _speeds(out)[0] if layer == 2} == {res["velocidad_pct"]}


def test_top_part_slows_the_whole_first_tower_layer_on_the_bed(tmp_path):
    g, out = _tower_gcode(tmp_path / "j.gcode", {1: 0.2, 4: 0.4, 5: 0.6, 6: 0.8}), tmp_path / "top.gcode"
    recovery.top_part(g, out, 4)
    moves, final = _speeds(out)
    assert {s for layer, kind, s in moves if layer == 1} == {50}  # also after the M220 S100 of the tool change
    assert (2, "tower", 100) in moves and final == 100  # later layers as before


def test_top_part_keeps_the_speed_of_a_tower_level_with_the_model(tmp_path):
    g = _tower_gcode(tmp_path / "j.gcode", {n: round(0.2 * n, 2) for n in range(1, 7)})
    out = tmp_path / "top.gcode"
    recovery.top_part(g, out, 4)
    assert (1, "tower", 100) in _speeds(out)[0]


@pytest.mark.parametrize("pct, final", [(None, 100), (80, 80)])
def test_top_part_restores_the_speed_when_the_slow_tower_layer_is_the_last(tmp_path, pct, final):
    g, out = _tower_gcode(tmp_path / "j.gcode", {1: 0.2, 6: 0.4}), tmp_path / "top.gcode"
    recovery.top_part(g, out, 4, velocidad_pct=pct)
    moves, end = _speeds(out)
    assert {s for layer, kind, s in moves if kind == "tower"} == {50} and end == final


def test_top_part_restores_the_speed_when_the_saved_one_is_restored_in_the_next_layer(tmp_path):
    g, out = _tower_gcode(tmp_path / "j.gcode", {1: 0.2, 5: 0.4}), tmp_path / "top.gcode"
    text = g.read_text(encoding="utf-8")
    head, tail = text.rsplit("M220 R\n", 1)  # the tool change of layer 5 ends after the layer change
    tail = tail.replace(";Z:1.2\n;HEIGHT:0.2\n", ";Z:1.2\n;HEIGHT:0.2\nM220 R\n")
    g.write_bytes((head + tail).encode("utf-8"))
    recovery.top_part(g, out, 4, velocidad_pct=80)
    moves, final = _speeds(out)
    assert {s for layer, _, s in moves if layer == 3} == {80} and final == 80


def test_top_part_rejects_a_cut_in_the_middle_of_a_tower_visit(tmp_path):
    # An extrusion left from the previous tower layer would set the tower shift and leave the rest in mid-air.
    g = _tower_gcode(tmp_path / "j.gcode", {n: round(0.2 * n, 2) for n in range(1, 7)})
    text = g.read_text(encoding="utf-8")
    g.write_bytes(text.replace(";Z:1.0\n;HEIGHT:0.2\n", ";Z:1.0\n;HEIGHT:0.2\nG1 X85 Y75 E1\n").encode("utf-8"))
    out = tmp_path / "top.gcode"
    with pytest.raises(ValueError, match="torre"):
        recovery.top_part(g, out, 5)
    assert not out.exists()


def test_top_part_updates_the_height_in_the_header(tmp_path):
    g, out = _tower_gcode(tmp_path / "j.gcode", {}), tmp_path / "top.gcode"
    recovery.top_part(g, out, 4)
    assert "; max_z_height: 0.60" in out.read_text(encoding="utf-8").splitlines()


def _two_objects_gcode(path):
    """The three-layer job with a second object ("other"), defined in the header like Orca does, plus a
    preheat at the print temperature and a cooldown in the last layer."""
    _orca_gcode(path)
    text = path.read_text(encoding="utf-8")
    text = text.replace("; EXECUTABLE_BLOCK_START\n", "; EXECUTABLE_BLOCK_START\n"
                        "EXCLUDE_OBJECT_DEFINE NAME=part CENTER=20,20\nEXCLUDE_OBJECT_DEFINE NAME=other CENTER=50,50\n")
    text = text.replace("SET_PRINT_STATS_INFO TOTAL_LAYER=3 CURRENT_LAYER=3\n",
                        "SET_PRINT_STATS_INFO TOTAL_LAYER=3 CURRENT_LAYER=3\n"
                        "EXCLUDE_OBJECT_START NAME=other\nG1 X50 Y50 E1\nEXCLUDE_OBJECT_END NAME=other\n"
                        "M104 S215 T3 ; preheat T3 time: 30s\nM104 S70 T1 ; set nozzle temperature ;cooldown\n")
    path.write_bytes(text.encode("utf-8"))
    return path


def _between(lines, start, end):
    return lines[lines.index(start):lines.index(end)]


def test_top_part_without_new_options_keeps_previous_output(tmp_path):
    g = _orca_gcode(tmp_path / "j.gcode")
    plain, explicit = tmp_path / "a.gcode", tmp_path / "b.gcode"
    res = recovery.top_part(g, plain, 2)
    res_none = recovery.top_part(g, explicit, 2, excluir_objetos=None, temperatura=None, velocidad_pct=None,
                                 max_volumetrico=None)
    assert plain.read_bytes() == explicit.read_bytes()
    assert set(res) == {"archivo", "desde_capa", "capas", "desplazamiento_mm", "z_minima", "z_maxima",
                        "minutos_estimados"}
    assert {k: v for k, v in res_none.items() if k != "archivo"} == {k: v for k, v in res.items() if k != "archivo"}
    lines = plain.read_text(encoding="utf-8").splitlines()
    assert "M220 S100" in lines and "M220 S50" in lines
    assert not any(l.startswith("EXCLUDE_OBJECT NAME") for l in lines)


def test_top_part_excludes_objects_before_the_new_first_layer(tmp_path):
    g = _two_objects_gcode(tmp_path / "j.gcode")
    out = tmp_path / "top.gcode"
    res = recovery.top_part(g, out, 2, excluir_objetos=["OTHER"])  # Klipper names are case-insensitive
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines.count("EXCLUDE_OBJECT NAME=other") == 1
    assert lines.index("EXCLUDE_OBJECT_DEFINE NAME=other CENTER=50,50") < lines.index("EXCLUDE_OBJECT NAME=other")
    assert lines.index("EXCLUDE_OBJECT NAME=other") < lines.index(";Z:0.16")
    assert not any(l == "EXCLUDE_OBJECT NAME=part" for l in lines)
    assert "EXCLUDE_OBJECT_START NAME=other" in lines  # the object stays in the file; the firmware skips it
    assert res["objetos_excluidos"] == ["other"]


def test_top_part_rejects_unknown_objects_listing_valid_names(tmp_path):
    g = _two_objects_gcode(tmp_path / "j.gcode")
    with pytest.raises(ValueError) as e:
        recovery.top_part(g, tmp_path / "x.gcode", 2, excluir_objetos=["other", "nope"])
    assert "nope" in str(e.value) and "part" in str(e.value) and "other" in str(e.value)
    assert not (tmp_path / "x.gcode").exists()


def test_top_part_sets_temperature_after_the_new_first_layer(tmp_path):
    g = _two_objects_gcode(tmp_path / "j.gcode")
    out = tmp_path / "top.gcode"
    res = recovery.top_part(g, out, 2, temperatura=245)
    lines = out.read_text(encoding="utf-8").splitlines()
    first = _between(lines, ";Z:0.16", "; quinde-u1-mcp: restore normal settings after the new first layer")
    assert not any("S245" in l for l in first)
    restore = _between(lines, "; quinde-u1-mcp: restore normal settings after the new first layer", ";Z:0.32")
    # T1 is the active head when the second layer starts; it goes after the restored temperatures
    assert restore[restore.index(";LAYER_CHANGE") - 1] == "M104 S245 T1"
    assert restore.index("M104 S215 T3") < restore.index("M104 S245 T1")
    assert "M104 S245 T3 ; preheat T3 time: 30s" in lines  # later heat-ups to the print temperature follow it
    assert "M104 S70 T1 ; set nozzle temperature ;cooldown" in lines  # cooldowns stay
    assert res["temperatura_c"] == 245 and res["cabezales_temperatura"] == ["T1", "T3"]


def test_top_part_sets_speed_after_the_new_first_layer(tmp_path):
    g = _orca_gcode(tmp_path / "j.gcode")
    out = tmp_path / "top.gcode"
    res = recovery.top_part(g, out, 2, velocidad_pct=70)
    lines = out.read_text(encoding="utf-8").splitlines()
    first = _between(lines, ";Z:0.16", "; quinde-u1-mcp: restore normal settings after the new first layer")
    assert "M220 S50" in first
    restore = _between(lines, "; quinde-u1-mcp: restore normal settings after the new first layer", ";Z:0.32")
    assert "M220 S70" in restore and "M220 S100" not in lines
    assert res["velocidad_pct"] == 70


def _flow_gcode(path):
    """Four layers with known commanded flows (1.75 mm filament, relative E): new first layer 24.05 mm3/s,
    then a 12.03 mm3/s line and a half-circle arc of radius 5 at 30.62 mm3/s."""
    text = "\n".join([
        "; HEADER",
        "; filament_diameter: 1.75,1.75,1.75,1.75",
        "; total layer number: 4",
        "M83", "T0", "M104 S220 T0", "G90",
        "G1 Z.2 F30000",
        ";LAYER_CHANGE", ";Z:0.2", ";HEIGHT:0.2",
        "G1 X0 Y0 F6000", "G1 X10 Y0 E5",  # skipped layer, far above any cap
        ";LAYER_CHANGE", ";Z:0.4", ";HEIGHT:0.2",
        "G1 X0 Y10 Z.4 F6000", "G1 X10 Y10 E1",  # 10 mm at 100 mm/s
        ";LAYER_CHANGE", ";Z:0.6", ";HEIGHT:0.2",
        "G1 X0 Y20 Z.6 F3000", "G1 X10 Y20 E1",  # 10 mm at 50 mm/s
        "G1 E-.8 F2400",  # retraction: no flow
        "G2 X20 Y20 I5 J0 E2 F6000",  # 15.708 mm at 100 mm/s
        ";LAYER_CHANGE", ";Z:0.8", ";HEIGHT:0.2",
        "G1 X0 Y30 Z.8 F6000", "G1 X10 Y30 E.5",
        "",
    ])
    path.write_bytes(text.encode("utf-8"))
    return path


def test_top_part_caps_volumetric_flow_with_speed_factor(tmp_path):
    g = _flow_gcode(tmp_path / "f.gcode")
    out = tmp_path / "top.gcode"
    res = recovery.top_part(g, out, 2, max_volumetrico=10, velocidad_pct=90)
    lines = out.read_text(encoding="utf-8").splitlines()
    first = _between(lines, ";Z:0.2", "; quinde-u1-mcp: restore normal settings after the new first layer")
    assert "M220 S41" in first and "M220 S50" not in first  # 24.05 mm3/s * 41 % < 10
    restore = _between(lines, "; quinde-u1-mcp: restore normal settings after the new first layer", ";Z:0.4")
    assert "M220 S32" in restore and "M220 S100" not in lines  # arc peak 30.62 mm3/s * 32 % < 10
    assert res["max_volumetrico_mm3s"] == 10 and res["flujo_pico_mm3s"] == 30.62
    assert res["velocidad_pct"] == 32 and res["velocidad_primera_capa_pct"] == 41


def test_top_part_volumetric_cap_above_peak_keeps_speeds(tmp_path):
    g = _flow_gcode(tmp_path / "f.gcode")
    out = tmp_path / "top.gcode"
    res = recovery.top_part(g, out, 2, max_volumetrico=40, velocidad_pct=80)
    lines = out.read_text(encoding="utf-8").splitlines()
    assert "M220 S50" in lines and "M220 S80" in lines
    assert res["velocidad_pct"] == 80 and res["velocidad_primera_capa_pct"] == 50


def test_top_part_rejects_out_of_range_settings(tmp_path):
    g = _orca_gcode(tmp_path / "j.gcode")
    for kw in ({"temperatura": 20}, {"velocidad_pct": 0}, {"max_volumetrico": 0}):
        with pytest.raises(ValueError):
            recovery.top_part(g, tmp_path / "x.gcode", 2, **kw)


def test_top_part_rejects_invalid_layer(tmp_path):
    g = _orca_gcode(tmp_path / "j.gcode")
    with pytest.raises(ValueError):
        recovery.top_part(g, tmp_path / "x.gcode", 1)
    with pytest.raises(ValueError):
        recovery.top_part(g, tmp_path / "x.gcode", 4)


def test_printer_reads_logs(cfg):
    cfg.impresora_ip = "192.168.1.50"

    def handler(req):
        if req.url.path == "/server/files/logs/klippylogs/klippy.log":
            return httpx.Response(200, text="a\nb\nc\n")
        return httpx.Response(404)

    pr = Printer(cfg)
    pr.client = httpx.Client(base_url=pr.base, transport=httpx.MockTransport(handler))
    assert pr.read_log("klippylogs/klippy.log") == "a\nb\nc\n"


def test_filter_log():
    text = "10-24 a ok\n10-24 b Failed to restore x\nzz\n10-24 c Raising exception: boom\n"
    assert recovery.filter_log(text, lines=2) == ["zz", "10-24 c Raising exception: boom"]
    assert recovery.filter_log(text, only_errors=True) == ["10-24 b Failed to restore x",
                                                           "10-24 c Raising exception: boom"]
    assert recovery.filter_log(text, search="restore") == ["10-24 b Failed to restore x"]


def test_filter_log_skips_routine_firmware_noise():
    text = ("10-24 a [asyncio] bg read failed: /home/lava/printer_data/klippy/pl_print_purifier_env.json err=x\n"
            "10-24 b [feed] current state: {'extruder1': {'error_code': 0, 'channel_state': 'load'}}\n"
            "10-24 c Raising exception: id:531 message: Failed to restore\n")
    assert recovery.filter_log(text, only_errors=True) == ["10-24 c Raising exception: id:531 message: Failed to restore"]
    # The log repeats the whole printer config at each start; macro bodies mention errors but are not errors.
    config = "\tRESPOND TYPE=error MSG='{\"extruder error\"}'\n    {action_raise_error('x')}\n"
    assert recovery.filter_log(config, only_errors=True) == []


class FakePrinter:
    def __init__(self, logs, gcode):
        self.logs, self.gcode = logs, gcode

    def read_log(self, path):
        if path not in self.logs:
            raise httpx.HTTPStatusError("404", request=httpx.Request("GET", "http://x"),
                                        response=httpx.Response(404))
        return self.logs[path]

    def download_gcode(self, name, dest):
        from pathlib import Path

        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(self.gcode.read_bytes())
        return Path(dest)

    def _get(self, path, **params):
        return {"status": {"virtual_sdcard": {"pl_env_valid": False}}}


def test_donde_se_detuvo_finds_layer_and_failure_in_previous_log(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp import server

    g = _orca_gcode(tmp_path / "j.gcode")
    off = g.read_bytes().index(b"T1\n")
    log = LOG.replace("figura_PLA_6h22m.gcode", "j.gcode").replace("18524371", str(off))
    fake = FakePrinter({"klippylogs/klippy.log": "10-24 nothing\n", "klippylogs/klippy.log.1": log}, g)
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: fake)
    res = server.donde_se_detuvo()
    assert res["ok"] and res["archivo"] == "j.gcode" and res["capa"] == 2 and res["z_mm"] == 0.41
    assert res["log"] == "klippylogs/klippy.log.1" and "0002-0523-0003-0042" in res["fallo"]
    assert res["evento"] == "recuperacion_tras_corte"
    assert res["recuperacion_del_firmware_disponible"] is False
    assert 0 < res["gramos_impresos"] < res["gramos_impresos"] + res["gramos_restantes"]
    assert res["siguiente_paso"]["generar_parte_superior"]["desde_capa"] == 2


def test_donde_se_detuvo_finds_firmware_stop_without_power_loss(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp import server

    g = _orca_gcode(tmp_path / "j.gcode")
    off = g.read_bytes().index(b"T1\n")
    log = EXIT_LOG.replace("figura_PLA_6h22m.gcode", "j.gcode").replace("18524371", str(off))
    fake = FakePrinter({"klippylogs/klippy.log": log}, g)
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: fake)
    res = server.donde_se_detuvo()
    assert res["ok"] and res["evento"] == "impresion_detenida" and res["capa"] == 2
    assert "park position" in res["fallo"]


def test_donde_se_detuvo_after_a_finished_print(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp import server

    fake = FakePrinter({"klippylogs/klippy.log": FINISHED_LOG}, tmp_path / "none")
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: fake)
    res = server.donde_se_detuvo()
    assert res["ok"] is False and res["archivo"] == "Barra1.gcode" and "terminó" in res["mensaje"]


def test_donde_se_detuvo_finds_an_older_stop_by_file(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp import server

    g = _orca_gcode(tmp_path / "j.gcode")
    off = g.read_bytes().index(b"T1\n")
    log = EXIT_LOG.replace("figura_PLA_6h22m.gcode", "j.gcode").replace("18524371", str(off)) + FINISHED_LOG
    fake = FakePrinter({"klippylogs/klippy.log": log}, g)
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: fake)
    res = server.donde_se_detuvo(archivo="j.gcode")
    assert res["ok"] and res["archivo"] == "j.gcode" and res["capa"] == 2
    missing = server.donde_se_detuvo(archivo="otro.gcode")
    assert missing["ok"] is False and "otro.gcode" in missing["mensaje"]


def test_donde_se_detuvo_without_power_loss(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp import server

    fake = FakePrinter({"klippylogs/klippy.log": "10-24 ok\n"}, tmp_path / "none")
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: fake)
    assert server.donde_se_detuvo()["ok"] is False


def test_generar_parte_superior_tool(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp import server

    g = _orca_gcode(tmp_path / "j.gcode")
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    res = server.generar_parte_superior(str(g), 2)
    assert res["ok"] and res["capas"] == 2 and res["z_minima"] >= 0.16
    assert res["archivo"].endswith("j_desde_capa2.gcode") and res["lijar_base_a_mm"] == 0.25


def test_logs_u1_tool(cfg, monkeypatch):
    from quinde_u1_mcp import server

    fake = FakePrinter({"moonraker.log": "a\nb Failed x\nc\n"}, None)
    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr("quinde_u1_mcp.moonraker.Printer", lambda c: fake)
    assert server.logs_u1("moonraker", solo_errores=True)["lineas"] == ["b Failed x"]
    with pytest.raises(ValueError):
        server.logs_u1("syslog")


def test_history_deviation_is_none_for_interrupted_or_zero_jobs(cfg):
    cfg.impresora_ip = "192.168.1.50"
    jobs = [{"job_id": "1", "filename": "a.gcode", "status": "interrupted", "total_duration": 0.01,
             "print_duration": 0, "metadata": {"estimated_time": 22920}},
            {"job_id": "2", "filename": "b.gcode", "status": "completed", "total_duration": 18560,
             "print_duration": 17940, "metadata": {"estimated_time": 19802}}]

    def handler(req):
        return httpx.Response(200, json={"result": {"jobs": jobs}})

    pr = Printer(cfg)
    pr.client = httpx.Client(base_url=pr.base, transport=httpx.MockTransport(handler))
    h = pr.history()
    assert h[0]["desvio_estimado_%"] is None and h[1]["desvio_estimado_%"] == 6.7

def test_tool_passes_the_new_options_and_warns_when_they_could_not_apply(cfg, tmp_path, monkeypatch):
    from quinde_u1_mcp import recovery, server

    seen = {}

    def fake_top_part(src, dst, from_layer, **kw):
        seen.update(kw, desde=from_layer)
        Path(dst).write_text("; estimated printing time (normal mode) = 1m\n", encoding="utf-8")
        return {"desplazamiento_mm": 7.8, "cabezales_temperatura": [], "temperatura_c": 245}

    monkeypatch.setattr(server, "_cfg", lambda: cfg)
    monkeypatch.setattr(recovery, "top_part", fake_top_part)
    res = server.generar_parte_superior(str(tmp_path / "pieza.gcode"), 39, excluir_objetos=["mitad A"],
                                        temperatura=245, velocidad_pct=70, max_volumetrico=12)
    assert seen == {"excluir_objetos": ["mitad A"], "temperatura": 245, "velocidad_pct": 70,
                    "max_volumetrico": 12, "desde": 39}
    assert any("una sola capa" in a for a in res["avisos"])

def test_top_part_caps_temperature_like_ajustar_impresion(tmp_path):
    from quinde_u1_mcp.recovery import top_part

    g = _orca_gcode(tmp_path / "j.gcode")
    with pytest.raises(ValueError, match="300"):
        top_part(g, tmp_path / "out.gcode", 2, temperatura=320)
