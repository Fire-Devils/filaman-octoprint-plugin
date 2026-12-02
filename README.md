# OctoPrint-FilaMan

Use your [FilaMan](https://github.com/Fire-Devils/FilaMan) server from OctoPrint: pick the
spool loaded in each tool and let OctoPrint book the filament every print uses.
FilaMan itself needs no changes; all connections go out from OctoPrint.

## Features

- Spool per tool, chosen from your FilaMan inventory (searchable, works with 1000+ spools).
- Filament usage is counted from the G-code OctoPrint sends and booked to the spool when a
  print is paused, finished, failed or cancelled. Changing the spool mid print books what
  was used so far to the old spool first.
- Safe bookkeeping: bookings go through a persistent queue. A booking whose outcome is
  unknown (timeout, dropped connection, server error) is never resent automatically; you
  decide whether to retry or discard it. A checkpoint written every 15 s while printing
  survives crashes without counting anything twice.
- Optional pre-print check: warns when a spool has less filament than the job needs.
- Optional spool assignment from a FilaMan scale: the newest weighing is suggested (or
  assigned automatically between prints) to a tool.
- Optional location handling: selecting a spool moves it to a FilaMan location, and
  deselecting it moves it back.

## Install

Via the Plugin Manager (Get More... > From URL) with
`https://github.com/Fire-Devils/filaman-octoprint-plugin/archive/main.zip`, or with pip in
OctoPrint's environment:

    pip install https://github.com/Fire-Devils/filaman-octoprint-plugin/archive/main.zip

Updates are offered through OctoPrint's Software Update (GitHub releases).

Then open Settings > FilaMan, enter the FilaMan URL and an API key, and press "Test".
OctoPrint >= 1.10 and Python >= 3.9 are required.

## Slot view in FilaMan (driver "OctoPrint")

The companion driver shows your OctoPrint tools as slots ("Tool 0", "Tool 1", ...) in
FilaMan's slot view. Assigning a spool to a slot there selects it for that tool in OctoPrint,
and FilaMan shows the spools selected in OctoPrint. The driver never books usage and never
moves spools; this plugin does both.

- Install: in FilaMan open Admin > Plugins > Browse Plugins and install "OctoPrint".
  FilaMan 2.14.1 or newer is required.
- Setup: add a printer with that driver and enter the OctoPrint URL and an OctoPrint API key.
  The key's user needs the Status permission and "Manage FilaMan" (without it only the
  display works).
- Removing a spool from a tool currently works only in OctoPrint.

Source and a troubleshooting table:
[FilaMan OctoPrint Driver](https://github.com/Fire-Devils/FilaMan-OctoPrint-Driver).

## Configuration and permissions

FilaMan API key: create it for a user that may read spools and write spool events
(`spools` read, `spool_events:read`, `spool_events:create_consumption`,
`spool_events:create_move_location`). The key is stored in OctoPrint's config, is never
sent back to the browser and never written to logs.

OctoPrint: the plugin adds the permission "FilaMan: Manage FilaMan" (default group: Users)
for selecting spools and handling the queue. Reading the state needs the Status
permission, the connection test and the settings need Settings (admin).

## Limits

- Only prints that OctoPrint streams are tracked. Printing from the printer's SD card is not.
- Usage comes from the E axis of the sent G-code (including M82/M83, G92, G20/G21,
  M200 volumetric mode, M221 flow and tool changes). Firmware retraction (G10/G11) and
  filament change macros are not modelled. `G92` without arguments is treated as an E reset.
- Weights are calculated from length with the spool's diameter and density (1.75 mm and
  1.24 g/cm3 if FilaMan has none), so they are estimates.
- Without a spool selected for a tool its usage is dropped (and reported).

## Development

    uv pip install --python .venv/bin/python -e . --no-build-isolation
    .venv/bin/python -m pytest

One test starts a real OctoPrint on port 5055; skip it with `-m "not integration"`.

License: AGPL-3.0-or-later.
