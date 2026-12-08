"""Unit tests for the external plugin loader and v3.0.0 version."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from starlette.routing import Mount

from givenergy_web import __version__
from givenergy_web.plugins import PluginManager
from givenergy_web.server import create_app


async def _asgi_get(app: FastAPI, path: str) -> tuple[int, bytes]:
    """Invoke a FastAPI ASGI app directly for HTTP GET without needing httpx."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [(b"host", b"127.0.0.1")],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
    }
    status_code = 500
    body_chunks: list[bytes] = []

    called = False

    async def receive():
        nonlocal called
        if not called:
            called = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.sleep(0.1)
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body":
            body_chunks.append(message.get("body", b""))

    await app(scope, receive, send)
    return status_code, b"".join(body_chunks)


class TestPlugins(unittest.TestCase):
    def test_version_is_3_1_0(self) -> None:
        self.assertEqual(__version__, "3.1.0")

    def test_empty_plugins_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app = create_app(data_dir=tmp_path / "data", plugins_dir=tmp_path / "missing_plugins")
            status, body = asyncio.run(_asgi_get(app, "/api/plugins"))
            self.assertEqual(status, 200)
            payload = json.loads(body.decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["plugins"], [])

    def test_load_valid_disabled_and_broken_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            plugins_dir = tmp_path / "plugins"
            plugins_dir.mkdir()

            # Secret file outside plugin directory to test traversal protection
            (plugins_dir / "secret.txt").write_text("nope", encoding="utf-8")

            # 1. Valid plugin
            valid_dir = plugins_dir / "demo_plug"
            valid_dir.mkdir()
            (valid_dir / "plugin.json").write_text(
                json.dumps(
                    {
                        "id": "demo_plug",
                        "name": "Demo Plug",
                        "version": "1.2.3",
                        "description": "Test plugin",
                        "slot": "tab",
                        "tab_label": "Demo",
                        "entry_js": "widget.js",
                    }
                ),
                encoding="utf-8",
            )
            (valid_dir / "widget.js").write_text("window.GivPlugins.demo_plug = {};", encoding="utf-8")
            (valid_dir / "backend.py").write_text(
                "started = False\n"
                "stopped = False\n"
                "def register(router, plugin_dir):\n"
                "    @router.get('/ping')\n"
                "    async def ping():\n"
                "        return {'ok': True, 'dir': plugin_dir.name}\n"
                "async def start(ctx):\n"
                "    global started\n"
                "    started = True\n"
                "async def stop(ctx):\n"
                "    global stopped\n"
                "    stopped = True\n",
                encoding="utf-8",
            )

            # 2. Disabled plugin
            disabled_dir = plugins_dir / "disabled_plug"
            disabled_dir.mkdir()
            (disabled_dir / "plugin.json").write_text(
                json.dumps({"id": "disabled_plug", "enabled": False}),
                encoding="utf-8",
            )

            # 3. Broken plugin (bad JSON)
            broken_dir = plugins_dir / "broken_plug"
            broken_dir.mkdir()
            (broken_dir / "plugin.json").write_text("{not valid json", encoding="utf-8")

            app = create_app(data_dir=tmp_path / "data", plugins_dir=plugins_dir)

            status, body = asyncio.run(_asgi_get(app, "/api/plugins"))
            self.assertEqual(status, 200)
            data = json.loads(body.decode("utf-8"))
            by_id = {p["id"]: p for p in data["plugins"]}

            self.assertIn("demo_plug", by_id)
            self.assertNotIn("disabled_plug", by_id)
            self.assertIn("broken_plug", by_id)

            self.assertTrue(by_id["demo_plug"]["loaded"])
            self.assertEqual(by_id["demo_plug"]["slot"], "tab")
            self.assertEqual(by_id["demo_plug"]["entry_js_url"], "/plugins/demo_plug/widget.js")

            self.assertFalse(by_id["broken_plug"]["loaded"])
            self.assertIsNotNone(by_id["broken_plug"]["error"])

            # Plugin API route works
            p_status, p_body = asyncio.run(_asgi_get(app, "/api/plugins/demo_plug/ping"))
            self.assertEqual(p_status, 200)
            self.assertEqual(json.loads(p_body.decode("utf-8")), {"ok": True, "dir": "demo_plug"})

            # Plugin static asset works
            js_status, js_body = asyncio.run(_asgi_get(app, "/plugins/demo_plug/widget.js"))
            self.assertEqual(js_status, 200)
            self.assertIn(b"GivPlugins.demo_plug", js_body)

            # Path traversal rejected
            trav_status, _ = asyncio.run(_asgi_get(app, "/plugins/demo_plug/../secret.txt"))
            self.assertEqual(trav_status, 404)

            # Lifecycle hooks work
            pm: PluginManager = app.state.plugin_manager
            asyncio.run(pm.start_all(None))
            self.assertTrue(pm._by_id["demo_plug"].module.started)
            asyncio.run(pm.stop_all(None))
            self.assertTrue(pm._by_id["demo_plug"].module.stopped)

    def test_plugin_data_hooks_and_default_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            plugins_dir = tmp_path / "plugins"
            pdir = plugins_dir / "sensor_plug"
            pdir.mkdir(parents=True)
            (pdir / "plugin.json").write_text(
                json.dumps({"id": "sensor_plug", "slots": ["dashboard_card", "history_card", "costs_card"]}),
                encoding="utf-8",
            )
            (pdir / "backend.py").write_text(
                "def health(ctx):\n"
                "    return {'ok': True, 'detail': 'Sidecar ready'}\n"
                "def get_historic_series(start_epoch, end_epoch):\n"
                "    return [{'id': 'load', 'label': 'Sensor', 'color': '#38BDF8', 'points': [{'epoch': start_epoch, 'w': 95.0}]}]\n"
                "def get_daily_energy(start_date, end_date):\n"
                "    return [{'date_str': '2026-12-06', 'items': [{'id': 'load', 'label': 'Sensor', 'kwh': 2.5}]}]\n",
                encoding="utf-8",
            )

            app = create_app(data_dir=tmp_path / "data", plugins_dir=plugins_dir)

            s_cfg, b_cfg = asyncio.run(_asgi_get(app, "/api/plugins/sensor_plug/config"))
            self.assertEqual(s_cfg, 200)
            self.assertTrue(json.loads(b_cfg.decode("utf-8"))["ok"])

            s_h, b_h = asyncio.run(_asgi_get(app, "/api/plugins/health"))
            self.assertEqual(s_h, 200)
            self.assertTrue(json.loads(b_h.decode("utf-8"))["health"]["sensor_plug"]["ok"])

            # Check /api/plugins/historic-series with query string
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/api/plugins/historic-series",
                "raw_path": b"/api/plugins/historic-series",
                "query_string": b"start_epoch=1000&end_epoch=2000",
                "headers": [(b"host", b"127.0.0.1")],
                "client": ("127.0.0.1", 12345),
                "server": ("127.0.0.1", 80),
            }
            chunks: list[bytes] = []
            status_code = 500
            called = False

            async def _recv():
                nonlocal called
                if not called:
                    called = True
                    return {"type": "http.request", "body": b"", "more_body": False}
                await asyncio.sleep(0.05)
                return {"type": "http.disconnect"}

            async def _send(msg):
                nonlocal status_code
                if msg["type"] == "http.response.start":
                    status_code = msg["status"]
                elif msg["type"] == "http.response.body":
                    chunks.append(msg.get("body", b""))

            asyncio.run(app(scope, _recv, _send))
            self.assertEqual(status_code, 200)
            hs = json.loads(b"".join(chunks).decode("utf-8"))
            self.assertEqual(len(hs["series"]), 1)
            self.assertEqual(hs["series"][0]["label"], "Sensor")

            s_d, b_d = asyncio.run(_asgi_get(app, "/api/plugins/daily-energy"))
            self.assertEqual(s_d, 200)
            de = json.loads(b_d.decode("utf-8"))
            self.assertEqual(de["days"][0]["items"][0]["kwh"], 2.5)

    def test_plugin_daily_costs_additive_and_subset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            plugins_dir = tmp_path / "plugins"

            p1 = plugins_dir / "tapo_sub"
            p1.mkdir(parents=True)
            (p1 / "plugin.json").write_text(json.dumps({"id": "tapo_sub", "slot": "tab", "tab_label": "Tapo"}), encoding="utf-8")
            (p1 / "backend.py").write_text(
                "def get_daily_costs(ctx):\n"
                "    return {'label': 'Tapo Plugs', 'additive_to_total': False, 'days': [{'date_str': '2026-12-08', 'cost_gbp': 0.50, 'kwh': 2.0}]}\n",
                encoding="utf-8",
            )

            p2 = plugins_dir / "gas_add"
            p2.mkdir(parents=True)
            (p2 / "plugin.json").write_text(json.dumps({"id": "gas_add", "slot": "tab", "tab_label": "Gas"}), encoding="utf-8")
            (p2 / "backend.py").write_text(
                "def get_daily_costs(ctx):\n"
                "    return {'label': 'Gas', 'additive_to_total': True, 'days': [{'date_str': '2026-12-08', 'cost_gbp': 1.75, 'kwh': 22.0}]}\n",
                encoding="utf-8",
            )

            app = create_app(data_dir=tmp_path / "data", plugins_dir=plugins_dir)
            status, body = asyncio.run(_asgi_get(app, "/api/plugins/daily-costs"))
            self.assertEqual(status, 200)
            dc = json.loads(body.decode("utf-8"))
            self.assertTrue(dc["ok"])
            self.assertEqual(dc["by_date"]["2026-12-08"]["subset_cost_gbp"], 0.5)
            self.assertEqual(dc["by_date"]["2026-12-08"]["additive_cost_gbp"], 1.75)


if __name__ == "__main__":
    unittest.main()
