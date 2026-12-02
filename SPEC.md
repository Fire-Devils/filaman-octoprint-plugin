# FilaMan OctoPrint plugin: specification (v0.1.0)

Plugin for OctoPrint that uses an existing FilaMan server. FilaMan itself is NOT changed, and no FilaMan
driver/plugin exists. All connections go out from OctoPrint. Write everything fresh: do not copy code from
octoprint-spoolman. License AGPL-3.0-or-later. Identifier `filaman`, package `octoprint_filaman`, name "FilaMan",
Python >=3.9,<4, OctoPrint >=1.10 (developed on 2.0.2, `.venv` has it). Only dependency: requests (bundled with OctoPrint).

## FilaMan API (base `<url>/api/v1`, header `Authorization: ApiKey <key>`)
- `GET /spools?page=1&page_size=200&sort_by=id&sort_order=desc` -> `{items,page,page_size,total}`. Archived spools excluded by default.
  Spool: `id, status_id, location_id, lot_number, remaining_weight_g (may be null), initial_total_weight_g, low_weight_threshold_g,
  filament{id, designation, material_type, material_subgroup, diameter_mm, density_g_cm3 (may be null), manufacturer{id,name}|null,
  manufacturer_color_name, colors[{position, display_name_override, color{name, hex_code}|null}]}|null`
- `GET /spools/{id}`; `GET /locations?page=1&page_size=200` -> paginated `{id,name}`
- `POST /spools/{id}/consumptions` `{delta_weight_g: <negative float>, event_at: ISO8601 with tz, note}`. NOT idempotent.
- `POST /spools/{id}/move` `{location_id: int|null, note}`
- `GET /spools/all-events?page=1&page_size=50&sort_by=event_at&sort_order=desc` -> paginated events
  `{id, spool_id|null, event_type, event_at, device_id, source, measured_weight_g, manufacturer_name, manufacturer_color_name, material_type, colors}`.
  Scale weighing = `event_type in (measurement, spool_full)` and `device_id` not null.
Permissions of the API key's user: spools read, spool_events:read, spool_events:create_consumption, spool_events:create_move_location.
URL field accepts with/without trailing slash or `/api/v1`. Configurable TLS verify (default on). Never follow a redirect with a POST
(allow_redirects=False); a 3xx answer is an error. Never log the API key.

## Settings (defaults)
`url ""`, `api_key ""` (restricted path: never sent to non-admins, and settings GET returns masked/empty; saving empty keeps the old key),
`verify_tls true`, `selected_spools {}` (map str(tool) -> spool_id int), `autoset_mode "off"|"confirm"|"auto"` (off), `autoset_tool 0`,
`autoset_interval 5` (2..60), `autoset_device_id null`, `location_id null`, `restore_location true`, `check_before_print true`,
`warn_low_margin_g 0`, `track_usage true`.

## Backend modules
- `client.py` FilaManClient: stateless, thread-safe, timeouts (3, 10), exceptions distinguishing **NotSent** (DNS, refused, connect
  timeout, TLS), **Rejected(status)** (4xx, 3xx), **Uncertain** (read timeout, connection dropped after sending, 5xx). No automatic retries.
- `extrusion.py` ExtrusionCounter: pure Python, no OctoPrint import. Parses sent commands. Modal state is always tracked from EVERY
  command (M82/M83, G90/G91 if g90_influences_extruder, G92 E, G92 without args, G20/G21, M200 D/S volumetric per tool, M221 S/T flow, Tn),
  extrusion is only counted if `count=True`. G0-G3 with E, compact form ("G1X1E2"), lowercase, comments, N-line/checksum, scientific notation.
  Net length per tool in mm of filament (retractions negative). Absolute E position is kept per firmware convention: one shared E position
  across tools (Marlin), unaffected by tool change. NaN/inf ignored. `take()` returns and clears positive
  net per tool; a negative remainder carries to the next take unless `drop_negative(tool)` is called.
- `usage.py` UsageQueue: JSON file in plugin data folder, atomic write (tmp + fsync + os.replace), lock. Entry
  `{id uuid, spool_id, tool, length_mm, created_at, note, state, attempts, next_try, error}`; states `pending`, `sending`, `uncertain`, `failed`.
  Persist `sending` BEFORE the POST. 2xx removes. NotSent -> pending with backoff (5 s doubling to 300 s). 401/403/429 -> pending with backoff
  and error. Other 4xx/3xx -> failed. Uncertain -> `uncertain`, never resent automatically. On load `sending` -> `uncertain`.
  Conversion length->weight happens in the sender: fetch spool, use density/diameter, fallback 1.24 / 1.75; a failed
  fetch is always NotSent. Conversion result finite and >0. User actions per entry: `retry`, `discard`.
  A corrupt file is renamed `*.corrupt-<ts>` and logged, not overwritten.
- `checkpoint`: while a job runs, at most every 15 s and only if changed, write accumulated not-yet-queued lengths with their spool ids
  (atomic). On startup a left-over checkpoint is converted into queue entries and deleted; entry creation and checkpoint
  removal must not be able to double count (use a checkpoint uuid as entry id prefix, queue ignores known ids). Commit
  clears the checkpoint the same way.
- `__init__.py` plugin: hook `octoprint.comm.protocol.gcode.sent`; count only commands whose tags contain `source:file`. Hook must be cheap and
  never raise or do IO/network. Events PrintStarted (reset counter accumulation, not modal state), PrintPaused, PrintDone, PrintFailed,
  PrintCancelled -> commit (tolerate duplicates: Cancelled also fires Failed). Commit resolves the spool per tool via current selection; tools without spool: log + frontend
  notice, dropped. Selecting another spool while usage has accumulated commits to the OLD spool first, under one lock.
  Workers: one sender thread, one autoset poller (only when configured and mode != off), both daemon with clean stop in on_shutdown.
  Reload on settings save. Tools count = current printer profile `extruder.count`, at least 1.
- Autoset: first poll only sets baseline (highest event id). Later events with id > baseline, filter device id if set, newest wins. `auto`: assign to
  `autoset_tool`, unless a print is active (printing/paused), then behave as `confirm`. `confirm`: suggestion `{id, spool, tool, expires_at}` (10 min),
  one at a time, newest replaces. Same spool already in that tool -> no suggestion. Changing url/key resets the baseline.
- Location: if `location_id` set, selecting moves the spool there and remembers its previous location (persisted); deselecting/replacing moves the old spool back if
  `restore_location` and it still is at `location_id`. Move errors never block the selection; show a notice. No move when already there. Network runs in a worker.
- Same spool may not be in two tools: selecting it in B clears it from A.

## Plugin HTTP API (BlueprintPlugin, CSRF protected, base `/plugin/filaman`)
Permissions: hook `octoprint.access.permissions` adds `MANAGE` (default group USER). GET = `STATUS` permission, changes = `PLUGIN_FILAMAN_MANAGE`, `/test` = SETTINGS.
- `GET /state` -> `{configured, connected: bool|null, error: str|null, track_usage, tools:[{tool, spool: Spool|null, spool_id|null, used_mm}], suggestion|null,
  queue:{pending, entries:[entry...]}, check_before_print, warn_low_margin_g}`. No network: uses cache (refreshed by worker every 60 s and after changes).
- `GET /spools?refresh=1` -> `{spools:[Spool]}` all pages, cache 30 s. `GET /locations` -> `{locations:[{id,name}]}`
- `POST /tools/<int>/spool` `{spool_id: int|null}` -> state. Unknown spool -> 404, FilaMan not reachable -> 502, bad tool/body -> 400.
- `POST /suggestion/accept` `{id}`, `POST /suggestion/dismiss` `{id}` -> state (409 when id is outdated)
- `POST /queue/<id>/retry`, `POST /queue/<id>/discard` -> state (404 unknown, 409 when currently sending)
- `GET /requirements` -> `{available: bool, tools:[{tool, length_mm, weight_g|null, spool_id|null, remaining_g|null, ok: bool|null}], problems:[{tool, code, ...}]}`
  for the selected job from OctoPrint file analysis `filament.toolN.length`; codes `no_spool`, `not_enough` (remaining - needed < warn_low_margin_g), `unknown_remaining`.
- `POST /test` `{url, api_key (empty = stored key ONLY if url host/scheme/port equals the stored one), verify_tls}` -> `{ok, code, message}` (codes ok, not_reachable, tls, auth, not_filaman, error).
Slim **Spool**: `{id, name, manufacturer, material, subgroup, color_name, colors:["#rrggbb"], remaining_g|null, initial_g|null, low_threshold_g, location_id|null, lot_number, diameter_mm, density_g_cm3}`.
Errors: `{error:{code,message}}`.
Plugin messages: `{type:"state"}` (frontend reloads /state), `{type:"notice", level:"info|warning|error", code, data}`; codes `usage_no_spool{tool,length_mm}`,
`usage_uncertain{spool_id}`, `usage_failed{spool_id,error}`, `move_failed{spool_id,error}`, `autoset_assigned{tool,spool_id}`, `spool_missing{tool,spool_id}`.
All text shown to users is created in the frontend (translatable).
Spool deleted in FilaMan (404 on refresh): keep selection, notice once.

## Frontend (OctoPrint Knockout/Bootstrap 2, no build step, no external resources)
`static/js/filaman.js`, `static/css/filaman.css`, templates `filaman_sidebar.jinja2`, `filaman_settings.jinja2`, `filaman_modals.jinja2` (generic template).
- Sidebar: per tool colour swatch (multi colour gradient), name, material, remaining, change/remove button; connection state; queue notice with retry/discard for
  uncertain/failed entries, clearly warning that retry of an uncertain one can book twice; autoset suggestion with accept/dismiss.
- Spool modal: search over all visible fields, sort, id, manufacturer, material, colour, remaining, location, lot; refresh button. Usable with 1000 spools.
- Pre-print check: wraps `printerStateViewModel.print` when `check_before_print`; on problems a confirm dialog (print anyway/cancel). If the
  request fails or takes >5 s, print normally. Never wrap twice; keep resume/pause/restart behaviour unchanged.
- Settings: all settings, connection test, location dropdown, hint on required permissions and that SD printing is not tracked.
- Escape everything: spool texts are untrusted (text bindings, never html; PNotify text escaped). Colours only if `#[0-9a-f]{6}`.
- Works with dark themes and touch UI; buttons disabled without MANAGE permission; keyboard/aria labels.
- All strings through `gettext` / `_()`; German translation in `octoprint_filaman/translations/de/LC_MESSAGES/messages.{po,mo}` (informal "du").

## Changes after review (override the text above)
- Counting depends only on `track_usage` and tag `source:file`; PrintStarted resets nothing. Modal state resets on Connecting/Disconnected/PrinterReset.
- POST: only certificate verification errors are NotSent, other TLS errors are Uncertain. A 2xx POST with an unreadable body counts as done.
- 404 on the spool fetch in the sender -> `failed` (`http_404`). Failed checkpoint recovery is kept as `checkpoint.json.recovery-<ts>`.
- Autoset baseline is renewed after off/on and after poll gaps of more than 10 minutes.
- Pre-print check uses `onBeforePrintStart`; `GET /requirements?origin=&path=` checks a specific local file.
- Changing the FilaMan address or switching off TLS verification without a new key clears the stored key; `/test` uses the stored key only for the stored address and never with weaker TLS verification.

## Changes in 0.2.0
- `POST /locations/lookup` `{url, api_key, verify_tls}` -> `{locations:[{id,name}]}` (SETTINGS permission). Lets the settings dialog load locations from the typed, not yet saved values.
- `POST /locations/create` `{url, api_key, verify_tls, name}` -> `{location:{id,name}, created}` (SETTINGS). Name stripped, 1..100 chars (else 400 `bad_request`). A location with the same name (case-insensitive) is returned with `created:false` instead of creating a duplicate. Invalidates the locations cache. Needs `locations:create` for the API key user.
- Both use the credential rules of `/test` (one shared helper): an empty key uses the stored key only for the stored server and never with weaker TLS verification. The client has `create_location(name)`.
- Settings dialog: "Load locations" button (also run after a successful connection test), "New location" input with "Create" button, "Read tools" button with status text (tool count from the OctoPrint printer profile extruder count). Permission hint mentions creating locations.
- German translations added.
