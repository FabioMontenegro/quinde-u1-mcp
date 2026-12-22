# How print recovery works

When a long print stops halfway, the usual fix is to start over. On the Snapmaker U1 that can mean hours of printing and a lot of filament thrown away. `quinde-u1-mcp` takes another route: it finds the exact layer where the print stopped and writes a new G-code with only the missing layers, moved down to the bed. You print that top part on its own and glue it onto the bottom part.

This page explains the two tools behind that, `donde_se_detuvo` ("where did it stop") and `generar_parte_superior` ("generate the top part"), and shows two real recoveries on my U1.

## The flow

```mermaid
flowchart LR
    A[Print stops] --> B["donde_se_detuvo<br/>reads klippy.log"]
    B --> C["byte offset → line, layer,<br/>Z height, toolhead"]
    C --> D["generar_parte_superior<br/>missing layers moved to the bed"]
    D --> E["revisar_antes_de_imprimir<br/>loaded filament vs G-code"]
    E --> F["enviar_a_u1<br/>needs the user's OK"]
    F --> G[Glue the top part on]
```

In practice you ask the assistant something like "my print stopped, can we save it?". It calls the tools in this order, shows you the numbers and asks before it starts anything on the printer.

## Step 1: find where the print stopped

`donde_se_detuvo` reads the printer logs over Moonraker. It does not change anything on the printer. It looks for two kinds of events in `klippy.log` (and in the previous log, `klippy.1.log`, after a reboot):

- **The firmware stopped the print.** Klipper writes `Exiting SD card print, lines=… file_position=…`. The lines just before it hold the reason, for example `Raising exception: id:… code:… message: …`.
- **A power cut.** The U1 writes `power_loss start print, filename: …` and the last `current_line`, `last_file_pos` and `extruder_id` it saved. If its own recovery fails, it logs `Failed to restore pl_print, error: …` with an error code. The tool shows that code the way the printer screen does.

With the byte offset, the tool downloads the G-code and walks through it. It counts `;LAYER_CHANGE` markers, reads the `;Z:` height and tracks the last `T0`–`T3` tool change. Then it reports the line, layer, Z height and active toolhead at that byte, the share of the file already printed, the grams printed and the grams still missing.

Sometimes there is nothing in the log. In case 1 below, the U1 said "Completed" but both parts stopped growing at 17 mm. For that case the rule is: **measure the part and compare it with the design**. The layer whose `;Z:` matches the measured height is where the new part starts.

## Step 2: write the missing part

`generar_parte_superior(ruta_gcode, desde_capa)` takes the original G-code and a layer number. It writes a new file with:

1. **The original start G-code**, unchanged: homing, bed leveling, purge line and the U1's own start sequence. The bed must be empty.
2. **Every layer from `desde_capa` on, moved down.** The shift is `Z of the cut layer − layer height`, so the first new layer prints at one layer height above the bed. Only absolute moves (`G90`) are shifted. Relative lifts (`G91`) during toolhead changes are left alone.
3. **A gentle first layer.** The new first layer is the middle of a part, not a designed first layer, so it needs help to stick. The tool turns the fans off, lowers the acceleration to 500 mm/s² and runs at 50 % speed. On the second layer it restores the fans, acceleration and temperatures that were active at the cut.
4. **Correct totals for the printer screen.** It rewrites the layer count (`SET_PRINT_STATS_INFO`, header comments), the progress (`M73`), the time left and the filament used per toolhead. The U1 then shows the real progress of the new job.

Options for harder cases:

| Option | Use |
|---|---|
| `excluir_objetos` | Skip objects that already printed fine (uses Klipper's `EXCLUDE_OBJECT`). |
| `temperatura` | Print the new part at another temperature, from its second layer. |
| `velocidad_pct` | Slow down from the second layer (M220). |
| `max_volumetrico` | Cap the flow in mm³/s. The tool finds the peak flow in the G-code and lowers the speed just enough. |

Unknown object names, layers out of range and unsafe temperatures (outside 150–300 °C) are refused with an error. The tool does not guess.

## Step 3: check and print

Before printing, `revisar_antes_de_imprimir` compares the filament loaded in each toolhead with what the G-code needs. It blocks the start if a used toolhead is empty or holds the wrong material. `enviar_a_u1` uploads the file and only starts it when called with `confirmado=True`, after the assistant has asked you.

Then glue the top part on.

## Case 1: two molds that stopped at 17 mm

Two PETG thermoforming molds for a gingerbread ornament (designer: 3L3D Designs). The U1 reported the print as completed. Both molds stopped at 17 mm, and `klippy.log` had no runout, tangle or feeder event.

- I measured both molds, matched 17 mm to layer 107 and generated the top part from there: 31 layers, about 48 min and 16.6 g of PETG, printed at 240 °C.
- Both tops printed in one job. I glued each one onto its mold, without sanding.
- Instead of reprinting both molds (20 and 22 mm tall), I printed only the missing 3 to 5 mm.

| Molds stopped at 17 mm | Missing tops on the bed | Joined mold |
|---|---|---|
| ![Two black PETG molds that stopped at 17 mm](images/gingerbread-1-stopped-molds.jpg) | ![The missing top layers printed flat on the bed](images/gingerbread-2-missing-tops.jpg) | ![The female mold with its top glued on](images/gingerbread-3-joined.jpg) |

## Case 2: two top cover parts on one plate, recovered twice

`under_middle` and `above_middle_extended` from *Snapmaker U1 Top Cover Modding for IKEA SAMLA 45L* by Beaver Works (CC BY-NC-SA; its files are not included here). They are two of the parts that let an IKEA SAMLA box work as the top cover of the U1. Both were on one plate: 202 layers of 0.24 mm PETG, about 4 h 08 min and 137 g.

This print stopped twice. The U1 print history shows the three jobs:

| Date | File | Layers | Result |
|---|---|---|---|
| Nov 14 | original | 202 | cancelled after 3 h 03 min |
| Nov 15 | from layer 39 | 164 | cancelled after 1 h 44 min |
| Nov 15 | from layer 93 | 110 | completed in 1 h 38 min |

`above_middle_extended` is the shorter part: it ends at layer 58. The file from layer 39 printed its last 20 layers and finished it before that job stopped. So:

- `above_middle_extended` came out in **two pieces**: the original job and the file from layer 39.
- `under_middle` came out in **three pieces**: the original job, the file from layer 39 and the file from layer 93. The third file only had layers of this part.

I glued the pieces of each part. Both parts now hold the SAMLA box on my U1. The thin horizontal lines in the close-ups are the joints.

| The cover on my U1 | Joints, front | Joints, edge |
|---|---|---|
| ![The black top cover parts holding a SAMLA box on the U1](images/samla-1-cover-on-u1.jpg) | ![Close-up of the recovered parts with horizontal joint lines](images/samla-2-joints.jpg) | ![Edge of a recovered part with a joint line](images/samla-3-joint-edge.jpg) |

Gram figures on this page come from the G-code, not from a scale. I did not record why each SAMLA print stopped.

## Limits

- The prime tower is lowered on its own. The U1's tower starts at the first toolhead change, so it can lag behind the part. The tool lowers each tower visit by its own amount, so the tower starts on the bed. It checks the height of every extrusion and refuses to write a file that would print in mid-air. The lowered tower has no brim, so watch its first layer. Tested on the U1: a two-toolhead part cut at layer 140, with the tower lowered 22 mm.
- A glued joint is weaker than a continuous print. It is fine for covers, molds and decorative parts. Think twice for parts that carry load across the joint.
- The firmware log formats are not documented by Snapmaker and can change with a firmware update.

## Code

- [`src/quinde_u1_mcp/recovery.py`](../src/quinde_u1_mcp/recovery.py): log parsing (`parse_print_exit`, `parse_power_loss`), `locate_offset` and `top_part`.
- [`tests/test_recovery.py`](../tests/test_recovery.py): tests on synthetic G-code.
