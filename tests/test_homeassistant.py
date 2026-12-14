"""Smoke-test configuration and data against an installed Home Assistant core."""

import importlib.util
import json
import unittest
from datetime import timedelta
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

HAS_HOME_ASSISTANT = importlib.util.find_spec("homeassistant") is not None
if HAS_HOME_ASSISTANT:
    import voluptuous as vol
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request
    from homeassistant.config_entries import ConfigEntry, ConfigEntryState
    from homeassistant.core import HomeAssistant

    from custom_components.energy_stats import api, config_flow, sensor
    from custom_components.energy_stats.const import DOMAIN
    from custom_components.energy_stats.coordinator import EnergyStatsCoordinator


@unittest.skipUnless(HAS_HOME_ASSISTANT, "Home Assistant is not installed")
class RealHomeAssistantTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_configuration_form_accepts_optional_car2_sensors(self):
        flow = config_flow.EnergyStatsConfigFlow()
        flow.context = {"source": "user"}
        flow.handler = DOMAIN
        form = await flow.async_step_user()
        schema = form["data_schema"]
        fields = {marker.schema: marker for marker in schema.schema}
        for key in (
            "car2_charging_power",
            "car2_charging_limit_power",
            "car2_charging_energy",
            "car2_connected",
            "car2_soc",
        ):
            self.assertIsInstance(fields[key], vol.Optional)
        values = schema(
            {
                "daily_reset_time": "00:00:00",
                "grid_power": "sensor.grid",
                "grid_in_energy": "sensor.grid_energy",
                "car2_charging_power": "sensor.car2_power",
                "car2_charging_limit_power": "sensor.car2_limit",
                "car2_charging_energy": "sensor.car2_energy",
                "car2_connected": "binary_sensor.car2_plug",
                "car2_soc": "sensor.car2_soc",
            }
        )
        result = await flow.async_step_user(values)
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["data"]["car2_connected"], "binary_sensor.car2_plug")
        self.assertEqual(result["data"]["car2_charging_energy"], "sensor.car2_energy")
        self.assertIsNone(result["data"]["car_charging_power"])

    async def test_real_reconfigure_updates_second_car_and_reports_success(self):
        entry = SimpleNamespace(
            entry_id="entry1",
            data={
                "daily_reset_time": "00:00:00",
                "grid_power": "sensor.grid",
                "grid_in_energy": "sensor.grid_energy",
                "car2_charging_power": "sensor.old_car2_power",
            },
        )
        manager = SimpleNamespace(
            async_get_known_entry=Mock(return_value=entry),
            async_update_entry=Mock(),
            async_reload=AsyncMock(),
        )
        flow = config_flow.EnergyStatsConfigFlow()
        flow.context = {"source": "reconfigure", "entry_id": "entry1"}
        flow.handler = DOMAIN
        flow.hass = SimpleNamespace(config_entries=manager)
        form = await flow.async_step_reconfigure()
        schema = form["data_schema"]
        values = schema(
            {
                "daily_reset_time": "00:00:00",
                "grid_power": "sensor.grid",
                "grid_in_energy": "sensor.grid_energy",
                "car2_charging_power": "sensor.new_car2_power",
            }
        )
        result = await flow.async_step_reconfigure(values)
        self.assertEqual(result["type"], "abort")
        self.assertEqual(result["reason"], "reconfigure_successful")
        self.assertEqual(
            manager.async_update_entry.call_args.kwargs["data"]["car2_charging_power"],
            "sensor.new_car2_power",
        )
        manager.async_reload.assert_awaited_once_with("entry1")

    async def test_real_api_route_uses_reconfigured_coordinator_after_other_route(self):
        app = web.Application()
        hass = SimpleNamespace(is_stopping=False, data={DOMAIN: {}})
        hass.http = SimpleNamespace(
            register_view=lambda view: view.register(hass, app, app.router)
        )
        old = SimpleNamespace(entry_id="entry1", hass=hass, data={"car2_soc": 10})
        hass.data[DOMAIN][old.entry_id] = old
        api.async_setup_api(hass, old)

        async def unrelated(_request):
            return web.Response()

        app.router.add_get("/api/unrelated", unrelated)

        new = SimpleNamespace(entry_id="entry1", hass=hass, data={"car2_soc": 80})
        hass.data[DOMAIN][new.entry_id] = new
        api.async_setup_api(hass, new)
        request = make_mocked_request("GET", "/api/energy_stats", app=app)
        request["ha_authenticated"] = True
        route = await app.router.resolve(request)
        response = await route.handler(request)
        self.assertEqual(json.loads(response.text)["car2_soc"], 80)
        self.assertEqual(
            sum(
                resource.canonical == "/api/energy_stats"
                for resource in app.router.resources()
            ),
            1,
        )

        del hass.data[DOMAIN]["entry1"]
        response = await route.handler(request)
        self.assertEqual(response.status, 503)

    async def test_real_home_assistant_coordinator_entities_and_api(self):
        with TemporaryDirectory() as config_dir:
            hass = HomeAssistant(config_dir)
            entities = []
            states = {
                "sensor.grid": (1, "kW"),
                "sensor.grid_energy": (0, "Wh"),
                "sensor.pv": (1, "kW"),
                "sensor.car_power": (-0.5, "kW"),
                "sensor.car2_power": (0.5, "kW"),
                "sensor.car2_limit": (1, "kW"),
                "sensor.car2_energy": (8, "kWh"),
                "sensor.car2_soc": (70, "%"),
            }
            for entity_id, (value, unit) in states.items():
                hass.states.async_set(entity_id, value, {"unit_of_measurement": unit})
            hass.states.async_set("binary_sensor.car2_plug", "on")
            entry = ConfigEntry(
                domain=DOMAIN,
                title="Energy Stats",
                entry_id="01H00000000000000000000000",
                version=1,
                minor_version=1,
                source="user",
                unique_id=None,
                discovery_keys=MappingProxyType({}),
                options={},
                subentries_data=None,
                state=ConfigEntryState.SETUP_IN_PROGRESS,
                data={
                    "daily_reset_time": "00:00",
                    "grid_power": "sensor.grid",
                    "grid_in_energy": "sensor.grid_energy",
                    "pv_power": "sensor.pv",
                    "car_charging_power": "sensor.car_power",
                    "car2_charging_power": "sensor.car2_power",
                    "car2_charging_limit_power": "sensor.car2_limit",
                    "car2_charging_energy": "sensor.car2_energy",
                    "car2_connected": "binary_sensor.car2_plug",
                    "car2_soc": "sensor.car2_soc",
                },
            )
            coordinator = EnergyStatsCoordinator(hass, entry)
            coordinator._last_update -= timedelta(seconds=5)
            try:
                await coordinator.async_config_entry_first_refresh()
                data = coordinator.data
                self.assertEqual(data["home_power"], 2000)
                self.assertEqual(data["car_charging_power"], -500)
                self.assertEqual(data["car2_charging_energy"], 8000)
                self.assertAlmostEqual(data["home_energy_mix_daily"], 0.6)
                self.assertEqual(data["car2_charging_energy_session"], 0)
                hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
                await sensor.async_setup_entry(hass, entry, entities.extend)
                self.assertIn(
                    f"{entry.entry_id}_car2_charging_energy_session",
                    {entity.unique_id for entity in entities},
                )
                response = await api.EnergyStatsAPI(coordinator).get(None)
                payload = json.loads(response.text)
                self.assertEqual(payload["car2_charging_power"], 500)
                self.assertEqual(payload["car2_connected"], 1)
                self.assertNotIn("calculated_keys", payload)
                self.assertIn("calculated_keys", coordinator.data)
            finally:
                await coordinator.async_shutdown()
                hass.import_executor.shutdown(wait=True)
