"""Generic external plugin discovery, routing, static serving, and lifecycle manager."""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import io
import logging
import json
import re
import shutil
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

logger = logging.getLogger("givenergy.plugins")

_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
VALID_SLOTS = ("dashboard_card", "tab", "history_card", "costs_card")


class PluginEnabledRequest(BaseModel):
    enabled: bool


@dataclass
class LoadedPlugin:
    id: str
    name: str
    version: str
    description: str
    slot: str
    tab_label: str
    plugin_dir: Path
    slots: list[str] = field(default_factory=lambda: ["dashboard_card"])
    enabled: bool = True
    entry_js: str | None = None
    module: ModuleType | None = None
    error: str | None = None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "slot": self.slot,
            "slots": list(self.slots),
            "tab_label": self.tab_label,
            "enabled": self.enabled,
            "entry_js_url": f"/plugins/{self.id}/{self.entry_js}" if self.entry_js and not self.error and self.enabled else None,
            "loaded": self.enabled and self.error is None,
            "error": self.error,
        }


def _safe_relative_path(base_dir: Path, rel: str) -> Path | None:
    """Resolve a relative path inside base_dir, rejecting traversal or absolute paths."""
    if not rel or Path(rel).is_absolute():
        return None
    base_resolved = base_dir.resolve()
    target = (base_resolved / rel).resolve()
    try:
        target.relative_to(base_resolved)
    except ValueError:
        return None
    return target


async def _maybe_await(result: Any) -> Any:
    if inspect.isawaitable(result):
        return await result
    return result


class PluginManager:
    """Discovers and manages external plugins from a configurable directory."""

    def __init__(self, plugins_dir: Path) -> None:
        self.plugins_dir = plugins_dir
        self.plugins: list[LoadedPlugin] = []
        self.disabled_plugins: list[LoadedPlugin] = []
        self._by_id: dict[str, LoadedPlugin] = {}

    def discover_and_register(self, fastapi_app: FastAPI) -> None:
        """Scan plugins_dir, mount plugin routers/assets, and register /api/plugins."""
        self.plugins.clear()
        self.disabled_plugins.clear()
        self._by_id.clear()

        if self.plugins_dir.exists() and self.plugins_dir.is_dir():
            for child in sorted(self.plugins_dir.iterdir(), key=lambda p: p.name.lower()):
                if not child.is_dir() or child.name.startswith((".", "_")):
                    continue
                manifest_path = child / "plugin.json"
                if not manifest_path.is_file():
                    continue
                plugin = self._load_single_plugin(child, manifest_path, fastapi_app)
                if plugin is not None:
                    if plugin.enabled:
                        self.plugins.append(plugin)
                        self._by_id[plugin.id] = plugin
                    else:
                        self.disabled_plugins.append(plugin)

        @fastapi_app.get("/api/plugins")
        async def list_plugins(include_disabled: bool = Query(default=False)) -> dict[str, Any]:
            items = [p.to_public_dict() for p in self.plugins]
            if include_disabled:
                items.extend(p.to_public_dict() for p in self.disabled_plugins)
            return {
                "ok": True,
                "plugins_dir": str(self.plugins_dir),
                "plugins": items,
            }

        @fastapi_app.get("/api/plugins/health")
        async def plugins_health(request: Request) -> dict[str, Any]:
            ctx = getattr(request.app.state, "ctx", None)
            results: dict[str, Any] = {}
            for p in self.plugins:
                if p.error or p.module is None:
                    results[p.id] = {"ok": False, "detail": p.error or "Not loaded"}
                    continue
                health_fn = getattr(p.module, "health", None)
                if callable(health_fn):
                    try:
                        res = await _maybe_await(health_fn(ctx))
                        results[p.id] = res if isinstance(res, dict) else {"ok": bool(res), "detail": ""}
                    except Exception as exc:
                        results[p.id] = {"ok": False, "detail": str(exc)}
                else:
                    results[p.id] = {"ok": True, "detail": "Loaded"}
            return {"ok": True, "health": results}

        @fastapi_app.get("/api/plugins/historic-series")
        async def plugins_historic_series(
            start_epoch: int = Query(...),
            end_epoch: int = Query(...),
            resolution_s: int = Query(default=60, ge=10, le=3600),
        ) -> dict[str, Any]:
            series: list[dict[str, Any]] = []
            for p in self.plugins:
                if p.error or p.module is None:
                    continue
                fn = getattr(p.module, "get_historic_series", None)
                if not callable(fn):
                    continue
                try:
                    sig = inspect.signature(fn)
                    if len(sig.parameters) >= 3:
                        raw = await _maybe_await(fn(start_epoch, end_epoch, resolution_s))
                    else:
                        raw = await _maybe_await(fn(start_epoch, end_epoch))
                    if isinstance(raw, list):
                        for item in raw:
                            if isinstance(item, dict) and isinstance(item.get("points"), list):
                                series.append({"plugin_id": p.id, "plugin_name": p.name, **item})
                except Exception as exc:
                    logger.warning("Plugin '%s' get_historic_series failed: %s", p.id, exc)
            return {"ok": True, "series": series}

        @fastapi_app.get("/api/plugins/daily-energy")
        async def plugins_daily_energy(
            request: Request,
            start_date: str | None = Query(default=None),
            end_date: str | None = Query(default=None),
        ) -> dict[str, Any]:
            ctx = getattr(request.app.state, "ctx", None)
            days: list[dict[str, Any]] = []
            for p in self.plugins:
                if p.error or p.module is None:
                    continue
                fn = getattr(p.module, "get_daily_energy", None)
                if not callable(fn):
                    continue
                try:
                    raw = await _maybe_await(fn(start_date, end_date))
                    if isinstance(raw, list):
                        for item in raw:
                            if isinstance(item, dict):
                                days.append({"plugin_id": p.id, "plugin_name": p.name, **item})
                except Exception as exc:
                    logger.warning("Plugin '%s' get_daily_energy failed: %s", p.id, exc)

            import_rate_p = 0.0
            currency_symbol = "£"
            if ctx is not None and getattr(ctx, "tariff_config", None) is not None:
                try:
                    from givenergy_web.tariffs import get_current_rates

                    rates = await asyncio.to_thread(get_current_rates, ctx.tariff_config, ctx.tariff_cache)
                    import_rate_p = float(rates.get("import_rate_p") or 0.0)
                    currency_symbol = str(rates.get("currency_symbol") or "£")
                except Exception:
                    try:
                        imp = ctx.tariff_config.import_tariff
                        import_rate_p = float(getattr(imp, "flat_rate_p", 0.0) or 0.0)
                        currency_symbol = str(getattr(ctx.tariff_config, "currency_symbol", "£") or "£")
                    except Exception:
                        pass

            return {
                "ok": True,
                "days": days,
                "import_rate_p": import_rate_p,
                "currency_symbol": currency_symbol,
            }

        @fastapi_app.get("/api/plugins/daily-costs")
        async def plugins_daily_costs(
            request: Request,
            start_date: str | None = Query(default=None),
            end_date: str | None = Query(default=None),
        ) -> dict[str, Any]:
            ctx = getattr(request.app.state, "ctx", None)
            plugin_entries: list[dict[str, Any]] = []
            by_date: dict[str, dict[str, Any]] = {}

            for p in self.plugins:
                if p.error or p.module is None:
                    continue
                fn = getattr(p.module, "get_daily_costs", None)
                if not callable(fn):
                    continue
                try:
                    sig = inspect.signature(fn)
                    n_params = len(sig.parameters)
                    if n_params >= 3:
                        raw = await _maybe_await(fn(ctx, start_date, end_date))
                    elif n_params >= 1:
                        raw = await _maybe_await(fn(ctx))
                    else:
                        raw = await _maybe_await(fn())
                except Exception as exc:
                    logger.warning("Plugin '%s' get_daily_costs failed: %s", p.id, exc)
                    continue

                if isinstance(raw, dict):
                    default_label = str(raw.get("label") or p.name or p.id)
                    default_add = bool(raw.get("additive_to_total", False))
                    raw_days = raw.get("days") or []
                elif isinstance(raw, list):
                    default_label = str(p.name or p.id)
                    default_add = False
                    raw_days = raw
                else:
                    continue

                norm_days: list[dict[str, Any]] = []
                plugin_label = default_label
                plugin_additive = default_add
                for d in raw_days:
                    if not isinstance(d, dict) or not d.get("date_str"):
                        continue
                    ds = str(d["date_str"])
                    cost = round(float(d.get("cost_gbp") or 0.0), 4)
                    kwh = round(float(d.get("kwh") or 0.0), 3) if d.get("kwh") is not None else None
                    lbl = str(d.get("label") or default_label)
                    add = bool(d.get("additive_to_total", default_add))
                    plugin_label = lbl
                    plugin_additive = add
                    norm_days.append(
                        {
                            "date_str": ds,
                            "label": lbl,
                            "cost_gbp": cost,
                            "kwh": kwh,
                            "additive_to_total": add,
                        }
                    )
                    bucket = by_date.setdefault(
                        ds, {"additive_cost_gbp": 0.0, "subset_cost_gbp": 0.0, "items": []}
                    )
                    if add:
                        bucket["additive_cost_gbp"] = round(bucket["additive_cost_gbp"] + cost, 4)
                    else:
                        bucket["subset_cost_gbp"] = round(bucket["subset_cost_gbp"] + cost, 4)
                    bucket["items"].append(
                        {
                            "plugin_id": p.id,
                            "label": lbl,
                            "cost_gbp": cost,
                            "kwh": kwh,
                            "additive_to_total": add,
                        }
                    )

                plugin_entries.append(
                    {
                        "plugin_id": p.id,
                        "plugin_name": p.name,
                        "label": plugin_label,
                        "additive_to_total": plugin_additive,
                        "days": norm_days,
                    }
                )

            return {"ok": True, "plugins": plugin_entries, "by_date": by_date}

        @fastapi_app.post("/api/plugins/{plugin_id}/enabled")
        async def set_plugin_enabled(plugin_id: str, payload: PluginEnabledRequest) -> dict[str, Any]:
            if not _PLUGIN_ID_RE.match(plugin_id):
                raise HTTPException(status_code=400, detail="Invalid plugin id")
            pdir = self.plugins_dir / plugin_id
            manifest_path = pdir / "plugin.json"
            if not manifest_path.is_file():
                raise HTTPException(status_code=404, detail="Plugin not found")
            try:
                raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("Invalid plugin.json")
                raw["enabled"] = bool(payload.enabled)
                manifest_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
            except Exception as exc:
                raise HTTPException(status_code=500, detail=f"Failed to update plugin.json: {exc}") from exc
            return {"ok": True, "id": plugin_id, "enabled": bool(payload.enabled), "restart_required": True}

        @fastapi_app.post("/api/plugins/install")
        async def install_plugin_zip(request: Request) -> dict[str, Any]:
            raw_bytes = await request.body()
            if len(raw_bytes) > 25 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="Plugin archive exceeds 25 MB limit")
            try:
                zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
            except zipfile.BadZipFile as exc:
                raise HTTPException(status_code=400, detail="Invalid ZIP archive") from exc

            with zf:
                names = [n for n in zf.namelist() if not n.endswith("/")]
                manifest_members = [n for n in names if Path(n).name == "plugin.json"]
                if not manifest_members:
                    raise HTTPException(status_code=400, detail="ZIP archive does not contain plugin.json")
                manifest_member = min(manifest_members, key=lambda s: len(Path(s).parts))
                prefix = str(Path(manifest_member).parent).replace("\\", "/")
                if prefix == ".":
                    prefix = ""

                try:
                    manifest = json.loads(zf.read(manifest_member).decode("utf-8"))
                except Exception as exc:
                    raise HTTPException(status_code=400, detail=f"Invalid plugin.json: {exc}") from exc
                if not isinstance(manifest, dict):
                    raise HTTPException(status_code=400, detail="plugin.json must be a JSON object")

                plugin_id = str(manifest.get("id") or "").strip()
                if not _PLUGIN_ID_RE.match(plugin_id):
                    raise HTTPException(status_code=400, detail="Invalid or missing plugin 'id' in plugin.json")

                dest_dir = (self.plugins_dir / plugin_id).resolve()
                self.plugins_dir.mkdir(parents=True, exist_ok=True)
                if dest_dir.exists():
                    shutil.rmtree(dest_dir)
                dest_dir.mkdir(parents=True, exist_ok=True)

                for member in names:
                    rel = member
                    if prefix and member.startswith(prefix + "/"):
                        rel = member[len(prefix) + 1 :]
                    elif prefix:
                        continue
                    target = _safe_relative_path(dest_dir, rel)
                    if target is None:
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(zf.read(member))

            return {"ok": True, "id": plugin_id, "restart_required": True}

        @fastapi_app.get("/plugins/{plugin_id}/{file_path:path}", include_in_schema=False)
        async def serve_plugin_asset(plugin_id: str, file_path: str) -> FileResponse:
            plugin = self._by_id.get(plugin_id)
            if plugin is None or plugin.error is not None:
                raise HTTPException(status_code=404, detail="Plugin not found")
            target = _safe_relative_path(plugin.plugin_dir, file_path)
            if target is None or not target.is_file():
                raise HTTPException(status_code=404, detail="Plugin asset not found")
            return FileResponse(target, headers={"Cache-Control": "no-cache, must-revalidate"})

    def _load_single_plugin(
        self,
        plugin_dir: Path,
        manifest_path: Path,
        fastapi_app: FastAPI,
    ) -> LoadedPlugin | None:
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("plugin.json must be a JSON object")
        except Exception as exc:
            logger.warning("Failed to parse %s: %s", manifest_path, exc)
            return LoadedPlugin(
                id=plugin_dir.name,
                name=plugin_dir.name,
                version="0.0.0",
                description="",
                slot="dashboard_card",
                tab_label=plugin_dir.name,
                plugin_dir=plugin_dir,
                error=f"Invalid plugin.json: {exc}",
            )

        if raw.get("enabled", True) is False:
            pid = str(raw.get("id") or plugin_dir.name).strip()
            slot_val = str(raw.get("slot") or "dashboard_card").strip()
            if slot_val not in VALID_SLOTS:
                slot_val = "dashboard_card"
            return LoadedPlugin(
                id=pid,
                name=str(raw.get("name") or pid),
                version=str(raw.get("version") or "1.0.0"),
                description=str(raw.get("description") or ""),
                slot=slot_val,
                slots=[slot_val],
                tab_label=str(raw.get("tab_label") or pid),
                plugin_dir=plugin_dir,
                enabled=False,
            )

        plugin_id = str(raw.get("id") or plugin_dir.name).strip()
        if not _PLUGIN_ID_RE.match(plugin_id):
            return LoadedPlugin(
                id=plugin_dir.name,
                name=str(raw.get("name") or plugin_dir.name),
                version=str(raw.get("version") or "1.0.0"),
                description=str(raw.get("description") or ""),
                slot="dashboard_card",
                tab_label=str(raw.get("name") or plugin_dir.name),
                plugin_dir=plugin_dir,
                error=f"Invalid plugin id '{plugin_id}' (use lowercase letters, digits, '-' or '_')",
            )

        if plugin_id in self._by_id:
            return LoadedPlugin(
                id=plugin_id,
                name=str(raw.get("name") or plugin_id),
                version=str(raw.get("version") or "1.0.0"),
                description=str(raw.get("description") or ""),
                slot="dashboard_card",
                tab_label=str(raw.get("name") or plugin_id),
                plugin_dir=plugin_dir,
                error=f"Duplicate plugin id '{plugin_id}'",
            )

        slot = str(raw.get("slot") or "dashboard_card").strip()
        if slot not in VALID_SLOTS:
            slot = "dashboard_card"

        raw_slots = raw.get("slots")
        if isinstance(raw_slots, list) and raw_slots:
            slots = [str(s).strip() for s in raw_slots if str(s).strip() in VALID_SLOTS]
            if not slots:
                slots = [slot]
        else:
            slots = [slot]

        name = str(raw.get("name") or plugin_id)
        tab_label = str(raw.get("tab_label") or name)
        entry_js_raw = raw.get("entry_js")
        entry_js: str | None = None
        if isinstance(entry_js_raw, str) and entry_js_raw.strip():
            candidate = _safe_relative_path(plugin_dir, entry_js_raw.strip())
            if candidate is not None and candidate.is_file():
                entry_js = entry_js_raw.strip()

        plugin = LoadedPlugin(
            id=plugin_id,
            name=name,
            version=str(raw.get("version") or "1.0.0"),
            description=str(raw.get("description") or ""),
            slot=slots[0],
            slots=slots,
            tab_label=tab_label,
            plugin_dir=plugin_dir,
            entry_js=entry_js,
        )

        backend_rel = str(raw.get("backend") or "backend.py").strip()
        backend_path = _safe_relative_path(plugin_dir, backend_rel)
        if backend_path is not None and backend_path.is_file():
            try:
                mod_name = f"givenergy_plugin_{plugin_id}"
                spec = importlib.util.spec_from_file_location(mod_name, backend_path)
                if spec is None or spec.loader is None:
                    raise ImportError(f"Could not load spec from {backend_path}")
                module = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = module
                spec.loader.exec_module(module)

                router = APIRouter(prefix=f"/api/plugins/{plugin_id}", tags=[f"plugin:{plugin_id}"])
                register_fn = getattr(module, "register", None)
                if callable(register_fn):
                    sig = inspect.signature(register_fn)
                    if len(sig.parameters) >= 2:
                        register_fn(router, plugin_dir)
                    else:
                        register_fn(router)
                    fastapi_app.include_router(router)
                elif isinstance(getattr(module, "router", None), APIRouter):
                    mod_router: APIRouter = getattr(module, "router")
                    fastapi_app.include_router(
                        mod_router,
                        prefix=f"/api/plugins/{plugin_id}",
                        tags=[f"plugin:{plugin_id}"],
                    )

                plugin.module = module
                self._ensure_default_config_routes(fastapi_app, plugin)
                logger.info("Loaded plugin '%s' (%s)", plugin_id, plugin.version)
            except Exception as exc:
                logger.warning("Failed to load plugin '%s': %s", plugin_id, exc)
                plugin.error = str(exc)
        else:
            self._ensure_default_config_routes(fastapi_app, plugin)

        return plugin

    @staticmethod
    def _ensure_default_config_routes(fastapi_app: FastAPI, plugin: LoadedPlugin) -> None:
        """Provide default GET/POST /api/plugins/<id>/config backed by config.json if not defined."""
        cfg_path = plugin.plugin_dir / "config.json"
        target_path = f"/api/plugins/{plugin.id}/config"
        existing_paths = {getattr(r, "path", "") for r in fastapi_app.routes}
        if target_path in existing_paths:
            return

        cfg_router = APIRouter(prefix=f"/api/plugins/{plugin.id}", tags=[f"plugin:{plugin.id}"])

        @cfg_router.get("/config")
        async def get_default_config() -> dict[str, Any]:
            if cfg_path.is_file():
                try:
                    data = json.loads(cfg_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return {"ok": True, **data}
                except Exception:
                    pass
            return {"ok": True}

        @cfg_router.post("/config")
        async def save_default_config(payload: dict[str, Any]) -> dict[str, Any]:
            clean = {k: v for k, v in payload.items() if k != "ok"}
            cfg_path.write_text(json.dumps(clean, indent=2), encoding="utf-8")
            return {"ok": True, **clean}

        fastapi_app.include_router(cfg_router)

    async def start_all(self, ctx: Any) -> None:
        """Invoke optional start(ctx) lifecycle hooks on loaded plugins."""
        for plugin in self.plugins:
            if plugin.error or plugin.module is None:
                continue
            start_fn = getattr(plugin.module, "start", None)
            if callable(start_fn):
                try:
                    await _maybe_await(start_fn(ctx))
                except Exception as exc:
                    logger.warning("Plugin '%s' start() failed: %s", plugin.id, exc)
                    plugin.error = f"start() failed: {exc}"

    async def stop_all(self, ctx: Any) -> None:
        """Invoke optional stop(ctx) lifecycle hooks on loaded plugins."""
        for plugin in reversed(self.plugins):
            if plugin.module is None:
                continue
            stop_fn = getattr(plugin.module, "stop", None)
            if callable(stop_fn):
                try:
                    await _maybe_await(stop_fn(ctx))
                except Exception as exc:
                    logger.warning("Plugin '%s' stop() failed: %s", plugin.id, exc)
