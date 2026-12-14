"""Deterministic tests of the real integration with lightweight HA doubles.

Requires aiohttp. Run: python -B -m unittest discover -s tests -v
"""

import copy
import importlib
import json
import random
import sys
import types
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / "custom_components" / "energy_stats"


def _module(name):
    module = types.ModuleType(name)
    module.__path__ = []
    return module


class Clock(datetime):
    current = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls.current.replace(tzinfo=None)
        return cls.current.astimezone(tz)


class MemoryStore:
    contents: ClassVar[dict] = {}

    def __init__(self, _hass, _version, key):
        self.key = key

    async def async_load(self):
        return copy.deepcopy(self.contents.get(self.key))

    async def async_save(self, data):
        self.contents[self.key] = copy.deepcopy(data)


class FakeUpdateCoordinator:
    def __init__(self, *, hass, logger, name, update_interval, config_entry):
        self.hass = hass
        self.update_interval = update_interval
        self.data = None


class FakeUpdateError(Exception):
    pass


class FakeCoordinatorEntity:
    def __init__(self, coordinator):
        self.coordinator = coordinator

    @property
    def available(self):
        return True


_MODULES = {
    name: _module(name)
    for name in (
        "homeassistant",
        "homeassistant.components",
        "homeassistant.components.sensor",
        "homeassistant.config_entries",
        "homeassistant.core",
        "homeassistant.helpers",
        "homeassistant.helpers.http",
        "homeassistant.helpers.storage",
        "homeassistant.helpers.typing",
        "homeassistant.helpers.update_coordinator",
        "homeassistant.util",
        "homeassistant.util.dt",
        "energy_stats_under_test",
    )
}
setattr(_MODULES["homeassistant.config_entries"], "ConfigEntry", object)
setattr(_MODULES["homeassistant.components.sensor"], "SensorEntity", object)
setattr(_MODULES["homeassistant.core"], "HomeAssistant", object)
setattr(_MODULES["homeassistant.helpers.http"], "HomeAssistantView", object)
setattr(_MODULES["homeassistant.helpers.storage"], "Store", MemoryStore)
setattr(_MODULES["homeassistant.helpers.typing"], "StateType", object)
setattr(
    _MODULES["homeassistant.helpers.update_coordinator"],
    "DataUpdateCoordinator",
    FakeUpdateCoordinator,
)
setattr(
    _MODULES["homeassistant.helpers.update_coordinator"],
    "UpdateFailed",
    FakeUpdateError,
)
setattr(
    _MODULES["homeassistant.helpers.update_coordinator"],
    "CoordinatorEntity",
    FakeCoordinatorEntity,
)
setattr(_MODULES["homeassistant.util.dt"], "DEFAULT_TIME_ZONE", UTC)
setattr(
    _MODULES["homeassistant.util.dt"], "now", lambda time_zone: Clock.now(time_zone)
)
_MODULES["energy_stats_under_test"].__path__ = [str(INTEGRATION)]

with patch.dict(sys.modules, _MODULES):
    const = importlib.import_module("energy_stats_under_test.const")
    coordinator_module = importlib.import_module("energy_stats_under_test.coordinator")
    api_module = importlib.import_module("energy_stats_under_test.api")
    sensor_module = importlib.import_module("energy_stats_under_test.sensor")
setattr(coordinator_module, "datetime", Clock)


class State:
    def __init__(self, value, unit=None):
        self.state = str(value)
        self.attributes = {} if unit is None else {"unit_of_measurement": unit}


class EnergyStatsTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Clock.current = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        MemoryStore.contents.clear()

    def make_coordinator(self, values, *, entry_id="test", **config):
        states = {}
        data = {"daily_reset_time": "00:00", **config}
        for key, (value, unit) in values.items():
            entity_id = f"test.{key}"
            data[key] = entity_id
            states[entity_id] = State(value, unit)
        hass = types.SimpleNamespace(states=states)
        entry = types.SimpleNamespace(entry_id=entry_id, data=data)
        coordinator = coordinator_module.EnergyStatsCoordinator(hass, entry)
        hass.data = {const.DOMAIN: {entry_id: coordinator}}
        return coordinator

    def set_state(self, coordinator, key, value, unit=None):
        coordinator.hass.states[f"test.{key}"] = State(value, unit)

    async def sample(self, coordinator, seconds=5):
        Clock.current += timedelta(seconds=seconds)
        result = await coordinator._async_update_data()
        coordinator.data = result
        return result

    async def test_nonfinite_optional_sensor_values_never_reach_result_or_storage(self):
        for index, value in enumerate(("nan", "inf", "-inf", "1e309", "1e308")):
            with self.subTest(value=value):
                coordinator = self.make_coordinator(
                    {
                        "grid_power": (2000, "W"),
                        "grid_in_energy": (0, "Wh"),
                        "car_charging_power": (500, "W"),
                        "car2_charging_power": (1000, "W"),
                    },
                    entry_id=f"nonfinite-{index}",
                )
                await self.sample(coordinator, seconds=0)
                self.set_state(coordinator, "car2_charging_power", value, "kW")
                result = await self.sample(coordinator, seconds=3600)
                self.assertEqual(result["car_charging_energy_session"], 500)
                self.assertNotIn("car2_charging_power", result)
                self.assertNotIn("home_power", result)
                self.assertIn("car2_charging_power", result["unavailable_sensors"])
                json.dumps(result, allow_nan=False)
                json.dumps(
                    MemoryStore.contents[f"energy_stats_data_nonfinite-{index}"],
                    allow_nan=False,
                )

    async def test_previously_corrupted_nonfinite_storage_is_safely_rebased(self):
        MemoryStore.contents["energy_stats_data_test"] = {
            "energy_sums": {"grid_in_energy_daily": float("nan")},
            "baselines": {"grid_in_energy_daily": float("nan")},
            "last_energy_values": {"grid_in_energy_daily": float("inf")},
            "pv_sums": {"battery_energy": float("inf")},
            "grid_sums": {"battery_energy": 200},
            "energy_sensor_entities": {"grid_in_energy": "test.grid_in_energy"},
            "last_reset": Clock.current.isoformat(),
        }
        coordinator = self.make_coordinator(
            {
                "grid_power": (0, "W"),
                "grid_in_energy": (100, "Wh"),
                "battery_power": (0, "W"),
                "battery_energy": (1000, "Wh"),
            },
            initial_battery_energy_mix=0.3,
        )
        with self.assertLogs(coordinator_module._LOGGER, level="WARNING"):
            result = await self.sample(coordinator, seconds=0)
        self.assertEqual(result["grid_in_energy_daily"], 0)
        self.assertAlmostEqual(result["battery_energy_mix"], 0.3)
        self.assertIn("grid_in_energy_daily", result["incomplete_keys"])
        self.assertIn("battery_energy_mix", result["incomplete_keys"])
        json.dumps(result, allow_nan=False)
        json.dumps(MemoryStore.contents["energy_stats_data_test"], allow_nan=False)

    async def test_nonfinite_mandatory_sensors_reject_update_without_saving(self):
        for key, bad in (("grid_power", "nan"), ("grid_in_energy", "inf")):
            with self.subTest(key=key):
                coordinator = self.make_coordinator(
                    {"grid_power": (2000, "W"), "grid_in_energy": (100, "Wh")},
                    entry_id=key,
                )
                await self.sample(coordinator, seconds=0)
                before = copy.deepcopy(MemoryStore.contents[f"energy_stats_data_{key}"])
                self.set_state(coordinator, key, bad)
                with self.assertRaises(FakeUpdateError):
                    await self.sample(coordinator)
                self.assertEqual(
                    MemoryStore.contents[f"energy_stats_data_{key}"], before
                )

    async def test_mandatory_sensor_gap_does_not_invent_power_integrals(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (1000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car_charging_power": (500, "W"),
            }
        )
        await self.sample(coordinator, seconds=0)
        self.set_state(coordinator, "grid_power", "unavailable")
        with self.assertRaises(FakeUpdateError):
            await self.sample(coordinator, seconds=3600)
        self.set_state(coordinator, "grid_power", 1000, "W")
        recovered = await self.sample(coordinator, seconds=3600)
        self.assertEqual(recovered["car_charging_energy_session"], 0)
        self.assertEqual(recovered["home_energy_daily"], 0)
        self.assertIn("car_charging_energy_session", recovered["incomplete_keys"])
        self.assertIn("home_energy_daily", recovered["incomplete_keys"])
        later = await self.sample(coordinator, seconds=3600)
        self.assertEqual(later["car_charging_energy_session"], 500)
        self.assertEqual(later["home_energy_daily"], 500)

    async def test_immediate_recovery_still_marks_the_failed_interval_incomplete(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (1000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car_charging_power": (500, "W"),
            }
        )
        await self.sample(coordinator, seconds=0)
        self.set_state(coordinator, "grid_power", "unavailable")
        with self.assertRaises(FakeUpdateError):
            await self.sample(coordinator, seconds=3600)
        self.set_state(coordinator, "grid_power", 1000, "W")
        recovered = await self.sample(coordinator, seconds=0)
        self.assertEqual(recovered["car_charging_energy_session"], 0)
        self.assertIn("car_charging_energy_session", recovered["incomplete_keys"])
        self.assertIn("home_energy_daily", recovered["incomplete_keys"])
        self.assertIn("home_energy_mix_daily", recovered["incomplete_keys"])

    async def test_first_car_payload_and_unit_conversion_are_preserved(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (2, "kW"),
                "grid_in_energy": (100, "kWh"),
                "pv_power": (0.5, "kW"),
                "car_charging_power": (1, "kW"),
                "car_charging_energy": (10, "kWh"),
                "car_soc": (40, "%"),
            }
        )
        result = await self.sample(coordinator)
        self.assertEqual(result["grid_power"], 2000)
        self.assertEqual(result["pv_power"], 500)
        self.assertEqual(result["car_charging_power"], 1000)
        self.assertEqual(result["home_power"], 1500)
        self.assertEqual(result["car_charging_energy_session"], 0)
        self.assertNotIn("car_charging_energy", result)
        self.assertFalse(any(key.startswith("car2_") for key in result))

    async def test_second_car_configuration_is_optional_and_translated(self):
        expected = {
            "car2_charging_power": "power",
            "car2_charging_limit_power": "power",
            "car2_charging_energy": "energy",
            "car2_connected": "plug",
            "car2_soc": "battery",
        }
        for key, device_class in expected.items():
            with self.subTest(key=key):
                self.assertIn(key, const.SENSOR_KEYS)
                self.assertEqual(const.SENSOR_KEYS[key], [device_class, "optional"])
        for key in (
            "car2_charging_energy_session",
            "car2_charging_energy_mix",
            "car2_charging_added_soc",
        ):
            self.assertIn(key, const.CALCULATED_VALUES)
        for language in ("en", "de"):
            with self.subTest(language=language):
                path = INTEGRATION / "translations" / f"{language}.json"
                self.assertTrue(path.is_file())
                translations = json.loads(path.read_text(encoding="utf-8"))
                fields = translations["config"]["step"]["user"]["data"]
                self.assertTrue(expected.keys() <= fields.keys())
                self.assertIn("reconfigure_successful", translations["config"]["abort"])

    async def test_unavailable_second_car_does_not_block_first_or_invent_energy(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (3000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car_charging_power": (1000, "W"),
                "car2_charging_power": (1000, "W"),
            }
        )
        await self.sample(coordinator, seconds=0)
        self.set_state(coordinator, "car2_charging_power", "unavailable")
        self.set_state(coordinator, "grid_in_energy", 500, "Wh")
        gap = await self.sample(coordinator, seconds=3600)
        self.assertEqual(gap["car_charging_power"], 1000)
        self.assertEqual(gap["car_charging_energy_session"], 1000)
        self.assertEqual(gap["grid_in_energy_daily"], 500)
        self.assertNotIn("car2_charging_power", gap)
        self.assertNotIn("home_power", gap)
        self.assertNotIn("home_energy_daily", gap)
        self.assertNotIn("car_charging_energy_mix", gap)
        self.assertIn("car2_charging_power", gap["unavailable_sensors"])

        self.set_state(coordinator, "car2_charging_power", 1000, "W")
        recovered = await self.sample(coordinator, seconds=3600)
        self.assertEqual(recovered["car_charging_energy_session"], 2000)
        self.assertEqual(recovered["car2_charging_energy_session"], 0)
        self.assertEqual(recovered["home_energy_daily"], 0)
        self.assertIn("home_energy_daily", recovered["incomplete_keys"])
        self.assertIn("car2_charging_energy_session", recovered["incomplete_keys"])
        self.assertIn("car_charging_energy_mix", recovered["incomplete_keys"])
        later = await self.sample(coordinator, seconds=3600)
        self.assertEqual(later["car2_charging_energy_session"], 1000)
        self.assertEqual(later["home_energy_daily"], 1000)
        self.assertIn("home_energy_daily", later["incomplete_keys"])

    async def test_missing_session_meter_at_connect_is_flagged_and_rebaselined(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (1000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_connected": ("off", None),
                "car2_charging_power": (500, "W"),
                "car2_charging_energy": (1000, "Wh"),
            }
        )
        await self.sample(coordinator, seconds=0)
        self.set_state(coordinator, "car2_connected", "on")
        self.set_state(coordinator, "car2_charging_energy", "unavailable")
        missing = await self.sample(coordinator, seconds=3600)
        self.assertNotIn("car2_charging_energy_session", missing)
        self.assertIn("car2_charging_energy_session", missing["incomplete_keys"])
        self.set_state(coordinator, "car2_charging_energy", 1200, "Wh")
        recovered = await self.sample(coordinator, seconds=3600)
        self.assertEqual(recovered["car2_charging_energy_session"], 0)
        self.assertIn("car2_charging_energy_session", recovered["incomplete_keys"])
        self.set_state(coordinator, "car2_charging_energy", 1250, "Wh")
        later = await self.sample(coordinator)
        self.assertEqual(later["car2_charging_energy_session"], 50)

    async def test_soc_missing_at_connection_gets_new_baseline_after_restart(self):
        for car in ("car", "car2"):
            with self.subTest(car=car):
                states = {
                    "grid_power": (1000, "W"),
                    "grid_in_energy": (0, "Wh"),
                    f"{car}_connected": ("on", None),
                    f"{car}_soc": (40, "%"),
                }
                coordinator = self.make_coordinator(states, entry_id=car)
                await self.sample(coordinator, seconds=0)
                self.set_state(coordinator, f"{car}_connected", "off")
                await self.sample(coordinator)
                self.set_state(coordinator, f"{car}_connected", "on")
                self.set_state(coordinator, f"{car}_soc", "unavailable")
                gap = await self.sample(coordinator)
                self.assertNotIn(f"{car}_charging_added_soc", gap)
                states[f"{car}_soc"] = (80, "%")
                restarted = self.make_coordinator(states, entry_id=car)
                recovered = await self.sample(restarted)
                self.assertEqual(recovered[f"{car}_charging_added_soc"], 0)
                self.assertIn(f"{car}_charging_added_soc", recovered["incomplete_keys"])

    async def test_unavailable_plug_does_not_invent_or_reset_a_session(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_connected": ("on", None),
                "car2_charging_power": (500, "W"),
                "car2_charging_energy": (1000, "Wh"),
                "car2_soc": (50, "%"),
            }
        )
        await self.sample(coordinator, seconds=0)
        self.set_state(coordinator, "car2_charging_energy", 1100, "Wh")
        await self.sample(coordinator, seconds=3600)
        self.set_state(coordinator, "car2_connected", "unavailable")
        self.set_state(coordinator, "car2_charging_energy", 1200, "Wh")
        gap = await self.sample(coordinator, seconds=3600)
        self.assertNotIn("car2_charging_energy_session", gap)
        self.assertTrue(coordinator._car2_connected_was)
        self.assertIn("car2_connected", gap["unavailable_sensors"])

        self.set_state(coordinator, "car2_connected", "on")
        self.set_state(coordinator, "car2_charging_energy", 1300, "Wh")
        self.set_state(coordinator, "car2_soc", 55, "%")
        recovered = await self.sample(coordinator, seconds=3600)
        self.assertEqual(recovered["car2_charging_energy_session"], 100)
        self.assertIn("car2_charging_energy_session", recovered["incomplete_keys"])
        self.assertIn("car2_charging_energy_mix", recovered["incomplete_keys"])
        self.assertIn("car2_charging_added_soc", recovered["incomplete_keys"])
        self.set_state(coordinator, "car2_charging_energy", 1350, "Wh")
        later = await self.sample(coordinator, seconds=3600)
        self.assertEqual(later["car2_charging_energy_session"], 150)

    async def test_unavailable_optional_sensor_at_startup_creates_recoverable_entities(
        self,
    ):
        coordinator = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car_charging_power": (500, "W"),
                "car2_charging_power": ("unavailable", None),
            }
        )
        first = await self.sample(coordinator, seconds=0)
        self.assertEqual(first["car_charging_power"], 500)
        entities = []
        await sensor_module.async_setup_entry(
            coordinator.hass, coordinator.entry, entities.extend
        )
        by_key = {entity._key: entity for entity in entities}
        self.assertIn("car2_charging_energy_session", by_key)
        self.assertIn("car2_charging_energy_mix", by_key)
        self.assertIn("home_energy_daily", by_key)
        self.assertFalse(by_key["car2_charging_energy_session"].available)
        self.assertFalse(by_key["home_energy_daily"].available)

        self.set_state(coordinator, "car2_charging_power", 500, "W")
        await self.sample(coordinator)
        self.assertTrue(by_key["car2_charging_energy_session"].available)
        self.assertTrue(by_key["home_energy_daily"].available)

    async def test_incomplete_calculated_sensor_exposes_uncertainty_attribute(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_charging_power": (500, "W"),
            }
        )
        await self.sample(coordinator, seconds=0)
        entity = sensor_module.EnergyStatsSensor(coordinator, "home_energy_daily")
        self.assertFalse(entity.extra_state_attributes["energy_stats_incomplete"])
        self.set_state(coordinator, "car2_charging_power", "unavailable")
        await self.sample(coordinator, seconds=3600)
        self.set_state(coordinator, "car2_charging_power", 500, "W")
        await self.sample(coordinator, seconds=3600)
        self.assertTrue(entity.available)
        self.assertTrue(entity.extra_state_attributes["energy_stats_incomplete"])

    async def test_unavailable_optional_meter_never_falls_back_and_double_counts(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (-1000, "W"),
                "grid_in_energy": (0, "Wh"),
                "grid_out_energy": (1000, "Wh"),
            }
        )
        await self.sample(coordinator, seconds=0)
        self.set_state(coordinator, "grid_out_energy", "unavailable")
        gap = await self.sample(coordinator, seconds=3600)
        self.assertNotIn("grid_out_energy_daily", gap)
        self.assertIn("grid_out_energy_daily", gap["incomplete_keys"])
        self.set_state(coordinator, "grid_out_energy", 1100, "Wh")
        recovered = await self.sample(coordinator, seconds=3600)
        self.assertEqual(recovered["grid_out_energy_daily"], 100)
        self.assertIn("grid_out_energy_daily", recovered["incomplete_keys"])

    async def test_optional_daily_meter_entity_recovers_after_unavailable_start(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (-1000, "W"),
                "grid_in_energy": (0, "Wh"),
                "grid_out_energy": ("unavailable", None),
            }
        )
        first = await self.sample(coordinator, seconds=0)
        self.assertNotIn("grid_out_energy_daily", first)
        entities = []
        await sensor_module.async_setup_entry(
            coordinator.hass, coordinator.entry, entities.extend
        )
        by_key = {entity._key: entity for entity in entities}
        self.assertIn("grid_out_energy_daily", by_key)
        self.assertFalse(by_key["grid_out_energy_daily"].available)
        self.set_state(coordinator, "grid_out_energy", 1000, "Wh")
        await self.sample(coordinator)
        self.assertTrue(by_key["grid_out_energy_daily"].available)

    async def test_second_car_values_and_home_power_are_exposed(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (1, "kW"),
                "grid_in_energy": (0, "Wh"),
                "pv_power": (4, "kW"),
                "car_charging_power": (1, "kW"),
                "car2_charging_power": (2, "kW"),
                "car2_charging_limit_power": (3, "kW"),
                "car2_charging_energy": (120, "kWh"),
                "car2_connected": ("on", None),
                "car2_soc": (55, "%"),
            }
        )
        result = await self.sample(coordinator)
        self.assertEqual(result.get("car_charging_power"), 1000)
        self.assertEqual(result.get("home_power"), 2000)
        self.assertEqual(result.get("car2_charging_power"), 2000)
        self.assertEqual(result.get("car2_charging_limit_power"), 3000)
        self.assertEqual(result.get("car2_charging_energy"), 120000)
        self.assertEqual(result.get("car2_connected"), 1)
        self.assertEqual(result.get("car2_soc"), 55)

    async def test_car_sessions_reset_independently_on_connection(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car_charging_power": (500, "W"),
                "car_charging_energy": (10000, "Wh"),
                "car_connected": ("off", None),
                "car_soc": (40, "%"),
                "car2_charging_power": (500, "W"),
                "car2_charging_energy": (20000, "Wh"),
                "car2_connected": ("off", None),
                "car2_soc": (60, "%"),
            }
        )
        initial = await self.sample(coordinator)
        self.assertEqual(initial.get("car_charging_energy_session"), 0)
        self.assertEqual(initial.get("car2_charging_energy_session"), 0)

        self.set_state(coordinator, "car_connected", "on")
        self.set_state(coordinator, "car_charging_energy", 10100, "Wh")
        first_connect = await self.sample(coordinator)
        self.assertEqual(first_connect.get("car_charging_energy_session"), 0)
        self.assertEqual(first_connect.get("car_charging_added_soc"), 0)

        self.set_state(coordinator, "car_charging_energy", 10250, "Wh")
        self.set_state(coordinator, "car_soc", 42, "%")
        self.set_state(coordinator, "car2_connected", "on")
        self.set_state(coordinator, "car2_charging_energy", 20100, "Wh")
        second_connect = await self.sample(coordinator)
        self.assertEqual(second_connect.get("car_charging_energy_session"), 150)
        self.assertEqual(second_connect.get("car_charging_added_soc"), 2)
        self.assertEqual(second_connect.get("car2_charging_energy_session"), 0)
        self.assertEqual(second_connect.get("car2_charging_added_soc"), 0)

        self.set_state(coordinator, "car_charging_energy", 10400, "Wh")
        self.set_state(coordinator, "car_soc", 44, "%")
        self.set_state(coordinator, "car2_charging_energy", 20300, "Wh")
        self.set_state(coordinator, "car2_soc", 63, "%")
        both = await self.sample(coordinator)
        self.assertEqual(both.get("car_charging_energy_session"), 300)
        self.assertEqual(both.get("car2_charging_energy_session"), 200)
        self.assertEqual(both.get("car_charging_added_soc"), 4)
        self.assertEqual(both.get("car2_charging_added_soc"), 3)

        self.set_state(coordinator, "car2_connected", "off")
        await self.sample(coordinator)
        self.set_state(coordinator, "car2_connected", "on")
        self.set_state(coordinator, "car2_charging_energy", 20350, "Wh")
        self.set_state(coordinator, "car2_soc", 64, "%")
        second_reconnect = await self.sample(coordinator)
        self.assertEqual(second_reconnect.get("car_charging_energy_session"), 300)
        self.assertEqual(second_reconnect.get("car2_charging_energy_session"), 0)
        self.assertEqual(second_reconnect.get("car2_charging_added_soc"), 0)

    async def test_discharging_either_car_is_a_solar_source_for_other_loads(self):
        for discharging, charging in (("car", "car2"), ("car2", "car")):
            with self.subTest(discharging=discharging):
                coordinator = self.make_coordinator(
                    {
                        "grid_power": (1000, "W"),
                        "grid_in_energy": (0, "Wh"),
                        f"{discharging}_charging_power": (-1000, "W"),
                        f"{charging}_charging_power": (1000, "W"),
                    },
                    entry_id=discharging,
                )
                result = await self.sample(coordinator, seconds=3600)
                self.assertEqual(result.get("home_power"), 1000)
                self.assertEqual(result.get(f"{discharging}_charging_power"), -1000)
                self.assertEqual(
                    result.get(f"{discharging}_charging_energy_session"), 0
                )
                self.assertEqual(
                    result.get(f"{charging}_charging_energy_session"), 1000
                )
                self.assertAlmostEqual(result.get("home_energy_mix_daily", -1), 0.5)
                self.assertAlmostEqual(
                    result.get(f"{charging}_charging_energy_mix", -1), 0.5
                )
                self.assertAlmostEqual(coordinator._pv_sums["home_energy_daily"], 500)
                self.assertAlmostEqual(coordinator._grid_sums["home_energy_daily"], 500)

    async def test_discharging_car_adds_solar_energy_to_battery_mix(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (0, "W"),
                "grid_in_energy": (0, "Wh"),
                "battery_power": (-1000, "W"),
                "battery_energy": (1000, "Wh"),
                "car2_charging_power": (-1000, "W"),
            },
            initial_battery_energy_mix=0.25,
        )
        result = await self.sample(coordinator, seconds=3600)
        self.assertEqual(result.get("home_power"), 0)
        self.assertAlmostEqual(result.get("battery_energy_mix", -1), 0.625)
        self.assertAlmostEqual(coordinator._pv_sums["battery_energy"], 1250)
        self.assertAlmostEqual(coordinator._grid_sums["battery_energy"], 750)

    async def test_battery_pool_reconciles_to_live_energy_before_first_interval(self):
        MemoryStore.contents["energy_stats_data_test"] = {
            "energy_sums": {"grid_in_energy_daily": 0},
            "pv_sums": {"battery_energy": 8000},
            "grid_sums": {"battery_energy": 2000},
            "last_reset": Clock.current.isoformat(),
        }
        coordinator = self.make_coordinator(
            {
                "grid_power": (0, "W"),
                "grid_in_energy": (0, "Wh"),
                "battery_power": (500, "W"),
                "battery_energy": (2000, "Wh"),
            },
            initial_battery_energy_mix=0.1,
        )
        result = await self.sample(coordinator, seconds=3600)
        self.assertAlmostEqual(result["battery_energy_mix"], 0.8)
        self.assertAlmostEqual(coordinator._pv_sums["battery_energy"], 1200)
        self.assertAlmostEqual(coordinator._grid_sums["battery_energy"], 300)
        self.assertAlmostEqual(result["home_energy_mix_daily"], 0.8)
        self.assertIn("battery_energy_mix", result["incomplete_keys"])
        self.assertIn("home_energy_mix_daily", result["incomplete_keys"])

    async def test_empty_live_battery_clears_the_saved_pool(self):
        MemoryStore.contents["energy_stats_data_test"] = {
            "energy_sums": {"grid_in_energy_daily": 0},
            "pv_sums": {"battery_energy": 500},
            "grid_sums": {"battery_energy": 500},
            "last_reset": Clock.current.isoformat(),
        }
        coordinator = self.make_coordinator(
            {
                "grid_power": (0, "W"),
                "grid_in_energy": (0, "Wh"),
                "battery_power": (0, "W"),
                "battery_energy": (0, "Wh"),
            }
        )
        result = await self.sample(coordinator, seconds=0)
        self.assertEqual(coordinator._pv_sums["battery_energy"], 0)
        self.assertEqual(coordinator._grid_sums["battery_energy"], 0)
        self.assertEqual(result["battery_energy_mix"], 0)

    async def test_unavailable_battery_energy_defers_startup_reconciliation(self):
        MemoryStore.contents["energy_stats_data_test"] = {
            "energy_sums": {"grid_in_energy_daily": 0},
            "pv_sums": {"battery_energy": 8000},
            "grid_sums": {"battery_energy": 2000},
            "last_reset": Clock.current.isoformat(),
        }
        coordinator = self.make_coordinator(
            {
                "grid_power": (0, "W"),
                "grid_in_energy": (0, "Wh"),
                "battery_power": (100, "W"),
                "battery_energy": ("unavailable", None),
            }
        )
        gap = await self.sample(coordinator, seconds=3600)
        self.assertNotIn("battery_energy_mix", gap)
        self.assertNotIn("home_energy_mix_daily", gap)
        self.assertEqual(coordinator._pv_sums["battery_energy"], 8000)
        self.assertEqual(coordinator._grid_sums["battery_energy"], 2000)
        self.assertIn("battery_energy", gap["unavailable_sensors"])

        self.set_state(coordinator, "battery_energy", 1000, "Wh")
        self.set_state(coordinator, "battery_power", 0, "W")
        recovered = await self.sample(coordinator, seconds=3600)
        self.assertAlmostEqual(recovered["battery_energy_mix"], 0.8)
        self.assertAlmostEqual(coordinator._pv_sums["battery_energy"], 800)
        self.assertAlmostEqual(coordinator._grid_sums["battery_energy"], 200)
        self.assertIn("battery_energy_mix", recovered["incomplete_keys"])

    async def test_battery_without_energy_sensor_preserves_saved_pool_with_uncertainty(
        self,
    ):
        MemoryStore.contents["energy_stats_data_test"] = {
            "energy_sums": {"grid_in_energy_daily": 0},
            "pv_sums": {"battery_energy": 300},
            "grid_sums": {"battery_energy": 700},
            "last_reset": Clock.current.isoformat(),
        }
        coordinator = self.make_coordinator(
            {
                "grid_power": (0, "W"),
                "grid_in_energy": (0, "Wh"),
                "battery_power": (100, "W"),
            }
        )
        result = await self.sample(coordinator, seconds=3600)
        self.assertAlmostEqual(coordinator._pv_sums["battery_energy"], 270)
        self.assertAlmostEqual(coordinator._grid_sums["battery_energy"], 630)
        self.assertAlmostEqual(result["battery_energy_mix"], 0.3)
        self.assertIn("battery_energy_mix", result["incomplete_keys"])

    async def test_battery_without_any_known_pool_does_not_invent_zero_energy(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (0, "W"),
                "grid_in_energy": (0, "Wh"),
                "battery_power": (100, "W"),
            }
        )
        result = await self.sample(coordinator, seconds=3600)
        self.assertNotIn("battery_energy_mix", result)
        self.assertNotIn("home_energy_mix_daily", result)
        self.assertNotIn("battery_energy", coordinator._pv_sums)
        self.assertIn("battery_energy_mix", result["incomplete_keys"])

    async def test_battery_discharge_uses_and_reduces_the_stored_mix(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (200, "W"),
                "grid_in_energy": (0, "Wh"),
                "battery_power": (800, "W"),
                "battery_energy": (2000, "Wh"),
            },
            initial_battery_energy_mix=0.625,
        )
        result = await self.sample(coordinator, seconds=3600)
        self.assertAlmostEqual(result.get("battery_energy_mix", -1), 0.625)
        self.assertAlmostEqual(result.get("home_energy_mix_daily", -1), 0.5)
        self.assertAlmostEqual(coordinator._pv_sums["battery_energy"], 750)
        self.assertAlmostEqual(coordinator._grid_sums["battery_energy"], 450)

    async def test_exported_solar_is_not_counted_as_home_consumption(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (-1000, "W"),
                "grid_in_energy": (0, "Wh"),
                "pv_power": (2000, "W"),
            }
        )
        first = await self.sample(coordinator, seconds=3600)
        self.assertAlmostEqual(first.get("home_energy_mix_daily", -1), 1)
        self.assertAlmostEqual(first.get("home_energy_daily", -1), 1000)
        self.set_state(coordinator, "grid_power", 1000, "W")
        self.set_state(coordinator, "pv_power", 0, "W")
        second = await self.sample(coordinator, seconds=3600)
        self.assertAlmostEqual(second.get("home_energy_daily", -1), 2000)
        self.assertAlmostEqual(second.get("home_energy_mix_daily", -1), 0.5)
        self.assertAlmostEqual(coordinator._pv_sums["home_energy_daily"], 1000)
        self.assertAlmostEqual(coordinator._grid_sums["home_energy_daily"], 1000)

    async def test_cumulative_charging_meter_reset_does_not_lose_session_energy(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_charging_power": (1000, "W"),
                "car2_charging_energy": (1000, "Wh"),
                "car2_connected": ("on", None),
            }
        )
        self.assertEqual(
            (await self.sample(coordinator)).get("car2_charging_energy_session"), 0
        )
        self.set_state(coordinator, "car2_charging_energy", 1500, "Wh")
        self.assertEqual(
            (await self.sample(coordinator)).get("car2_charging_energy_session"), 500
        )
        self.set_state(coordinator, "car2_charging_energy", 20, "Wh")
        self.assertEqual(
            (await self.sample(coordinator)).get("car2_charging_energy_session"), 520
        )
        self.set_state(coordinator, "car2_charging_energy", 120, "Wh")
        self.assertEqual(
            (await self.sample(coordinator)).get("car2_charging_energy_session"), 620
        )

    async def test_daily_counter_reset_captures_initial_reading(self):
        Clock.current = datetime(2026, 1, 1, 23, 50, tzinfo=UTC)
        coordinator = self.make_coordinator(
            {
                "grid_power": (0, "W"),
                "grid_in_energy": (500, "Wh"),
                "grid_out_energy": (10000, "Wh"),
            }
        )
        await self.sample(coordinator, seconds=0)
        self.set_state(coordinator, "grid_in_energy", 30, "Wh")
        self.set_state(coordinator, "grid_out_energy", 10100, "Wh")
        first = await self.sample(coordinator, seconds=1200)
        self.assertEqual(first["grid_in_energy_daily"], 30)
        self.assertEqual(first["grid_out_energy_daily"], 0)
        self.assertIn("grid_in_energy_daily", first["incomplete_keys"])
        self.assertIn("grid_out_energy_daily", first["incomplete_keys"])
        self.set_state(coordinator, "grid_in_energy", 50, "Wh")
        self.set_state(coordinator, "grid_out_energy", 10150, "Wh")
        later = await self.sample(coordinator, seconds=600)
        self.assertEqual(later["grid_in_energy_daily"], 50)
        self.assertEqual(later["grid_out_energy_daily"], 50)

    async def test_daily_counter_value_at_exact_reset_is_only_a_baseline(self):
        Clock.current = datetime(2026, 1, 1, 23, 50, tzinfo=UTC)
        coordinator = self.make_coordinator(
            {"grid_power": (0, "W"), "grid_in_energy": (500, "Wh")}
        )
        await self.sample(coordinator, seconds=0)
        self.set_state(coordinator, "grid_in_energy", 30, "Wh")
        at_midnight = await self.sample(coordinator, seconds=600)
        self.assertEqual(at_midnight["grid_in_energy_daily"], 0)
        self.set_state(coordinator, "grid_in_energy", 50, "Wh")
        later = await self.sample(coordinator, seconds=600)
        self.assertEqual(later["grid_in_energy_daily"], 20)

    async def test_unavailable_daily_counter_after_midnight_survives_restart(self):
        Clock.current = datetime(2026, 1, 1, 23, 50, tzinfo=UTC)
        states = {
            "grid_power": (0, "W"),
            "grid_in_energy": (0, "Wh"),
            "grid_out_energy": (500, "Wh"),
        }
        coordinator = self.make_coordinator(states)
        await self.sample(coordinator, seconds=0)
        self.set_state(coordinator, "grid_out_energy", "unavailable")
        gap = await self.sample(coordinator, seconds=1200)
        self.assertNotIn("grid_out_energy_daily", gap)
        states["grid_out_energy"] = (30, "Wh")
        restarted = self.make_coordinator(states)
        recovered = await self.sample(restarted, seconds=5)
        self.assertEqual(recovered["grid_out_energy_daily"], 30)
        self.assertIn("grid_out_energy_daily", recovered["incomplete_keys"])

    async def test_midnight_resets_daily_values_without_resetting_car_sessions(self):
        Clock.current = datetime(2026, 1, 1, 23, 30, tzinfo=UTC)
        coordinator = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (10000, "Wh"),
                "car_charging_power": (500, "W"),
                "car_charging_energy": (1000, "Wh"),
                "car_connected": ("on", None),
                "car2_charging_power": (500, "W"),
                "car2_charging_energy": (2000, "Wh"),
                "car2_connected": ("on", None),
            }
        )
        await self.sample(coordinator, seconds=0)
        self.set_state(coordinator, "grid_in_energy", 10100, "Wh")
        self.set_state(coordinator, "car_charging_energy", 1100, "Wh")
        self.set_state(coordinator, "car2_charging_energy", 2200, "Wh")
        midnight = await self.sample(coordinator, seconds=1800)
        self.assertEqual(midnight.get("grid_in_energy_daily"), 0)
        self.assertEqual(midnight.get("home_energy_daily"), 0)
        self.assertEqual(midnight.get("car_charging_energy_session"), 100)
        self.assertEqual(midnight.get("car2_charging_energy_session"), 200)

        self.set_state(coordinator, "grid_in_energy", 10200, "Wh")
        self.set_state(coordinator, "car_charging_energy", 1200, "Wh")
        self.set_state(coordinator, "car2_charging_energy", 2400, "Wh")
        after = await self.sample(coordinator, seconds=1800)
        self.assertEqual(after.get("grid_in_energy_daily"), 100)
        self.assertEqual(after.get("home_energy_daily"), 500)
        self.assertEqual(after.get("car_charging_energy_session"), 200)
        self.assertEqual(after.get("car2_charging_energy_session"), 400)

    async def test_api_marks_complete_snapshots_without_mutating_data(self):
        coordinator = self.make_coordinator(
            {"grid_power": (1000, "W"), "grid_in_energy": (0, "Wh")}
        )
        await self.sample(coordinator)
        before = copy.deepcopy(coordinator.data)
        payload = json.loads(
            (await api_module.EnergyStatsAPI(coordinator).get(None)).text
        )
        expected = {
            key: value for key, value in before.items() if key != "calculated_keys"
        }
        expected["_energy_stats_snapshot"] = True
        self.assertEqual(payload, expected)
        self.assertEqual(coordinator.data, before)

    async def test_authenticated_api_exposes_car2_without_mutating_coordinator_data(
        self,
    ):
        coordinator = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_charging_power": (500, "W"),
                "car2_charging_limit_power": (1000, "W"),
                "car2_charging_energy": (2500, "Wh"),
                "car2_connected": ("on", None),
                "car2_soc": (70, "%"),
            }
        )
        await self.sample(coordinator)
        view = api_module.EnergyStatsAPI(coordinator)
        response = await view.get(None)
        payload = json.loads(response.text)
        self.assertEqual(view.url, "/api/energy_stats")
        self.assertTrue(view.requires_auth)
        self.assertEqual(response.status, 200)
        for key in (
            "car2_charging_power",
            "car2_charging_limit_power",
            "car2_charging_energy",
            "car2_connected",
            "car2_soc",
            "car2_charging_energy_session",
            "car2_charging_energy_mix",
            "car2_charging_added_soc",
        ):
            self.assertIn(key, payload)
        self.assertNotIn("calculated_keys", payload)
        self.assertIn("calculated_keys", coordinator.data)

    async def test_removing_optional_car2_configuration_does_not_expose_stale_data(
        self,
    ):
        configured = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_charging_power": (1000, "W"),
            }
        )
        await self.sample(configured, seconds=3600)
        reconfigured = self.make_coordinator(
            {"grid_power": (1000, "W"), "grid_in_energy": (0, "Wh")}
        )
        result = await self.sample(reconfigured)
        self.assertFalse(any(key.startswith("car2_") for key in result))

    async def test_car2_initial_soc_is_the_baseline_without_a_plug_sensor(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (1000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_soc": (70, "%"),
            }
        )
        first = await self.sample(coordinator)
        self.assertEqual(first.get("car2_charging_added_soc"), 0)
        self.set_state(coordinator, "car2_soc", 73, "%")
        second = await self.sample(coordinator)
        self.assertEqual(second.get("car2_charging_added_soc"), 3)

    async def test_negative_power_does_not_subtract_charged_session_energy(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_charging_power": (1000, "W"),
            }
        )
        charging = await self.sample(coordinator, seconds=3600)
        self.assertEqual(charging.get("car2_charging_energy_session"), 1000)
        self.set_state(coordinator, "grid_power", 0, "W")
        self.set_state(coordinator, "car2_charging_power", -1000, "W")
        discharging = await self.sample(coordinator, seconds=3600)
        self.assertEqual(discharging.get("car2_charging_energy_session"), 1000)
        self.assertAlmostEqual(discharging.get("home_energy_mix_daily", -1), 0.5)
        self.assertEqual(discharging.get("car2_charging_energy_mix"), 0)

    async def test_reconnection_resets_only_that_cars_session_mix(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (0, "Wh"),
                "pv_power": (0, "W"),
                "car_charging_power": (500, "W"),
                "car_connected": ("on", None),
                "car2_charging_power": (500, "W"),
                "car2_connected": ("on", None),
            }
        )
        await self.sample(coordinator, seconds=0)
        await self.sample(coordinator, seconds=3600)
        self.set_state(coordinator, "car2_connected", "off")
        self.set_state(coordinator, "car2_charging_power", 0, "W")
        await self.sample(coordinator, seconds=0)
        self.set_state(coordinator, "car2_connected", "on")
        self.set_state(coordinator, "car2_charging_power", 500, "W")
        self.set_state(coordinator, "pv_power", 2000, "W")
        self.set_state(coordinator, "grid_power", 0, "W")
        await self.sample(coordinator, seconds=0)
        result = await self.sample(coordinator, seconds=3600)
        self.assertAlmostEqual(result.get("car_charging_energy_mix", -1), 0.5)
        self.assertAlmostEqual(result.get("car2_charging_energy_mix", -1), 1)
        self.assertEqual(result.get("car_charging_energy_session"), 1000)
        self.assertEqual(result.get("car2_charging_energy_session"), 500)

    async def test_changed_meter_entities_rebaseline_without_fabricated_increments(
        self,
    ):
        states = {
            "grid_power": (2000, "W"),
            "grid_in_energy": (1000, "Wh"),
            "car2_charging_energy": (1000, "Wh"),
            "car2_connected": ("on", None),
        }
        before = self.make_coordinator(states)
        await self.sample(before, seconds=0)
        self.set_state(before, "grid_in_energy", 1100, "Wh")
        self.set_state(before, "car2_charging_energy", 1100, "Wh")
        await self.sample(before)

        after = self.make_coordinator(states)
        for key, value in (("grid_in_energy", 6000), ("car2_charging_energy", 4000)):
            entity_id = f"test.replaced_{key}"
            after.sensors[key] = entity_id
            after.hass.states[entity_id] = State(value, "Wh")
        changed = await self.sample(after)
        self.assertEqual(changed["grid_in_energy_daily"], 100)
        self.assertEqual(changed["car2_charging_energy_session"], 100)
        self.assertIn("grid_in_energy_daily", changed["incomplete_keys"])
        self.assertIn("car2_charging_energy_session", changed["incomplete_keys"])

        after.hass.states["test.replaced_grid_in_energy"] = State(6010, "Wh")
        after.hass.states["test.replaced_car2_charging_energy"] = State(4010, "Wh")
        later = await self.sample(after)
        self.assertEqual(later["grid_in_energy_daily"], 110)
        self.assertEqual(later["car2_charging_energy_session"], 110)

    async def test_restart_after_long_outage_marks_power_only_totals_incomplete(self):
        states = {
            "grid_power": (1000, "W"),
            "grid_in_energy": (0, "Wh"),
            "car_charging_power": (500, "W"),
        }
        before = self.make_coordinator(states)
        await self.sample(before, seconds=0)
        await self.sample(before, seconds=3600)
        Clock.current += timedelta(hours=2)
        restarted = self.make_coordinator(states)
        result = await self.sample(restarted, seconds=0)
        self.assertEqual(result["car_charging_energy_session"], 500)
        self.assertEqual(result["home_energy_daily"], 500)
        self.assertIn("car_charging_energy_session", result["incomplete_keys"])
        self.assertIn("home_energy_daily", result["incomplete_keys"])
        later = await self.sample(restarted, seconds=3600)
        self.assertEqual(later["car_charging_energy_session"], 1000)
        self.assertEqual(later["home_energy_daily"], 1000)

    async def test_sessions_and_counter_readings_survive_a_restart(self):
        states = {
            "grid_power": (2000, "W"),
            "grid_in_energy": (100, "Wh"),
            "car_charging_power": (500, "W"),
            "car_charging_energy": (1000, "Wh"),
            "car_connected": ("on", None),
            "car2_charging_power": (500, "W"),
            "car2_charging_energy": (2000, "Wh"),
            "car2_connected": ("on", None),
        }
        before = self.make_coordinator(states)
        await self.sample(before)
        self.set_state(before, "car_charging_energy", 1100, "Wh")
        self.set_state(before, "car2_charging_energy", 2200, "Wh")
        previous = await self.sample(before)
        self.assertEqual(previous.get("car_charging_energy_session"), 100)
        self.assertEqual(previous.get("car2_charging_energy_session"), 200)
        states["car_charging_energy"] = (1200, "Wh")
        states["car2_charging_energy"] = (2300, "Wh")
        restarted = self.make_coordinator(states)
        result = await self.sample(restarted)
        self.assertEqual(result.get("car_charging_energy_session"), 200)
        self.assertEqual(result.get("car2_charging_energy_session"), 300)

    async def test_zero_and_export_only_power_do_not_divide_by_zero(self):
        for grid, pv, car2 in ((0, 0, 0), (-1000, 1000, 0), (-1000, 0, -1000)):
            with self.subTest(grid=grid, pv=pv, car2=car2):
                coordinator = self.make_coordinator(
                    {
                        "grid_power": (grid, "W"),
                        "grid_in_energy": (0, "Wh"),
                        "pv_power": (pv, "W"),
                        "car2_charging_power": (car2, "W"),
                    },
                    entry_id=f"{grid}-{pv}-{car2}",
                )
                result = await self.sample(coordinator)
                self.assertEqual(result.get("home_power"), 0)
                self.assertEqual(result.get("home_energy_mix_daily"), 0)
                self.assertEqual(result.get("car2_charging_energy_mix"), 0)

    async def test_small_power_samples_accumulate_without_per_sample_rounding_loss(
        self,
    ):
        coordinator = self.make_coordinator(
            {
                "grid_power": (2, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_charging_power": (1, "W"),
            }
        )
        result = await self.sample(coordinator, seconds=5)
        for _ in range(11):
            result = await self.sample(coordinator, seconds=5)
        self.assertAlmostEqual(result.get("car2_charging_energy_session", -1), 1 / 60)

    async def test_car2_ha_entities_exist_even_when_initial_power_is_zero(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (0, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_charging_power": (0, "W"),
                "car2_soc": (70, "%"),
            }
        )
        await self.sample(coordinator)
        coordinator.hass.data = {const.DOMAIN: {coordinator.entry_id: coordinator}}
        entities = []
        await sensor_module.async_setup_entry(
            coordinator.hass, coordinator.entry, entities.extend
        )
        by_key = {entity._key: entity for entity in entities}
        for key in (
            "car2_charging_energy_session",
            "car2_charging_energy_mix",
            "car2_charging_added_soc",
        ):
            self.assertIn(key, by_key)
            self.assertEqual(by_key[key]._attr_unique_id, f"test_{key}")
            self.assertEqual(by_key[key].native_value, 0)
            self.assertTrue(by_key[key].available)

    async def test_legacy_power_totals_with_no_sample_time_are_marked_incomplete(self):
        MemoryStore.contents["energy_stats_data_test"] = {
            "energy_sums": {
                "home_energy_daily": 500,
                "car_charging_energy_session": 300,
            },
            "last_reset": Clock.current.isoformat(),
        }
        coordinator = self.make_coordinator(
            {
                "grid_power": (1000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car_charging_power": (500, "W"),
            }
        )
        result = await self.sample(coordinator, seconds=0)
        self.assertEqual(result["home_energy_daily"], 500)
        self.assertEqual(result["car_charging_energy_session"], 300)
        self.assertIn("home_energy_daily", result["incomplete_keys"])
        self.assertIn("car_charging_energy_session", result["incomplete_keys"])

    async def test_legacy_meter_without_entity_identity_is_rebaselined(self):
        MemoryStore.contents["energy_stats_data_test"] = {
            "energy_sums": {"car2_charging_energy_session": 100},
            "baselines": {"car2_charging_energy_session": 1000},
            "last_energy_values": {"car2_charging_energy_session": 1100},
            "last_reset": Clock.current.isoformat(),
            "car2_connected_was": True,
        }
        coordinator = self.make_coordinator(
            {
                "grid_power": (1000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_charging_energy": (5000, "Wh"),
                "car2_connected": ("on", None),
            }
        )
        first = await self.sample(coordinator)
        self.assertEqual(first["car2_charging_energy_session"], 100)
        self.assertIn("car2_charging_energy_session", first["incomplete_keys"])
        self.set_state(coordinator, "car2_charging_energy", 5050, "Wh")
        later = await self.sample(coordinator)
        self.assertEqual(later["car2_charging_energy_session"], 150)

    async def test_legacy_storage_with_missing_soc_baseline_remains_usable(self):
        MemoryStore.contents["energy_stats_data_test"] = {
            "energy_sums": {"car_charging_energy_session": 250},
            "baselines": {
                "car_charging_energy_session": 1000,
                "car_charging_soc": None,
            },
            "pv_sums": {},
            "grid_sums": {},
            "last_reset": Clock.current.isoformat(),
            "car_connected_was": True,
        }
        coordinator = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car_charging_power": (1000, "W"),
                "car_charging_energy": (1300, "Wh"),
                "car_connected": ("on", None),
                "car_soc": (50, "%"),
            }
        )
        result = await self.sample(coordinator)
        self.assertEqual(result.get("car_charging_energy_session"), 250)
        self.assertIn("car_charging_energy_session", result["incomplete_keys"])
        self.assertEqual(result.get("car_charging_added_soc"), 0)
        self.assertIn("car_charging_added_soc", result["incomplete_keys"])

    async def test_disconnect_captures_final_meter_delta_then_freezes_both_cars(self):
        for car in ("car", "car2"):
            with self.subTest(car=car):
                coordinator = self.make_coordinator(
                    {
                        "grid_power": (2000, "W"),
                        "grid_in_energy": (0, "Wh"),
                        f"{car}_charging_energy": (1000, "Wh"),
                        f"{car}_connected": ("on", None),
                    },
                    entry_id=car,
                )
                await self.sample(coordinator, seconds=0)
                self.set_state(coordinator, f"{car}_charging_energy", 1100, "Wh")
                await self.sample(coordinator)
                self.set_state(coordinator, f"{car}_connected", "off")
                self.set_state(coordinator, f"{car}_charging_energy", 1250, "Wh")
                disconnected = await self.sample(coordinator)
                self.assertEqual(disconnected[f"{car}_charging_energy_session"], 250)
                self.set_state(coordinator, f"{car}_charging_energy", 1500, "Wh")
                frozen = await self.sample(coordinator)
                self.assertEqual(frozen[f"{car}_charging_energy_session"], 250)

    async def test_power_only_session_marks_unknown_disconnect_interval(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (1000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_connected": ("on", None),
                "car2_charging_power": (500, "W"),
            }
        )
        await self.sample(coordinator, seconds=0)
        await self.sample(coordinator, seconds=3600)
        self.set_state(coordinator, "car2_connected", "off")
        self.set_state(coordinator, "car2_charging_power", 0, "W")
        disconnected = await self.sample(coordinator, seconds=1800)
        self.assertEqual(disconnected["car2_charging_energy_session"], 500)
        self.assertIn("car2_charging_energy_session", disconnected["incomplete_keys"])
        self.assertIn("car2_charging_energy_mix", disconnected["incomplete_keys"])

    async def test_disconnected_car_does_not_accumulate_standby_into_last_session(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_charging_power": (1000, "W"),
                "car2_charging_energy": (1000, "Wh"),
                "car2_connected": ("on", None),
            }
        )
        await self.sample(coordinator)
        self.set_state(coordinator, "car2_charging_energy", 1100, "Wh")
        self.assertEqual(
            (await self.sample(coordinator)).get("car2_charging_energy_session"), 100
        )
        self.set_state(coordinator, "car2_connected", "off")
        await self.sample(coordinator)
        self.set_state(coordinator, "car2_charging_energy", 1150, "Wh")
        self.assertEqual(
            (await self.sample(coordinator)).get("car2_charging_energy_session"), 100
        )
        self.set_state(coordinator, "car2_connected", "on")
        self.set_state(coordinator, "car2_charging_energy", 1200, "Wh")
        self.assertEqual(
            (await self.sample(coordinator)).get("car2_charging_energy_session"), 0
        )

    async def test_soc_added_freezes_after_unplug_until_next_session(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (1000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_connected": ("on", None),
                "car2_soc": (50, "%"),
            }
        )
        await self.sample(coordinator)
        self.set_state(coordinator, "car2_soc", 55, "%")
        self.assertEqual(
            (await self.sample(coordinator)).get("car2_charging_added_soc"), 5
        )
        self.set_state(coordinator, "car2_connected", "off")
        await self.sample(coordinator)
        self.set_state(coordinator, "car2_soc", 40, "%")
        self.assertEqual(
            (await self.sample(coordinator)).get("car2_charging_added_soc"), 5
        )
        self.set_state(coordinator, "car2_connected", "on")
        self.assertEqual(
            (await self.sample(coordinator)).get("car2_charging_added_soc"), 0
        )

    async def test_mix_allocation_conserves_power_for_both_cars_and_battery(self):
        rng = random.Random(2971)  # noqa: S311 -- deterministic test data
        valid_cases = 0
        for index in range(100):
            grid = rng.choice((-2000, -1000, 0, 1000, 2000, 3000))
            pv = rng.choice((0, 500, 1500, 2500, 3500))
            battery = rng.choice((-2000, -500, 0, 500, 2000))
            car1 = rng.choice((-2000, -500, 0, 500, 1500))
            car2 = rng.choice((-2000, -500, 0, 500, 1500))
            home = grid + pv + battery - car1 - car2
            if home < 0:
                continue
            valid_cases += 1
            Clock.current = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
            coordinator = self.make_coordinator(
                {
                    "grid_power": (grid, "W"),
                    "grid_in_energy": (0, "Wh"),
                    "pv_power": (pv, "W"),
                    "battery_power": (battery, "W"),
                    "battery_energy": (5000, "Wh"),
                    "car_charging_power": (car1, "W"),
                    "car2_charging_power": (car2, "W"),
                },
                entry_id=f"balance-{index}",
                initial_battery_energy_mix=0.4,
            )
            result = await self.sample(coordinator, seconds=3600)
            with self.subTest(grid=grid, pv=pv, battery=battery, car1=car1, car2=car2):
                self.assertEqual(result.get("home_power"), home)
                self.assertAlmostEqual(
                    coordinator._pv_sums["home_energy_daily"]
                    + coordinator._grid_sums["home_energy_daily"],
                    home,
                )
                for car, power in (("car", car1), ("car2", car2)):
                    mix_key = f"{car}_charging_energy"
                    self.assertAlmostEqual(
                        coordinator._pv_sums[mix_key] + coordinator._grid_sums[mix_key],
                        max(power, 0),
                    )
        self.assertGreater(valid_cases, 30)

    async def test_clock_moving_backwards_does_not_remove_session_mix(self):
        coordinator = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (0, "Wh"),
                "car2_charging_power": (1000, "W"),
            }
        )
        await self.sample(coordinator, seconds=3600)
        before = coordinator._grid_sums["car2_charging_energy"]
        await self.sample(coordinator, seconds=-1800)
        self.assertAlmostEqual(coordinator._grid_sums["car2_charging_energy"], before)

    async def test_daily_reset_preserves_car_and_battery_mixes(self):
        Clock.current = datetime(2026, 1, 1, 23, 0, tzinfo=UTC)
        coordinator = self.make_coordinator(
            {
                "grid_power": (2000, "W"),
                "grid_in_energy": (0, "Wh"),
                "pv_power": (0, "W"),
                "battery_power": (0, "W"),
                "battery_energy": (1000, "Wh"),
                "car2_charging_power": (1000, "W"),
                "car2_connected": ("on", None),
            },
            initial_battery_energy_mix=0.5,
        )
        await self.sample(coordinator, seconds=0)
        await self.sample(coordinator, seconds=1800)
        self.set_state(coordinator, "grid_power", 0, "W")
        self.set_state(coordinator, "pv_power", 2000, "W")
        midnight = await self.sample(coordinator, seconds=1800)
        self.assertEqual(midnight.get("home_energy_mix_daily"), 0)
        self.assertAlmostEqual(midnight.get("car2_charging_energy_mix", -1), 0.5)
        self.assertAlmostEqual(midnight.get("battery_energy_mix", -1), 0.5)
        self.assertEqual(midnight.get("car2_charging_energy_session"), 1000)
        after = await self.sample(coordinator, seconds=1800)
        self.assertAlmostEqual(after.get("home_energy_mix_daily", -1), 1)
        self.assertAlmostEqual(after.get("car2_charging_energy_mix", -1), 2 / 3)
        self.assertEqual(after.get("car2_charging_energy_session"), 1500)


if __name__ == "__main__":
    unittest.main()
