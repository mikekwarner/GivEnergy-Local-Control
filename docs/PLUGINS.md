# GivEnergy Local Control — External Plugin Guide (`v3.0.0+`)

> **Audience:** Human developers & AI coding agents building out-of-tree hardware integrations for **GivEnergy Local Control**.

Plugins extend the FastAPI backend and Web Dashboard **without modifying the GivEnergy repository**. When no plugins are present, GivEnergy runs with zero extra UI, routes, or background tasks.

---

## Quick Start (TL;DR)

1. Create a folder `<plugins_dir>/<plugin_id>/` (e.g. `data/plugins/my_plugin/` or in a separate repo pointed to by `GIVENERGY_PLUGINS_DIR`).
2. Add `plugin.json` (required) + `backend.py` (optional) + `widget.js` (optional).
3. Restart GivEnergy and verify at `GET /api/plugins`.

```text
<plugins_dir>/
└── my_plugin/
    ├── plugin.json    # Manifest (required)
    ├── backend.py     # FastAPI routes + lifecycle hooks (optional)
    └── widget.js      # Dashboard UI module (optional)
```

---

## Rules & Constraints (Important for AI Agents & Contributors)

- **Keep plugins out of `givenergy_web/`:** Never edit core GivEnergy files to add personal hardware. All plugin code lives in `<plugins_dir>/<plugin_id>/`.
- **Plugin discovery paths (in priority order):**
  1. `GIVENERGY_PLUGINS_DIR` environment variable (recommended for separate-repo development)
  2. `<data_dir>/plugins/` (default; `data/` is gitignored and preserved across upgrades)
- **Ignored folders:** Directories starting with `.` or `_`, or lacking `plugin.json`, are skipped.
- **Packaged `.exe` dependency rule:** `GivEnergyService.exe` (PyInstaller) only bundles Python's standard library + GivEnergy's `requirements.txt` (`fastapi`, `pydantic`, `uvicorn`, etc.).
  - **Do:** Use stdlib (`urllib.request`, `json`, `asyncio.to_thread`) in `backend.py` to talk to a local sidecar service, **or** run GivEnergy from a source `.venv` with your extra packages installed.
  - **Do not:** `import` unbundled third-party hardware libraries inside `backend.py` if you expect the plugin to run inside `GivEnergyService.exe`.
- **Fault isolation:** A broken `plugin.json`, import error, or `start()` exception sets `loaded: false` and `error` in `/api/plugins` without crashing GivEnergy.

---

## 1. Manifest Contract (`plugin.json`)

```json
{
  "id": "my_plugin",
  "name": "My Hardware",
  "version": "1.0.0",
  "description": "Monitors external hardware.",
  "slot": "dashboard_card",
  "tab_label": "My Hardware",
  "entry_js": "widget.js",
  "backend": "backend.py",
  "enabled": true
}
```

| Key | Type | Default | Constraints / Notes |
| :--- | :--- | :--- | :--- |
| `id` | `string` | folder name | Must match `^[a-z0-9][a-z0-9_-]{0,63}$`. Must be unique. |
| `name` | `string` | `id` | Display name. |
| `version` | `string` | `"1.0.0"` | Semver string. |
| `description` | `string` | `""` | Shown in `/api/plugins`. |
| `slot` | `enum` | `"tab"` | `"tab"` (own top-level tab inserted between Historic Analytics and Solar Forecast), `"history_card"` (Historic Analytics tab), or `"costs_card"` (Electricity Costs tab). |
| `slots` | `string[]` | `[slot]` | Optional array of any of the above slots (mounts into all listed slots; `mount(el, sdk, slotName)` receives the slot). |
| `tab_label` | `string` | `name` | Tab button label when `slot == "tab"`. |
| `entry_js` | `string \| null` | `null` | Relative path inside plugin dir; served at `/plugins/<id>/<entry_js>`. |
| `backend` | `string` | `"backend.py"` | Relative path inside plugin dir. |
| `enabled` | `boolean` | `true` | If `false`, plugin is completely skipped. |

---

## 2. Backend Contract (`backend.py`)

GivEnergy mounts your routes under **`/api/plugins/<id>`**. All routes automatically inherit GivEnergy's Bearer token authentication (`funnel_bearer_auth_middleware`) for remote access.

### Supported Entry Points

Option A (recommended) — define `register`:
```python
from pathlib import Path
from fastapi import APIRouter, Request

def register(router: APIRouter, plugin_dir: Path) -> None:
    @router.get("/status")
    async def status(request: Request) -> dict:
        ctx = request.app.state.ctx  # AppContext (created during lifespan)
        return {
            "ok": True,
            "property": ctx.property_config.property_name,
            "plugin_dir": str(plugin_dir),
        }
```
*(1-argument `register(router)` and module-level `router = APIRouter()` are also supported.)*

### Optional Lifecycle & Data Interrogation Hooks

```python
async def start(ctx) -> None:
    """Called during FastAPI lifespan startup (sync or async)."""

async def stop(ctx) -> None:
    """Called during FastAPI lifespan shutdown (sync or async)."""

async def health(ctx) -> dict:
    """Optional sidecar/hardware health check surfaced at GET /api/plugins/health."""
    return {"ok": True, "detail": "Connected"}

async def get_historic_series(start_epoch: int, end_epoch: int, resolution_s: int = 60) -> list[dict]:
    """Optional Watt series overlaid onto Historic Analytics (histPowerCanvas)."""
    return [{"id": "total", "label": "My Hardware", "color": "#38BDF8", "points": [{"epoch": start_epoch, "w": 120.0}]}]

async def get_daily_energy(start_date: str | None, end_date: str | None) -> list[dict]:
    """Optional daily kWh breakdown surfaced on the Electricity Costs tab."""
    return [{"date_str": "2026-12-06", "items": [{"id": "total", "label": "My Hardware", "kwh": 1.45}]}]

async def get_daily_costs(ctx, start_date: str | None, end_date: str | None) -> dict:
    """Optional daily cost interface surfaced on the Total Costs tab."""
    return {
        "label": "Gas",
        "additive_to_total": True,  # False = subset of electricity; True = added to daily total
        "days": [{"date_str": "2026-12-06", "cost_gbp": 1.85, "kwh": 24.0}],
    }
```

*(If your plugin does not define custom `/config` routes, GivEnergy automatically provides `GET` and `POST /api/plugins/<id>/config` backed by `<plugin_dir>/config.json`.)*

> [!NOTE]
> `request.app.state.ctx` is populated inside `lifespan()`, **not** during `register()`. Access `ctx` inside route handlers or `start(ctx)`/`stop(ctx)`. Read-only `ctx.db` helpers (`get_intraday_series(date_str)`, `get_range_series(days, end_date)`, `get_daily_summaries(limit)`) and `givenergy_web.tariffs.get_current_rates(ctx.tariff_config, ctx.tariff_cache)` are available for correlating external data with inverter history and tariffs.

---

## 3. Frontend Contract (`widget.js`)

Static files inside `<plugin_dir>` are served at `/plugins/<id>/<file_path>` (path traversal outside `<plugin_dir>` returns `404`).

Register your module on `window.GivPlugins.<id>`:

```javascript
(function () {
  window.GivPlugins = window.GivPlugins || {};

  window.GivPlugins.my_plugin = {
    mount(containerEl, sdk) {
      containerEl.innerHTML = `
        <div class="panel">
          <div class="panel-header">
            <div class="panel-title">My Hardware</div>
            <span class="pill ok" id="mp-pill">Ready</span>
          </div>
          <div id="mp-val">Waiting for telemetry…</div>
        </div>
      `;

      const valEl = containerEl.querySelector('#mp-val');
      sdk.onTelemetry((snapshot) => {
        const totalDemandW = Number(snapshot?.inverter?.p_load_demand || 0);
        const evcW = snapshot?.ev_charger?.present
          ? Number(snapshot.ev_charger.charge_power_w || snapshot.ev_charger.power_w || 0)
          : 0;
        const houseOnlyW = Math.max(0, totalDemandW - evcW);
        valEl.textContent = `House Load: ${houseOnlyW} W`;
      });
    },

    onActivate() {
      // Optional: called when the Plugins tab or this plugin's own tab is selected
    },

    unmount() {
      // Optional: cleanup timers/listeners before re-mount
    }
  };
})();
```

### `sdk` API & Common Telemetry Fields

| Member | Type / Signature | Description |
| :--- | :--- | :--- |
| `sdk.plugin` | `object` | Entry from `GET /api/plugins`. |
| `sdk.apiBase` | `string` | `"/api/plugins/<id>"`. |
| `sdk.getLatestTelemetry()` | `() => object \| null` | Latest snapshot payload (or `null`). |
| `sdk.onTelemetry(cb)` | `(cb: (snapshot) => void) => () => void` | Subscribes to live WebSocket/REST snapshots; returns an unsubscribe function. |
| `sdk.getConfig()` | `() => Promise<object>` | Reads `/api/plugins/<id>/config`. |
| `sdk.saveConfig(cfg)` | `(cfg: object) => Promise<object>` | Persists `/api/plugins/<id>/config`. |
| `sdk.getHistory(mode, params)` | `(mode, params?) => Promise<object>` | Queries `/api/history/intraday`, `range`, or `daily`. |
| `sdk.renderMultiLineChart(...)` | `function` | GivEnergy's native canvas multi-line chart renderer. |
| `sdk.ui.renderTable(el, opts)` | `(el, {columns, rows, footerRow?, emptyText?}) => void` | Renders a native `.data-table` inside `el`. |

Common `snapshot` paths:
- `snapshot.inverter.p_load_demand` (`number`, W — includes EV charger if active)
- `snapshot.inverter.p_pv_total` (`number`, W)
- `snapshot.inverter.p_battery` (`number`, W)
- `snapshot.inverter.p_grid_out` (`number`, W)
- `snapshot.ev_charger.present` (`boolean`), `snapshot.ev_charger.charge_power_w` (`number`, W)

Built-in CSS classes available in `index.html`: `.panel`, `.panel-header`, `.panel-title`, `.panel-sub`, `.pill` (`.ok` / `.warn`), `.btn`, `.data-table-wrap`, `.data-table`, `.chart-tooltip`.

---

## 4. Discovery & Verification

Query `GET /api/plugins` to inspect loaded plugins and errors:

```json
{
  "ok": true,
  "plugins_dir": "D:\\Development\\GivEnergy Plugins",
  "plugins": [
    {
      "id": "my_plugin",
      "name": "My Hardware",
      "version": "1.0.0",
      "description": "Monitors external hardware.",
      "slot": "dashboard_card",
      "slots": ["dashboard_card"],
      "tab_label": "My Hardware",
      "enabled": true,
      "entry_js_url": "/plugins/my_plugin/widget.js",
      "loaded": true,
      "error": null
    }
  ]
}
```

Additional management & interrogation endpoints:
- `GET /api/plugins?include_disabled=true` — Includes disabled plugins (`enabled: false`).
- `GET /api/plugins/health` — Runs optional `health(ctx)` hooks.
- `GET /api/plugins/historic-series?start_epoch=...&end_epoch=...` — Queries `get_historic_series`.
- `GET /api/plugins/daily-energy` — Queries `get_daily_energy` + active import rate.
- `GET /api/plugins/daily-costs` — Queries `get_daily_costs` and aggregates `additive_cost_gbp` vs `subset_cost_gbp` by date for **Total Costs**.
- `POST /api/plugins/<id>/enabled` (`{"enabled": true|false}`) — Toggles `plugin.json` `enabled`.
- `POST /api/plugins/install` (raw `.zip` body) — Installs a packaged plugin archive into `<plugins_dir>/<id>/`.

Run GivEnergy's plugin test suite:
```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -v
```
