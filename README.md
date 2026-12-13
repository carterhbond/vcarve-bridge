# VCarve Bridge

A Claude Code plugin that lets Claude design **Vectric VCarve Pro** jobs (stock, vectors, profile / pocket / drill toolpaths, tabs, gcode) **without taking over your screen**.

VCarve has no external API, so the plugin has two halves:

| Part | What it does |
|---|---|
| `server/vcarve_mcp.py` | MCP server (pure Python stdlib). Claude builds a design with tools like `vcarve_new_project`, `vcarve_add_circle`, `vcarve_add_profile_toolpath`, checks it, and queues it. |
| `gadget/Claude_Bridge/` | VCarve Lua gadgets. **Claude Bridge** builds the queued job once: job, vectors, tabs, toolpaths, `.crv` and gcode, plus a report Claude can read. **Claude Live** keeps a window open and rebuilds the job every time Claude changes the design. |

They talk through a shared folder: `%USERPROFILE%\Documents\VCarve Claude Bridge`.

```
Claude ──MCP──▶ vcarve_mcp.py ──job.lua──▶ [you click Gadgets > Claude Bridge] ──▶ .crv + .gcode
   ▲                                                                          │
   └──────────────────────────── report.txt ◀─────────────────────────────────┘
```

## Install

Requirements: Windows, VCarve Pro (tested against 10.5's API), Python 3.9+ on `PATH`.

1. In Claude Code:
   ```
   /plugin marketplace add carterhbond/vcarve-bridge
   /plugin install vcarve-bridge@vcarve-bridge
   ```
2. Install the gadget: ask Claude to run `vcarve_install_gadget`, or copy `gadget/Claude_Bridge` into
   `C:\Users\Public\Documents\Vectric Files\Gadgets\VCarve Pro V10.5\` (not the ProgramData Gadgets folder, which only holds the gadgets Vectric ships).
3. In VCarve: **Gadgets > Update Gadgets Menu** (or restart). Optionally give *Claude Bridge* a keyboard shortcut.

## Use

### Live editing

1. Ask Claude to turn on live mode (`vcarve_live_mode`).
2. In VCarve run **Gadgets > Claude Bridge > Claude Live** and leave the window open.
3. Talk to Claude: "make the leaf wider", "add a hanging hole", "switch the outline to a 1/4in bit". Each edit is checked, then pushed. The window picks it up within 2 seconds and rebuilds the job: in place when the stock size is unchanged, as a new job when it changes. Gcode is re-saved on every build.
4. Press **Done** (or **Save .crv**) to save the project.

An edit that fails validation (say, a hole smaller than the bit) is not pushed, and Claude tells you why. If automatic checking does not run in your VCarve version, press **Sync now** after each change. While the window is open, VCarve's own tools are blocked (gadget windows are modal), so close it to work by hand.

### One-shot

Ask Claude for a part, e.g. *"design a herb stripper I can cut on my Shapeoko 4 XXL from 1/2in walnut"*. Claude builds and queues the job. When you're ready, run **Gadgets > Claude Bridge** in VCarve (it closes the open job first, and VCarve asks to save it if needed). Then ask Claude to check the report.

## Tools

| Tool | Purpose |
|---|---|
| `vcarve_new_project` | Stock size, thickness, units, XY/Z zero, post-processor |
| `vcarve_add_rectangle` / `vcarve_add_circle` / `vcarve_add_polyline` | Vectors on named layers (polylines support DXF-style bulge arcs) |
| `vcarve_import_dxf` | Bring in a DXF/DWG |
| `vcarve_add_profile_toolpath` | Outside / inside / on profiles, auto-placed tabs, ramps |
| `vcarve_add_pocket_toolpath` | Offset or raster pockets |
| `vcarve_add_drill_toolpath` | Drill at vector centres, optional pecking |
| `vcarve_move_item` / `vcarve_update_toolpath` / `vcarve_remove_item` | Edit what is already there |
| `vcarve_live_mode` | Push every edit to the Claude Live window |
| `vcarve_get_project` / `vcarve_preview` | Review, validation (out of stock, hole smaller than tool, tabs, depth), SVG preview |
| `vcarve_queue_job` / `vcarve_get_report` | Hand off to the gadget and read the result |
| `vcarve_list_posts` / `vcarve_list_tools` / `vcarve_install_gadget` | Helpers |

## Feeds and speeds

The built-in tool library (`vcarve_list_tools`) holds **conservative hardwood starting points for a Shapeoko 4**. Check them against your bits, material and router before cutting.

## Limits

- VCarve has no external API. Live mode works because the Claude Live window stays open and checks for changes; while it is open you can watch, but not use VCarve's own tools.
- Tabs are placed automatically only on vectors the server drew, not on imported DXFs.
- Saving the `.crv` uses whichever save function your VCarve version exposes to Lua. If none works, the report says so and you can use File > Save As. The gcode is saved either way.

## Test

```
python tests/test_herb_stripper.py
```
This drives the MCP server over stdio (including live mode) and checks the queued spec. It does not need VCarve.

```
pip install lupa
python tests/test_gadget_mock.py "%USERPROFILE%\Documents\VCarve Claude Bridge"
```
This compiles the gadgets under Lua 5.1 and 5.5 and runs them against a mock of VCarve's Lua API (one-shot build, live sync, rebuild in place, stock change).
