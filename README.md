# quinde-u1-mcp

[![Tests](https://github.com/FabioMontenegro/quinde-u1-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/FabioMontenegro/quinde-u1-mcp/actions/workflows/tests.yml)
[![License: AGPL-3.0-or-later](https://img.shields.io/badge/license-AGPL--3.0--or--later-blue)](LICENSE)

AI workshop assistant for the Snapmaker U1: prepare, slice, cost, print and recover stopped prints.

![quinde-u1-mcp: an AI workshop assistant for the Snapmaker U1](docs/images/cover.jpg)

## Demo video

A real run on my U1 (2:17): it prepares, slices and costs a 3MF, asks before printing, then rescues a print I stopped halfway.

[![Demo video: my Snapmaker U1 print stopped, AI rescued it](https://i.ytimg.com/vi/xMZQCcsTHN0/maxresdefault.jpg)](https://www.youtube.com/watch?v=xMZQCcsTHN0)

## Highlight: save a print that stopped halfway

When a print stops, `donde_se_detuvo` reads the printer logs and finds the exact layer, height and toolhead. `generar_parte_superior` then writes a G-code with only the missing layers, moved down to the bed. You print that part and glue it on, instead of starting over.

| Stopped at 17 mm | Missing tops printed | Glued |
|---|---|---|
| ![Two PETG molds that stopped at 17 mm](docs/images/gingerbread-1-stopped-molds.jpg) | ![The missing top layers on the bed](docs/images/gingerbread-2-missing-tops.jpg) | ![A mold with its top glued on](docs/images/gingerbread-3-joined.jpg) |

Read **[How print recovery works](docs/recovery.md)** for the method and two real recoveries on a U1.

`quinde-u1-mcp` is an [MCP](https://modelcontextprotocol.io) server. It lets Claude (or another MCP client) work with a **Snapmaker U1** (4 toolheads):

- prepare 3MF files from MakerWorld, Bambu Studio or Orca for the U1;
- slice them with the **Snapmaker Orca** CLI to get time and grams per toolhead;
- compute cost and a suggested price;
- keep a product catalog;
- send jobs to the printer over the local network (Moonraker);
- find where a stopped print ended and generate the missing top part.

Tool descriptions and messages are in Spanish. See [Limitations](#limitations).

## Tools

| Tool | What it does |
|---|---|
| `configuracion` | Shows the active configuration: toolheads, costs, printer IP and Snapmaker Orca path. Can create an example `config.toml`. |
| `inspeccionar_3mf` | Lists plates, objects and parts with filament, size, designer colors, paint, original time and **license**. Suggests a toolhead for each color. |
| `preparar_para_u1` | Converts a 3MF into a U1 project: remaps colors (objects, parts and paint), keeps or drops plates, moves parts between plates, scales, adds copies and arranges the bed. Places the prime tower at 25 mm or more from the parts and applies the U1 profile rules listed below. |
| `laminar` | Slices with the Snapmaker Orca CLI: time, grams per toolhead, toolhead changes and layers. Files from other printers are prepared for the U1 first. Falls back to a PrusaSlicer estimate when Snapmaker Orca is not installed. |
| `desglose_gcode` | Splits a G-code per toolhead into part, supports, prime tower and purge, with the waste percentage. |
| `costear` | Cost per batch and per unit (material, energy, wear, failures, labor, packaging) and a suggested price. With a G-code, charges each filament at the price of its material from `[precios_kg]`. |
| `comparar_tandas` | Prepares and slices 1, 2, 4… copies to compare cost and time per unit. |
| `estado_u1` · `archivos_u1` | Printer status, stored files and their metadata (Moonraker). |
| `filamento_u1` · `revisar_antes_de_imprimir` | Reads the filament loaded in each toolhead and compares it with the G-code. Blocks if a used toolhead is empty or the material does not match; warns if the color differs. |
| `logs_u1` | Reads the end of `klippy.log` (current or previous) or `moonraker.log`, with a text filter or errors only. Times are in UTC. |
| `donde_se_detuvo` | After a print stopped by the firmware or a power cut: file, line, layer, Z height and toolhead where it stopped, grams printed and remaining, why the firmware recovery failed and whether the firmware still offers it. It looks at the last print; with `archivo` it finds the last time that G-code stopped, including a cancelled print. If the last print finished, it says so. |
| `generar_parte_superior` | Writes a G-code with the missing layers moved down to the bed, to print them separately and glue them on. The part and the prime tower are lowered separately, so both start on the bed. Before writing, it checks the height of every extrusion and refuses to write a file that would print in mid-air. Options: exclude objects, temperature and speed from the second new layer, and a volumetric speed cap. |
| `historial_u1` | Finished prints with real duration, estimated time and the difference, and the filament used according to the printer. |
| `resumen_u1` | Precomputed totals of the print history (read only): prints per status, printing hours, real hours, meters of filament, grams according to the G-code, and the 12 files with the most hours. Filters by file name, date range and status. Includes the running print. Made for assistants that cannot add up numbers reliably, such as a voice assistant. |
| `enviar_a_u1` · `control_impresion` | Uploads a G-code and starts, pauses, resumes or cancels a print. Starting or controlling a print needs `confirmado=True`. Before starting it checks the loaded filament, can map each filament to another toolhead without re-slicing, and applies the Orca send-dialog options (bed leveling, flow calibration, timelapse). |
| `deteccion_extrusion_u1` | Turns the U1 extrusion failure detection on or off and sets its sensitivity (`low`, `medium`, `high`). |
| `ajustar_impresion` | Adjusts the running print: toolhead temperature, speed (M220) and flow (M221). Needs `confirmado=True`. |
| `catalogo_guardar` · `catalogo_listar` · `catalogo_borrar` | SQLite product catalog with cost, time, colors, license and price. |

### Rules applied by `preparar_para_u1`

- Uses the system profile `0.20 Standard @Snapmaker U1 (0.4 nozzle)` and keeps the designer's process settings: layer height, walls, infill, supports and brim.
- A layer height below 0.08 mm or above 0.32 mm is replaced by 0.2 mm.
- Sets the per-feature filaments (walls, infill, solid infill) to 1. Snapmaker Orca fails with 0.
- Uses a back seam. With supports on, a top Z distance above 0.24 mm becomes 0.2 mm, and supports get at least 3 interface layers and 0.2 mm interface spacing.
- Places the prime tower only on plates with more than one toolhead, at 25 mm or more from the parts.
- Ignores support blockers and modifiers when measuring or arranging.
- Warns if a part is taller than 270 mm or does not fit on the bed.

## Install (Windows)

Windows is the documented platform.

1. Install **Python 3.11+** from python.org. Check "Add to PATH".
2. Install **Snapmaker Orca**.
3. Install this package from its folder:
   ```powershell
   cd quinde-u1-mcp
   py -m pip install -e .
   ```
4. Create the configuration:
   ```powershell
   mkdir $env:APPDATA\quinde-u1-mcp
   copy config.example.toml $env:APPDATA\quinde-u1-mcp\config.toml
   notepad $env:APPDATA\quinde-u1-mcp\config.toml
   ```
5. Add it to **Claude Desktop**: Settings → Developer → Edit config (`claude_desktop_config.json`):
   ```json
   {
     "mcpServers": {
       "quinde-u1-mcp": {
         "command": "py",
         "args": ["-m", "quinde_u1_mcp.server"],
         "env": { "OPENBLAS_NUM_THREADS": "1" }
       }
     }
   }
   ```
   Restart Claude Desktop. `OPENBLAS_NUM_THREADS=1` avoids the numpy error `OpenBLAS error: Memory allocation still failed` on machines with many cores.
6. Check it: ask Claude to run `configuracion`. It should show the Snapmaker Orca path and the printer IP.

## Configuration

Settings live in `config.toml`. The server looks for it in this order:

1. the path in the `QUINDE_U1_MCP_CONFIG` environment variable;
2. `%APPDATA%\quinde-u1-mcp\config.toml` on Windows, `~/.config/quinde-u1-mcp/config.toml` elsewhere.

If there is no file, built-in defaults are used. Start from [`config.example.toml`](config.example.toml). It covers:

- `carpeta_trabajo`: work folder for prepared files (default `~/quinde-u1-mcp`);
- `[impresora]`: Snapmaker Orca path, printer IP and Moonraker port (7125 by default);
- `[[cabezales]]`: what is loaded in each toolhead (color, hex, material, profile, temperature, price per kg);
- `[precios_kg]` (optional): price per kg by material, used before the toolhead price;
- `[costos]`: currency, energy price, power, wear per hour, failure rate, labor, packaging, sales commission and price multiplier.

## Telegram alerts (optional)

An MCP server only answers when the client asks. The package includes a separate notifier, `quinde-u1-mcp-vigilante`. It polls the printer every 30 s (configurable) and sends a Telegram message when a print starts, pauses, resumes, finishes, fails or is cancelled. It also warns when the printer stops responding. It only reads status and never sends commands to the printer.

1. In Telegram, talk to **@BotFather**, send `/newbot` and copy the token.
2. Open a chat with your bot and send `/start`.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `"chat":{"id": ...}`.
4. Add this to `config.toml` (never to a repository):
   ```toml
   [notificaciones]
   telegram_token = "123456:ABC..."
   telegram_chat_id = "123456789"
   intervalo_s = 30
   ```
5. Test with `py -m quinde_u1_mcp.notifier --prueba`. Run it with `py -m quinde_u1_mcp.notifier`. It only works while the PC is on.

## Safety notes

- Printing, pausing, cancelling and adjusting a print are physical actions. The tools refuse them unless called with `confirmado=True`, and the server instructions tell the model to ask the user first.
- `revisar_antes_de_imprimir` and `enviar_a_u1` block a start when a used toolhead is empty or has the wrong material.
- The firmware commands sent before a start (`SET_PRINT_EXTRUDER_MAP`, `SET_PRINT_USED_EXTRUDERS`, `SET_PRINT_PREFERENCES`) are the same ones Snapmaker Orca sends. They are not documented and may change with a firmware update.
- Keep `config.toml` out of version control: it can hold a Moonraker API key and a Telegram token.
- `inspeccionar_3mf` reports the model license. Many MakerWorld licenses do not allow selling prints. Trademarked characters need permission from the owner.

## Limitations

- Tool descriptions, parameters and messages are in Spanish. Only this README is in English.
- Windows is the documented platform. Config paths for other systems exist in the code but are not documented here.
- Print start relies on a `confirmado` flag that the model sets after asking the user. The server does not verify human approval independently.
- `generar_parte_superior` lowers the prime tower so it starts on the bed. The lowered tower has no brim, so watch its first layer stick.
- If the Snapmaker Orca CLI crashes on a multi-toolhead plate, `laminar` slices a copy without prime tower. Time and grams are then an estimate that excludes the tower filament.
- Snapmaker Orca CLI 2.4.0 crashes on any 3MF ([Snapmaker/OrcaSlicer#935](https://github.com/Snapmaker/OrcaSlicer/issues/935)). For multi-color models that the CLI cannot slice, slice in the desktop app and use `costear` with the exported G-code.
- The CLI does not write thumbnails. `laminar` draws its own and inserts them into the G-code.

## Development

```bash
pip install -e ".[dev]"
pytest
```

Tests use a synthetic 3MF. Third-party models are not included.

## Credits and notice

- `src/quinde_u1_mcp/resources/u1_project_settings.json` holds values from the official Snapmaker U1 profiles of Snapmaker Orca. Its machine G-code is identical to Snapmaker/OrcaSlicer v2.2.1, "Snapmaker U1 (0.4 nozzle)". Snapmaker Orca is licensed under AGPL-3.0 and is based on OrcaSlicer, Bambu Studio and PrusaSlicer.
- `src/quinde_u1_mcp/resources/filament_keys.json` lists setting key names taken from Snapmaker Orca 2.4.1 profiles.
- Snapmaker, Snapmaker U1, Snapmaker Orca, OrcaSlicer, Bambu Studio, PrusaSlicer and MakerWorld are names of their respective owners. This project is not affiliated with them.

## License

Copyright (C) 2026 Fabio Montenegro.

GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`). See [LICENSE](LICENSE).
