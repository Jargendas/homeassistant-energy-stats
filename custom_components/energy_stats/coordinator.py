"""Energy Stats coordinator integration."""

import logging
import math
from datetime import UTC, datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import CONF_DAILY_RESET, CONF_INITIAL_BATTERY_ENERGY_MIX, SENSOR_KEYS

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY = "energy_stats_data"
ENERGY_SENSOR_RESULTS = {
    "grid_in_energy": "grid_in_energy_daily",
    "grid_out_energy": "grid_out_energy_daily",
    "pv_energy": "pv_energy_daily",
    "car_charging_energy": "car_charging_energy_session",
    "car2_charging_energy": "car2_charging_energy_session",
}


class EnergyStatsCoordinator(DataUpdateCoordinator):
    """Coordinator class for the module."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize coordinator with provided config entry."""
        self.entry = entry
        self.hass = hass
        super().__init__(
            hass=hass,
            logger=_LOGGER,
            name="Energy Stats",
            update_interval=timedelta(seconds=5),
            config_entry=entry,
        )
        self.entry_id = entry.entry_id
        self.sensors = {k: entry.data.get(k) for k in SENSOR_KEYS}

        try:
            self.daily_reset = datetime.strptime(  # noqa: DTZ007
                str(entry.data.get(CONF_DAILY_RESET, "00:00")), "%H:%M"
            ).time()
        except ValueError:
            try:
                self.daily_reset = datetime.strptime(  # noqa: DTZ007
                    str(entry.data.get(CONF_DAILY_RESET, "00:00:00")), "%H:%M:%S"
                ).time()
            except ValueError:
                _LOGGER.exception("Reset time could not be parsed!")

        self.initial_battery_energy_mix = entry.data.get(
            CONF_INITIAL_BATTERY_ENERGY_MIX, 0
        )

        _LOGGER.debug("Initialized daily_reset type:")
        _LOGGER.debug(str(self.daily_reset))
        self._store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}_{entry.entry_id}")

        self._last_update = datetime.now(UTC)
        self._energy_sums = {}  # Daily cumulated energies
        self._last_reset = datetime.now(UTC)
        self._baselines = {}  # Daily baseline to calculate daily energies from total energy sensor # noqa: E501
        self._last_energy_values = {}  # Previous readings of cumulative meters
        self._pending_daily_resets: dict[str, float | None] = {}
        self._energy_sensor_entities: dict[str, str | None] | None = None
        self._soc_deltas = {}  # Last SoC change for each car's session
        self._pending_soc_baselines: set[str] = set()
        self._pv_sums = {}  # Cumulated consumed PV energy for all consumers for energy mix calculation  # noqa: E501
        self._grid_sums = {}  # Cumulated consumed grid energy for all consumers for energy mix calculation  # noqa: E501
        self._unavailable_previous: set[str] = set()
        self._incomplete_keys: set[str] = set()
        self._battery_reconciled = False
        self._storage_loaded = False
        self._failed_update = False
        self._car_connected_was = False  # To detect car connection event
        self._car2_connected_was = False

        _LOGGER.info("Update interval is %s", self.update_interval)

    async def _async_update_data(self) -> dict[str, float | bool | list[str]]:  # noqa: C901, PLR0912, PLR0915
        _LOGGER.debug("Executing _async_update_data")

        # Initialize
        if not self._storage_loaded:
            stored = await self._store.async_load()
            if stored:
                self._energy_sums = stored.get("energy_sums", {})
                self._baselines = stored.get("baselines", {})
                self._last_energy_values = stored.get("last_energy_values", {})
                self._pending_daily_resets = stored.get("pending_daily_resets", {})
                self._energy_sensor_entities = stored.get("energy_sensor_entities")
                self._soc_deltas = stored.get("soc_deltas", {})
                self._pending_soc_baselines = set(
                    stored.get("pending_soc_baselines", [])
                )
                self._pv_sums = stored.get("pv_sums", {})
                self._grid_sums = stored.get("grid_sums", {})
                self._unavailable_previous = set(stored.get("unavailable_previous", []))
                self._incomplete_keys = set(stored.get("incomplete_keys", []))
                self._last_reset = datetime.fromisoformat(stored.get("last_reset"))
                last_sample_time = stored.get("last_sample_time")
                if last_sample_time:
                    try:
                        saved_at = datetime.fromisoformat(last_sample_time)
                        self._failed_update = (
                            datetime.now(UTC) - saved_at > self.update_interval
                        )
                    except (TypeError, ValueError):
                        self._failed_update = True
                else:
                    # Stored power-integrated totals cannot cover an unknown gap.
                    for key in (
                        "home_energy_daily",
                        "car_charging_energy_session",
                        "car2_charging_energy_session",
                    ):
                        if key in self._energy_sums:
                            self._incomplete_keys.add(key)
                self._car_connected_was = stored.get("car_connected_was", False)
                self._car2_connected_was = stored.get("car2_connected_was", False)
                self._sanitize_stored_values()
                if self._energy_sensor_entities is None:
                    # Legacy storage has no source identity; old readings cannot
                    # safely be compared with the currently configured entity.
                    for sensor_key, result_key in ENERGY_SENSOR_RESULTS.items():
                        if self.sensors.get(sensor_key) and (
                            result_key in self._baselines
                            or result_key in self._last_energy_values
                        ):
                            self._baselines.pop(result_key, None)
                            self._last_energy_values.pop(result_key, None)
                            self._incomplete_keys.add(result_key)
            else:
                self._energy_sums = {}
                self._baselines = {}
                self._last_energy_values = {}
                self._soc_deltas = {}
                self._pv_sums = {}
                self._grid_sums = {}
                self._last_reset = datetime.now(UTC)
                self._car_connected_was = False
                self._car2_connected_was = False
            self._storage_loaded = True

        if self._energy_sensor_entities is not None:
            for sensor_key, result_key in ENERGY_SENSOR_RESULTS.items():
                if self._energy_sensor_entities.get(sensor_key) != self.sensors.get(
                    sensor_key
                ):
                    self._baselines.pop(result_key, None)
                    self._last_energy_values.pop(result_key, None)
                    self._pending_daily_resets.pop(result_key, None)
                    self._incomplete_keys.add(result_key)
        self._energy_sensor_entities = {
            key: self.sensors.get(key) for key in ENERGY_SENSOR_RESULTS
        }

        now = datetime.now(UTC)
        elapsed_h = (
            max((now - self._last_update).total_seconds() / 3600.0, 0.0)
            if self._last_update
            else 0.0
        )
        self._last_update = now

        state = self.hass.states

        result = {}
        self._calculated_keys = []

        # Get sensor value
        def get_value(entity_id: str) -> float | bool | None:
            if not entity_id:
                return None
            st = state.get(entity_id)
            if not st or st.state in ("unknown", "unavailable", None):
                return None
            try:
                val = float(st.state)

                unit = st.attributes.get("unit_of_measurement")
                if unit:
                    unit = unit.lower()
                    if unit in ("kw", "kwatt", "kilowatt"):
                        val = val * 1000  # → W
                    if unit in ("kwh", "kwhours", "kilowatt-hour", "kilowatt hour"):
                        val = val * 1000  # → Wh

                return val if math.isfinite(val) else None

            except (ValueError, TypeError):
                if st.state == "on":
                    return True
                if st.state == "off":
                    return False
                return None

        # Optional sensors may be temporarily unavailable; distinguish them from
        # unconfigured sensors so an unknown contribution is never treated as zero.
        raw_vals = {}
        unavailable = set()
        for key, (_kind, requirement) in SENSOR_KEYS.items():
            entity_id = self.sensors.get(key)
            value = get_value(entity_id) if entity_id else None
            raw_vals[key] = value
            if entity_id and value is None:
                unavailable.add(key)
                if requirement == "mandatory":
                    self._failed_update = True
                    message = f"Entity {entity_id} is not ready!"
                    raise UpdateFailed(message)

        power_keys = {
            "grid_power",
            "pv_power",
            "battery_power",
            "car_charging_power",
            "car2_charging_power",
        }
        power_now_known = not (unavailable & power_keys)
        power_interval_known = (
            power_now_known
            and not self._failed_update
            and not (self._unavailable_previous & power_keys)
        )

        def power_elapsed(key: str, interval: float) -> float:
            if (
                self._failed_update
                or key in unavailable
                or key in self._unavailable_previous
            ):
                return 0.0
            return interval

        # Reset only daily statistics, before producing the current snapshot.
        local_tz = dt_util.DEFAULT_TIME_ZONE
        local_date = dt_util.now(time_zone=local_tz).date()
        reset_time_utc = (
            datetime.combine(local_date, self.daily_reset)
            .replace(tzinfo=local_tz)
            .astimezone(UTC)
        )
        if reset_time_utc > now:
            reset_time_utc = (
                datetime.combine(local_date - timedelta(days=1), self.daily_reset)
                .replace(tzinfo=local_tz)
                .astimezone(UTC)
            )
        daily_elapsed_h = elapsed_h
        if self._last_reset < reset_time_utc <= now:
            _LOGGER.info("Energy Stats: Resetting daily values to 0.")
            for sensor_key, result_key in ENERGY_SENSOR_RESULTS.items():
                if result_key.endswith("_daily") and self.sensors.get(sensor_key):
                    if now == reset_time_utc and raw_vals[sensor_key] is not None:
                        # Nothing can have accumulated in the new day yet.
                        self._pending_daily_resets[result_key] = None
                    else:
                        self._pending_daily_resets[result_key] = (
                            self._last_energy_values.get(
                                result_key, self._pending_daily_resets.get(result_key)
                            )
                        )
            for key in (
                "grid_in_energy_daily",
                "grid_out_energy_daily",
                "pv_energy_daily",
                "home_energy_daily",
            ):
                self._energy_sums.pop(key, None)
                self._baselines.pop(key, None)
                self._last_energy_values.pop(key, None)
            self._pv_sums.pop("home_energy_daily", None)
            self._grid_sums.pop("home_energy_daily", None)
            self._incomplete_keys.difference_update(
                {
                    "grid_in_energy_daily",
                    "grid_out_energy_daily",
                    "pv_energy_daily",
                    "home_energy_daily",
                    "home_energy_mix_daily",
                }
            )
            if now > reset_time_utc:
                self._incomplete_keys.update(self._pending_daily_resets)
            daily_elapsed_h = min(
                elapsed_h, max((now - reset_time_utc).total_seconds() / 3600.0, 0.0)
            )
            self._last_reset = now

        # A session begins when its own plug sensor changes from off to on.
        newly_connected = {}
        newly_disconnected = {}
        session_active = {}
        plug_interval_known = {}
        for car in ("car", "car2"):
            plug_key = f"{car}_connected"
            previous = getattr(self, f"_{car}_connected_was")
            plug_unknown = plug_key in unavailable
            plug_interval_known[car] = not (
                plug_unknown
                or plug_key in self._unavailable_previous
                or (self._failed_update and self.sensors.get(plug_key))
            )
            if self._failed_update and self.sensors.get(plug_key):
                session_key = f"{car}_charging_energy_session"
                self._baselines.pop(session_key, None)
                self._last_energy_values.pop(session_key, None)
            connected = previous if plug_unknown else bool(raw_vals[plug_key])
            session_active[car] = not self.sensors.get(plug_key) or (
                not plug_unknown and connected
            )
            newly_connected[car] = not plug_unknown and connected and not previous
            newly_disconnected[car] = (
                not plug_unknown
                and raw_vals[plug_key] is not None
                and previous
                and not connected
            )
            if newly_connected[car]:
                session_key = f"{car}_charging_energy_session"
                energy_key = f"{car}_charging_energy"
                soc_key = f"{car}_charging_soc"
                self._energy_sums[session_key] = 0.0
                if raw_vals[energy_key] is not None:
                    self._baselines[session_key] = raw_vals[energy_key]
                    self._last_energy_values[session_key] = raw_vals[energy_key]
                else:
                    self._baselines.pop(session_key, None)
                    self._last_energy_values.pop(session_key, None)
                if raw_vals[f"{car}_soc"] is not None:
                    self._baselines[soc_key] = raw_vals[f"{car}_soc"]
                    self._pending_soc_baselines.discard(car)
                elif self.sensors.get(f"{car}_soc"):
                    self._baselines.pop(soc_key, None)
                    self._soc_deltas.pop(car, None)
                    self._pending_soc_baselines.add(car)
                self._pv_sums.pop(energy_key, None)
                self._grid_sums.pop(energy_key, None)
                self._incomplete_keys.difference_update(
                    {session_key, f"{energy_key}_mix", f"{car}_charging_added_soc"}
                )
                if car in self._pending_soc_baselines:
                    self._incomplete_keys.add(f"{car}_charging_added_soc")
            if not plug_interval_known[car] and (elapsed_h > 0 or self._failed_update):
                energy_key = f"{car}_charging_energy"
                session_key = f"{energy_key}_session"
                if self.sensors.get(energy_key) or self.sensors.get(
                    f"{car}_charging_power"
                ):
                    self._incomplete_keys.add(session_key)
                if self.sensors.get(f"{car}_charging_power"):
                    self._incomplete_keys.add(f"{energy_key}_mix")
                if self.sensors.get(f"{car}_soc"):
                    self._incomplete_keys.add(f"{car}_charging_added_soc")
            if plug_unknown:
                session_key = f"{car}_charging_energy_session"
                self._baselines.pop(session_key, None)
                self._last_energy_values.pop(session_key, None)
            else:
                setattr(self, f"_{car}_connected_was", connected)

        # Momentary powers
        if raw_vals["grid_power"] is not None:
            result["grid_power"] = raw_vals["grid_power"]

        if raw_vals["car_charging_power"] is not None:
            result["car_charging_power"] = raw_vals["car_charging_power"]

        if raw_vals["car_charging_limit_power"] is not None:
            result["car_charging_limit_power"] = raw_vals["car_charging_limit_power"]

        for key in (
            "car2_charging_power",
            "car2_charging_limit_power",
            "car2_charging_energy",
        ):
            if raw_vals[key] is not None:
                result[key] = raw_vals[key]

        if raw_vals["pv_power"] is not None:
            result["pv_power"] = raw_vals["pv_power"]

        if raw_vals["battery_power"] is not None:
            result["battery_power"] = raw_vals["battery_power"]

        if power_now_known:
            result["home_power"] = (
                result.get("grid_power", 0.0)
                + result.get("pv_power", 0.0)
                + result.get("battery_power", 0.0)
                - result.get("car_charging_power", 0.0)
                - result.get("car2_charging_power", 0.0)
            )

        # Other momentary values
        if raw_vals["car_connected"] is not None:
            result["car_connected"] = int(raw_vals["car_connected"])

        if raw_vals["car_soc"] is not None:
            result["car_soc"] = raw_vals["car_soc"]

        if raw_vals["car2_connected"] is not None:
            result["car2_connected"] = int(raw_vals["car2_connected"])

        if raw_vals["car2_soc"] is not None:
            result["car2_soc"] = raw_vals["car2_soc"]

        for car in ("car", "car2"):
            soc = raw_vals[f"{car}_soc"]
            if soc is None or f"{car}_connected" in unavailable:
                continue
            baseline_key = f"{car}_charging_soc"
            if car in self._pending_soc_baselines:
                if not session_active[car] and not newly_disconnected[car]:
                    continue
                self._baselines[baseline_key] = soc
                self._pending_soc_baselines.discard(car)
            baseline_soc = self._baselines.get(baseline_key)
            if baseline_soc is None:
                baseline_soc = soc
                self._baselines[baseline_key] = baseline_soc
                self._incomplete_keys.add(f"{car}_charging_added_soc")
            if (
                session_active[car]
                or newly_disconnected[car]
                or car not in self._soc_deltas
            ):
                self._soc_deltas[car] = soc - baseline_soc
            added_key = f"{car}_charging_added_soc"
            result[added_key] = self._soc_deltas[car]
            self._calculated_keys.append(added_key)

        if raw_vals["battery_energy"] is not None:
            result["battery_energy"] = raw_vals["battery_energy"]

        # Energies
        for key in ("grid_out_energy", "pv_energy"):
            if key in unavailable:
                self._incomplete_keys.add(ENERGY_SENSOR_RESULTS[key])
        self._update_energy(
            "grid_in_energy_daily",
            raw_vals["grid_in_energy"],
            raw_vals["grid_power"],
            daily_elapsed_h,
        )
        self._update_energy(
            "grid_out_energy_daily",
            raw_vals["grid_out_energy"],
            -raw_vals["grid_power"]
            if raw_vals["grid_power"] is not None
            and "grid_out_energy" not in unavailable
            else None,
            power_elapsed("grid_power", daily_elapsed_h),
        )
        self._update_energy(
            "pv_energy_daily",
            raw_vals["pv_energy"],
            raw_vals["pv_power"] if "pv_energy" not in unavailable else None,
            power_elapsed("pv_power", daily_elapsed_h),
        )
        if (
            not self.sensors.get("pv_energy")
            and self.sensors.get("pv_power")
            and (
                power_elapsed("pv_power", daily_elapsed_h) < daily_elapsed_h
                or self._failed_update
            )
        ):
            self._incomplete_keys.add("pv_energy_daily")
        if not self.sensors.get("grid_out_energy") and self._failed_update:
            self._incomplete_keys.add("grid_out_energy_daily")
        for car in ("car", "car2"):
            session_key = f"{car}_charging_energy_session"
            energy_key = f"{car}_charging_energy"
            power_key = f"{car}_charging_power"
            energy = raw_vals[energy_key]
            power = raw_vals[power_key]
            if newly_disconnected[car] and elapsed_h > 0:
                if not self.sensors.get(energy_key) and self.sensors.get(power_key):
                    self._incomplete_keys.add(session_key)
                if self.sensors.get(power_key):
                    self._incomplete_keys.add(f"{energy_key}_mix")
            if energy_key in unavailable and (
                session_active[car] or newly_disconnected[car]
            ):
                self._incomplete_keys.add(session_key)
            if energy_key in unavailable or f"{car}_connected" in unavailable:
                continue
            interval = (
                power_elapsed(power_key, elapsed_h) if plug_interval_known[car] else 0.0
            )
            if (
                not self.sensors.get(energy_key)
                and self.sensors.get(power_key)
                and session_active[car]
                and not newly_connected[car]
                and (interval < elapsed_h or self._failed_update)
            ):
                self._incomplete_keys.add(session_key)
            if (
                newly_disconnected[car]
                and energy is not None
                and plug_interval_known[car]
            ):
                self._update_energy(session_key, energy, None, 0.0)
            elif not session_active[car] and (energy is not None or power is not None):
                self._energy_sums.setdefault(session_key, 0.0)
                self._calculated_keys.append(session_key)
            else:
                self._update_energy(
                    session_key,
                    energy,
                    power,
                    0.0 if newly_connected[car] else interval,
                )
        if not power_interval_known and (daily_elapsed_h > 0 or self._failed_update):
            self._incomplete_keys.add("home_energy_daily")
        self._update_energy(
            "home_energy_daily",
            None,
            result.get("home_power"),
            daily_elapsed_h if power_interval_known else 0.0,
        )

        # Do not expose stored values for sensors removed during reconfiguration.
        result.update(
            {
                key: self._energy_sums[key]
                for key in self._calculated_keys
                if key in self._energy_sums
            }
        )

        # Energy Mixes
        def _mix_ratio(key: str) -> float:
            pv_sum = self._pv_sums.get(key, 0.0)
            grid_sum = self._grid_sums.get(key, 0.0)
            total = pv_sum + grid_sum
            return pv_sum / total if total > 0 else 0

        # A discharging vehicle is treated as an additional solar source.
        solar_power = (
            max(result.get("pv_power", 0.0), 0.0)
            + max(-result.get("car_charging_power", 0.0), 0.0)
            + max(-result.get("car2_charging_power", 0.0), 0.0)
        )
        battery_power = result.get("battery_power", 0.0)
        battery_mix_for_load = 0.0
        if not self._battery_reconciled:
            actual = raw_vals["battery_energy"]
            if actual is not None:
                saved_pv = self._pv_sums.get("battery_energy", 0.0)
                saved_grid = self._grid_sums.get("battery_energy", 0.0)
                saved_total = saved_pv + saved_grid
                ratio = (
                    saved_pv / saved_total
                    if saved_total > 0
                    else self.initial_battery_energy_mix
                )
                actual = max(actual, 0.0)
                self._pv_sums["battery_energy"] = actual * ratio
                self._grid_sums["battery_energy"] = actual * (1 - ratio)
                if actual == 0:
                    self._incomplete_keys.discard("battery_energy_mix")
                elif saved_total > 0 and (actual != saved_total or self._failed_update):
                    # The amount is known, but its composition during downtime is not.
                    self._incomplete_keys.add("battery_energy_mix")
                self._battery_reconciled = True
            elif not self.sensors.get("battery_energy"):
                if self.sensors.get("battery_power"):
                    self._incomplete_keys.add("battery_energy_mix")
                self._battery_reconciled = (
                    "battery_energy" in self._pv_sums
                    and "battery_energy" in self._grid_sums
                )

        mix_now_known = power_now_known and (
            self._battery_reconciled or not self.sensors.get("battery_power")
        )
        mix_interval_known = (
            power_interval_known
            and mix_now_known
            and "battery_energy" not in self._unavailable_previous
        )
        mix_elapsed_h = elapsed_h if mix_interval_known else 0.0
        if not mix_interval_known and (elapsed_h > 0 or self._failed_update):
            if daily_elapsed_h > 0 or self._failed_update:
                self._incomplete_keys.add("home_energy_mix_daily")
            if self.sensors.get("battery_power"):
                self._incomplete_keys.add("battery_energy_mix")
            for car in ("car", "car2"):
                if (
                    self.sensors.get(f"{car}_charging_power")
                    and session_active[car]
                    and not newly_connected[car]
                ):
                    self._incomplete_keys.add(f"{car}_charging_energy_mix")
        if raw_vals["battery_power"] is not None and self._battery_reconciled:
            if "battery_energy" not in self._pv_sums:  # Initialize sums
                self._pv_sums["battery_energy"] = (
                    result.get("battery_energy", 0.0) * self.initial_battery_energy_mix
                )
                self._grid_sums["battery_energy"] = result.get(
                    "battery_energy", 0.0
                ) * (1 - self.initial_battery_energy_mix)

            battery_mix_for_load = _mix_ratio("battery_energy")
            if battery_power > 0:  # Discharge
                discharged = battery_power * mix_elapsed_h
                self._pv_sums["battery_energy"] = max(
                    0.0,
                    self._pv_sums["battery_energy"] - discharged * battery_mix_for_load,
                )
                self._grid_sums["battery_energy"] = max(
                    0.0,
                    self._grid_sums["battery_energy"]
                    - discharged * (1 - battery_mix_for_load),
                )
            else:  # Charge
                self._add_mix_energy(
                    "battery_energy",
                    min(-battery_power, solar_power),
                    max(-battery_power - solar_power, 0.0),
                    elapsed_h=mix_elapsed_h,
                )
            if power_now_known:
                result["battery_energy_mix"] = _mix_ratio("battery_energy")
                self._calculated_keys.append("battery_energy_mix")

        # Only positive home/car powers are consumers when allocating sources.
        home_demand = max(result.get("home_power", 0.0), 0.0)
        car_demand = {
            car: max(result.get(f"{car}_charging_power", 0.0), 0.0)
            for car in ("car", "car2")
        }
        total_demand = home_demand + sum(car_demand.values())
        if (
            battery_power > 0
            and "battery_energy_mix" in self._incomplete_keys
            and mix_elapsed_h > 0
        ):
            if home_demand > 0 and daily_elapsed_h > 0:
                self._incomplete_keys.add("home_energy_mix_daily")
            for car, demand in car_demand.items():
                if demand > 0 and session_active[car] and not newly_connected[car]:
                    self._incomplete_keys.add(f"{car}_charging_energy_mix")
        if mix_now_known:
            self._add_mix_energy(
                "home_energy_daily",
                solar_power,
                result.get("grid_power", 0.0),
                result.get("battery_power", 0.0),
                battery_mix_for_load,
                daily_elapsed_h if mix_interval_known else 0.0,
                usage_factor=home_demand / total_demand if total_demand else 0.0,
            )
            result["home_energy_mix_daily"] = _mix_ratio("home_energy_daily")
            self._calculated_keys.append("home_energy_mix_daily")

        for car in ("car", "car2"):
            if (
                not mix_now_known
                or raw_vals[f"{car}_charging_power"] is None
                or f"{car}_connected" in unavailable
            ):
                continue
            mix_key = f"{car}_charging_energy"
            self._add_mix_energy(
                mix_key,
                solar_power,
                result.get("grid_power", 0.0),
                result.get("battery_power", 0.0),
                battery_mix_for_load,
                0.0
                if newly_connected[car]
                or not session_active[car]
                or not plug_interval_known[car]
                else mix_elapsed_h,
                usage_factor=car_demand[car] / total_demand if total_demand else 0.0,
            )
            result[f"{mix_key}_mix"] = _mix_ratio(mix_key)
            self._calculated_keys.append(f"{mix_key}_mix")

        # Finalize
        if unavailable:
            result["unavailable_sensors"] = sorted(unavailable)
        if self._incomplete_keys:
            result["incomplete_keys"] = sorted(self._incomplete_keys)
        self._unavailable_previous = unavailable
        self._failed_update = False
        result["calculated_keys"] = self._calculated_keys

        try:
            await self._store.async_save(
                {
                    "energy_sums": self._energy_sums,
                    "pv_sums": self._pv_sums,
                    "grid_sums": self._grid_sums,
                    "baselines": self._baselines,
                    "last_energy_values": self._last_energy_values,
                    "pending_daily_resets": self._pending_daily_resets,
                    "energy_sensor_entities": self._energy_sensor_entities,
                    "soc_deltas": self._soc_deltas,
                    "pending_soc_baselines": sorted(self._pending_soc_baselines),
                    "unavailable_previous": sorted(self._unavailable_previous),
                    "incomplete_keys": sorted(self._incomplete_keys),
                    "last_reset": self._last_reset.isoformat(),
                    "last_sample_time": now.isoformat(),
                    "car_connected_was": self._car_connected_was,
                    "car2_connected_was": self._car2_connected_was,
                }
            )
        except Exception:
            _LOGGER.exception("Error while saving stats")

        _LOGGER.debug("Done running update: %s ", str(result))

        return result

    def _sanitize_stored_values(self) -> None:
        """Discard corrupt numeric state without attributing energy to a source."""
        invalid = set()
        for mapping in (
            self._energy_sums,
            self._baselines,
            self._last_energy_values,
            self._pending_daily_resets,
        ):
            for key, value in list(mapping.items()):
                if isinstance(value, (float, int)) and not math.isfinite(value):
                    mapping.pop(key)
                    invalid.add(key)
        for key in invalid:
            self._baselines.pop(key, None)
            self._last_energy_values.pop(key, None)
            self._pending_daily_resets.pop(key, None)
            if key.endswith("_charging_soc"):
                car = key.removesuffix("_charging_soc")
                self._soc_deltas.pop(car, None)
                self._pending_soc_baselines.add(car)
                self._incomplete_keys.add(f"{car}_charging_added_soc")
            else:
                self._incomplete_keys.add(key)

        for car, value in list(self._soc_deltas.items()):
            if isinstance(value, (float, int)) and not math.isfinite(value):
                self._soc_deltas.pop(car)
                self._incomplete_keys.add(f"{car}_charging_added_soc")

        bad_mix_keys = {
            key
            for mapping in (self._pv_sums, self._grid_sums)
            for key, value in mapping.items()
            if isinstance(value, (float, int)) and not math.isfinite(value)
        }
        for key in bad_mix_keys:
            self._pv_sums.pop(key, None)
            self._grid_sums.pop(key, None)
            mix_key = (
                "home_energy_mix_daily" if key == "home_energy_daily" else f"{key}_mix"
            )
            self._incomplete_keys.add(mix_key)
        if invalid or bad_mix_keys:
            _LOGGER.warning("Discarded non-finite Energy Stats storage values")

    def _update_energy(
        self,
        key: str,
        energy_sensor_value: float | None,
        power_sensor_value: float | None,
        elapsed_h: float,
    ) -> None:
        """Update daily energy values, either by using the energy sensor or by integrating the power sensor value."""  # noqa: E501
        if energy_sensor_value is not None:
            if key in self._pending_daily_resets:
                previous = self._pending_daily_resets.pop(key)
                if previous is not None and energy_sensor_value < previous:
                    # A decrease establishes that a counter reset occurred in the gap.
                    self._energy_sums[key] = max(energy_sensor_value, 0.0)
                    self._baselines[key] = 0.0
                else:
                    # A monotonic delta straddles the boundary and cannot be split.
                    self._energy_sums.setdefault(key, 0.0)
                    self._baselines[key] = energy_sensor_value
                self._last_energy_values[key] = energy_sensor_value
                self._calculated_keys.append(key)
                return
            previous = self._last_energy_values.get(key)
            if previous is None:
                # Preserve totals created by older versions when migrating.
                baseline = self._baselines.get(key)
                if baseline is None:
                    self._baselines[key] = energy_sensor_value
                    self._energy_sums.setdefault(key, 0.0)
                else:
                    self._energy_sums[key] = max(
                        self._energy_sums.get(key, 0.0),
                        energy_sensor_value - baseline,
                        0.0,
                    )
            else:
                delta = energy_sensor_value - previous
                if delta < 0:  # A cumulative meter was reset or replaced.
                    delta = max(energy_sensor_value, 0.0)
                    self._incomplete_keys.add(key)
                self._energy_sums[key] = self._energy_sums.get(key, 0.0) + delta
            self._last_energy_values[key] = energy_sensor_value
            self._calculated_keys.append(key)
            return

        if power_sensor_value is not None:
            prev = self._energy_sums.get(key, 0.0)
            self._energy_sums[key] = prev + max(power_sensor_value, 0.0) * max(
                elapsed_h, 0.0
            )
            self._calculated_keys.append(key)

    def _add_mix_energy(  # noqa: PLR0913
        self,
        key: str,
        pv_power: float | None,
        grid_power: float | None,
        battery_power: float | None = None,
        battery_pv_factor: float | None = None,
        elapsed_h: float = 0.0,
        usage_factor: float | None = None,
    ) -> None:
        """Accumulate consumed PV and grid energies."""
        if pv_power is None:
            pv_power = 0
        if grid_power is None:
            grid_power = 0
        grid_export = max(-grid_power, 0.0)
        grid_power = max(grid_power, 0.0)

        if battery_power is not None:
            if battery_power > 0:  # Discharging
                if battery_pv_factor is not None:
                    grid_power += (1 - battery_pv_factor) * battery_power
                    pv_power += battery_pv_factor * battery_power
                else:
                    grid_power += battery_power
            elif -battery_power < pv_power:
                pv_power -= -battery_power
            else:
                grid_power -= -battery_power - pv_power
                pv_power = 0

        pv_power = max(0.0, pv_power)
        grid_power = max(0.0, grid_power)
        available = pv_power + grid_power
        if available > 0 and grid_export:
            retained = 1 - min(grid_export / available, 1.0)
            pv_power *= retained
            grid_power *= retained
        pv_part = pv_power * elapsed_h
        grid_part = grid_power * elapsed_h

        if usage_factor is not None:
            pv_part = pv_part * usage_factor
            grid_part = grid_part * usage_factor

        self._pv_sums[key] = self._pv_sums.get(key, 0.0) + pv_part
        self._grid_sums[key] = self._grid_sums.get(key, 0.0) + grid_part

        self._pv_sums[key] = max(self._pv_sums[key], 0.0)
        self._grid_sums[key] = max(self._grid_sums[key], 0.0)

        _LOGGER.debug("%s: %f, %f", key, self._pv_sums[key], self._grid_sums[key])
