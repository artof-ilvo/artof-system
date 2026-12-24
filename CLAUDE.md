# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Django web app ("system add-on") of the [ARTOF](https://artof-ilvo.github.io) agricultural robot. It runs on the robot itself (Docker, `--network=host`) and is the operator UI: field/traject editing on a map, live robot status, navigation/hitch settings, and an admin section for processes, addons, implements and Redis variables.

Almost all domain logic lives in the external package **`artof_utils`** (installed in `.venv`, source under `.venv/lib/python3.12/site-packages/artof_utils/`): `robot_manager`, `redis_server`, `Field`/`Fields`, traject/polygon helpers, implement manager, paths. This repo is mostly views, consumers and templates around it. Read that package when you need data shapes (e.g. `Field.context`, `RobotManager.status()`/`context()`).

## Commands

The app needs a running Redis (RedisJSON) and an `ILVO_PATH` directory (normally `/var/lib/ilvo`, holding `settings.json`, `config.json`, `types.json`, `field/`, `implement/`).

```bash
# Dev server (daphne is in INSTALLED_APPS, so runserver is ASGI and serves the websockets)
ILVO_PATH=/var/lib/ilvo DEBUG=1 .venv/bin/python manage.py runserver 0.0.0.0:8000

# Production-like (what the Docker image runs: gunicorn + uvicorn worker, ilvo.asgi:application)
ILVO_PATH=/var/lib/ilvo DEBUG=0 .venv/bin/daphne -b 127.0.0.1 -p 8000 ilvo.asgi:application

.venv/bin/python manage.py check
.venv/bin/python manage.py test app_core          # single app
.venv/bin/python manage.py test app_core.tests.FileFieldFormTest.test_accepts_several_files
```

Shapefile tests write field data, so run them against a copy of the ILVO directory (they refuse to run on `/var/lib/ilvo`):

```bash
cp -r /var/lib/ilvo /tmp/ilvo-test
ILVO_PATH=/tmp/ilvo-test .venv/bin/python manage.py test app_core.test_shapefiles
```

Shapes are saved through `app_core/utils/shapefiles.py`: uploads are stored as the uploaded GeoDataFrame (attributes and projected CRS kept), and coordinate-based edits go through `preserving_attributes()`, because `artof_utils`' `Shapefile.update(coordinates)` writes geometry only. Task features carry a per-feature attribute (`TASK_ATTRIBUTES` there): `rate` (float, default 100) for continuous/cardan and `routine` (int, default 1) for discrete/intermittent. Defaults are written when a task is saved; the field-edit page edits them through `core:field_edit_task_attribute` (`static/js/pages/task-attributes.js`).

`app_system/tests.py` (implement editor) also writes files and needs `ILVO_PATH` set to such a copy.

There is no linter or JS build configured.

Docker: `docker build -t axelwillekens/artof-system:sqat .` and run with `--network=host -v /var/lib/ilvo:/var/lib/ilvo`. CI (`.github/workflows/ci.yml`) only builds and pushes the image (tag `dev` and version/`latest`).

## Architecture

- **`ilvo/`** – project: settings, `urls.py` (`/core/` → `app_core`, `/system/` → `app_system`, `/` redirects to the field page), `routing.py` + `consumers.py` for websockets, `filters.py` (`split` template filter, loaded as `filters`).
- **`app_core`** – operator app (namespace `core`): field list/edit, map page, settings. Views are function-based and call `robot_manager` / `Field`; many actions are GET links that do the change and redirect or re-render a full page.
- **`app_system`** – admin (namespace `system`): JSON editor for config.json/types.json/processes/addons (`templates/system/editor.html`, `static/js/components/json-editor.js`), Redis variable monitor. `edit_settings` only accepts the files in `SETTINGS_FILES`.
  - `settings.json` has a form editor too (`templates/system/platform_edit.html`, `static/js/pages/platform-editor.js`, preview `static/js/components/platform-preview.js`). Fields bind through `data-path` / `data-key` + `data-type` attributes (documented at the top of `platform-editor.js`). Saving validates with `PlatformSettings` but writes the posted JSON as is, so keys outside the schema (e.g. `gps.antenna_rotation`) are kept.
  - Addons have a form editor too (`templates/system/addon_edit.html`, `static/js/pages/addon-editor.js`). It edits only the configuration (`Name`, `AutoStart`, `DockerRegistry`, `DockerConfig`); the runtime keys the system manager maintains (`ADDON_RUNTIME_KEYS` in `app_system/views.py`) are kept from Redis on save. `_validate_addon` refuses what crashes `ilvo-system-manager` (artof-core `IlvoAddon`): a missing `DockerConfig.Image` throws in its constructor, and an image Docker cannot find (404) or a container-name conflict (409) makes `createContainer` retry itself until the stack overflows. Renaming is refused because the manager keeps the old addon in memory. The manager also only uses a changed configuration after it restarts and the addon is updated (↻). The addon tests replace `AddonManager` with a fake, so they never write the live `system` key.
  - Hitches: the name is a fixed list (`HitchName` in artof-utils ≥ 0.0.4: FF, FB, RB, R, L, RF) and must also exist in `config.json` as `plc.control.hitch_<lower>` and `plc.monitor.hitch_<lower>` (`_config_hitch_names()`; saving refuses other names, because artof-core would throw `RedisNoSuchVariableException`). Hitches have no `id` any more (artof-core ignores it); the form keeps an existing id untouched so robots still running an older artof-core keep loading settings.json.
  - The form editors share the Form | JSON toggle (`static/js/components/editor-modes.js`) and the SVG helpers (`static/js/lib/svg-drawing.js`).
  - Implements have their own editor (`system:implement_edit`, `templates/system/implement_edit.html`, `static/js/pages/implement-editor.js`): a form or JSON mode (toggle, remembered in localStorage) on one implement object, posted as JSON in `data` and validated server-side with `artof_utils`' `Implement` (bad JSON/schema/name re-renders with the error; renames remove the old file). `static/js/components/implement-preview.js` draws a top and side view in the `settings.json` GPS frame, computed as artof-core does: hitch T → hitch link_length → section link_length → section T, `repeats` copies shifted `i·offset` along x, footprint `±width/2` × `[-down, up]`. Axes: +x right, +y forward, +z up.
- **Agent access** (`app_system/agent/`, tab `system:agent`, MCP endpoint `/mcp` in `mcp.py`): optional, off by default. Agents only read or file proposals (`tools.py`: `plan_*` validates, `apply_*` writes); `proposals.approve()` is the only way to apply one (new fields and implements included) and needs the operator PIN, unchanged starting values and `safety.check()` (heartbeat, no auto mode, standstill; every unknown counts as unsafe). Keep it that way: no tool may write directly, and never add driving, auto mode, hitch movement or raw Redis writes. The proposals card (`components/agent_proposals.html`, `static/js/components/agent-proposals.js`) is on the Agent tab of the app (`core:agent`); the admin tab has access, permissions, connecting, test and log. ARTOF calls no AI model itself: users link it as an MCP server in their own AI tool. Files are in `<ILVO_PATH>/agent/`. Tests: see the top of `app_system/test_agent.py` (needs a throwaway Redis).
- **Websockets** (`ilvo/consumers.py`): `CustomConsumer` pushes `get_data()` every 200 ms to each client. `/ws/status/` → `robot_manager.status()` (status bar + notifications), `/ws/robot/` → `robot_manager.context()` (robot pose, hitches, implements, controller info; also receives `{command, value}` drive commands), `/ws/redis/` → all Redis variables (monitor page).
- **Static files** are served by the ASGI app itself (`ilvo/asgi.py` wraps Django in `ASGIStaticFilesHandler`, also with `DEBUG=0`, adding `Cache-Control: no-cache`), so there is no collectstatic step or separate web server.

### Frontend

Server-rendered Django templates + Bootstrap 5 + Leaflet (plugins: rotate-map, polylineDecorator, leaflet-draw), loaded from CDNs. No jQuery and no build step: JavaScript is native ES modules in `static/js/`, loaded with `<script type="module" src="{% static ... %}">`.

- `templates/app/base.html` and `templates/system/base.html` load `static/js/pages/app-base.js` / `system-base.js` (status websocket, status bar, notification toast, generic form controls). Each page then loads its own module from `static/js/pages/`.
- Conventions that keep templates free of inline JS:
  - Server data goes to JS via `{{ value|json_script:"id" }}` and `readJSON("id")` (e.g. `field_data`, added to the context by `with_field_data()` in `app_core/views.py`; don't `JSON.parse` the `field_json` string in a template).
  - Endpoint URLs come from the element that uses them (`form.action`, `data-*-url` attributes).
  - Reusable components in `templates/components/` are wired up through data attributes handled by `static/js/components/form-controls.js` (`data-stepper` + `data-step`, `data-autosubmit`, range `data-label`).
  - POSTs go through `static/js/lib/http.js`, which takes the CSRF token from `<meta name="csrf-token">`; websockets use `LiveSocket` (`static/js/lib/live-socket.js`).
  - Feedback: `showToast()` / `showError()` (`static/js/components/toast-stack.js`) for request results, `withBusy(button, promise)` (`lib/dom.js`) for spinners on fetch actions, `data-busy` on forms that navigate away, `data-confirm="Question?"` (+ optional `data-confirm-label`) on destructive forms (`components/confirm-dialog.js`). `NotificationToast` is only for robot notifications, since closing it acknowledges them on the server.
- Styling: light theme only. All colours, radii and shadows are tokens in `:root` of `static/css/app.css` (brand colour `--brand`), which also overrides Bootstrap's CSS variables; prefer those tokens and the existing classes (`page-header`, `card` + `table-modern table-cards` with `data-label` cells for phone layouts, `btn-ghost btn-icon` row actions, `section-toggle` collapsible sections, `segmented` radio groups, `floating-panel` map controls) over new one-off styles. Shared `<head>` assets and the toast/confirm overlays live in `templates/components/head_assets.html` and `overlays.html`.
- Map code shared by the map and field-edit pages is in `static/js/map/` (`createMap` persists the view in sessionStorage, `RobotLayer` draws the `/ws/robot/` data, `field-layers.js` draws traject/geofence/tasks).
- Map page editing (`static/js/pages/map/`): `ShapeEdit` holds `server` / `accepted` / `preview` geometry of the selected shape. Traject and polygon operations are computed server-side (`core:map_edit_traject_operation`, `core:map_edit_polygon_operation`) and shown as a dashed preview; check buttons accept, the upload form posts `accepted`. Traject `reverse` returns nested paths, all other operations a single path that the client wraps in `[...]`.
- Coordinates: geometries carry both projected coordinates (`xy`, `paths`, `rings`, `points` in the field's UTM CRS) and `latlng` (WGS84) for Leaflet.
- As-applied sessions: the Redis flag `pc.as_applied.record` is switched on/off by the task-map addon when the robot enters/leaves auto mode (`artof_utils.as_applied.AutoModeRecording`); outside auto mode the map toolbar's record toggle sets it (`core:map_as_applied_record` refuses with 409 in auto mode). The separate **task-map addon** (`~/Documents/artof/addons/taskmap-addon`, `taskmap` in `system.ilvoAddons`) records and refreshes `pc.as_applied.heartbeat` (the pages' "addon running" check) and `pc.as_applied.session`. A session is a folder `field/<field>/as_applied/<YYYYmmdd-HHMMSS>/` with `sections.gpkg` (swept section polygons, rate) and `points.gpkg` (`robot.ref.state` point + all Redis variables as columns); format, reading and writing live in `artof_utils.as_applied`.
  - Map tab (`static/js/pages/map/as-applied-panel.js`): draws the sections of the latest/running session live from `core:map_as_applied` (`?session=&skip=`).
  - Applied tab (`core:applied`, `static/js/pages/applied-page.js`, filter/summary logic in `app_core/utils/applied.py`): pick field, session and layer, colour by and filter on any attribute. Filtering is server-side (`core:applied_features` reads only the colour and filter columns, the points layer has ~270); a clicked feature's attributes come from `core:applied_feature`. The traject is its own layer behind the "Show traject" switch (remembered in localStorage, like the last field, its recording, the layer and per layer the colour and filters: `applied-view`, `ViewState`; opening the page without `?field=` goes to the remembered field), and the colour attribute is picked and filters are added through a search list over the layer's attributes (`AttributePicker`). "Delete all recordings" (`core:applied_delete`, POST `field`) removes the field's whole `as_applied/` folder after a dialog that offers the field download first; it is refused (409) while recording into the current field.

## Gotchas

- `app_core/views.py`, `app_core/urls.py` and `ilvo/consumers.py` use CRLF line endings; preserve them when editing.
- With `DEBUG=0` Django caches templates: restart the server after editing templates before checking the result.
- `.gitignore` patterns are root-anchored for `/lib/`; a bare `lib/` would ignore `static/js/lib/`.
- Never write an empty string to a Redis variable that artof-core reads (everything in `config.json`): its vendored redis-cpp client (before the fix in `include/ThirdParty/redis-cpp/resp/deserialization.h`) leaves the CRLF of `$0` in the stream, and the next reply fails with `get_mark Bad input format`, which aborts `ilvo-system-manager` at startup. Use a placeholder such as `-` (as `pc.as_applied.session` does).
- Several endpoints write to the live robot (navigation state, simulation, hitch/navigation settings, monitor edits, map uploads). Be careful when exercising the UI against a real robot's Redis.
