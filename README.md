# Energy Stats

Home Assistant custom integration for power, energy and solar-share statistics.
Configure it under **Settings → Devices & services → Energy Stats**. The second
car/charger is optional and can be added to an existing entry with Reconfigure.

## API

`GET /api/energy_stats` requires Home Assistant authentication and returns a
JSON object. Power is in W, energy is in Wh, SoC is in percent, and energy
mixes are fractions from 0 to 1. Configured kW and kWh sensors are converted
to W and Wh. The existing first-car field names are unchanged.

For the optional second car the following fields are available when their
corresponding sensors/calculations are configured:

| Field | Meaning |
| --- | --- |
| `car2_charging_power` | Signed charging power in W. |
| `car2_charging_limit_power` | Charging limit in W. |
| `car2_charging_energy` | Raw cumulative charging-energy meter in Wh. |
| `car2_connected` | Plug state, 1 or 0. |
| `car2_soc` | State of charge in percent. |
| `car2_charging_energy_session` | Charging energy since this car's last connection, in Wh. |
| `car2_charging_energy_mix` | Solar share of energy charged during this session, 0–1. |
| `car2_charging_added_soc` | Change in SoC during this session, in percentage points; may be negative. |

Unconfigured values are omitted. An energy session is available when either
charging power or a charging-energy meter is configured; its mix additionally
requires charging power. Missing or non-finite optional sensors do not prevent
other values from updating. Derived values that need an unknown power are
omitted until it returns. A missing or non-finite required grid-power or
import-energy sensor still makes the update fail.

Every successful API response is a **complete snapshot** marked with
`"_energy_stats_snapshot": true`; clients should replace their previous data,
not merge it. During a sensor outage, `unavailable_sensors` lists the configured
sensor keys that cannot currently be read. `incomplete_keys` lists statistics
whose history cannot be fully reconstructed; the list remains after recovery
until the corresponding daily/session reset, or until a battery pool is known
to be empty. Calculated Home Assistant sensors expose the same condition as the
boolean `energy_stats_incomplete` state attribute. A value may be available
but incomplete: it reflects only the accounted-for part of its history.

## Sign conventions and accounting

- Grid power is positive for import and negative for export.
- PV generation is positive; stationary-battery discharge is positive and
  stationary-battery charging is negative.
- Car charging power is positive when the car consumes energy and negative
  when it supplies energy. Negative car power from **either** car is treated
  as an additional solar source, including for the house and stationary
  battery mixes. This is an accounting assumption, not a measurement of the
  energy's actual origin.
- House power is `grid + PV + battery - car1 - car2`. Solar/grid supply after
  battery charging and export is allocated proportionally to positive house
  and car loads. Battery charging consumes available solar first; exported
  energy is removed proportionally from available sources. With no load the
  previous mix is retained, or 0 if no energy has been accumulated.
- Charging sessions and mixes reset independently on each car's plug sensor
  changing from off to on; daily reset does not reset sessions. A final
  cumulative meter reading is captured on disconnection, then the session is
  frozen. With only sampled power, the exact disconnect time is unknown and
  the last interval is not invented. Without a plug sensor, an automatic
  new-session reset cannot be detected. If an SoC baseline is unavailable,
  the first observed SoC becomes the baseline and the result is incomplete.
- A configured charging-energy sensor should be a nondecreasing cumulative
  **charging/import** meter. A meter reset to zero is detected and its later
  increments are retained, but energy before an unobserved reset is uncertain.
  A signed net-energy meter is not a suitable charging-only counter. Without
  an energy meter, only positive charging power is integrated; discharging
  does not subtract charged energy. Unknown power intervals are skipped,
  including the first interval after recovery. If a configured energy meter
  is temporarily unavailable, sampled power is not substituted: doing so could
  double-count the meter's later increment. Changing a meter entity establishes
  a new baseline while retaining prior totals; legacy storage without a source
  identity is likewise rebaselined and marked incomplete.
- At the daily boundary, a decreasing meter is treated as having reset during
  the gap; its first post-reset reading is counted and marked incomplete if
  the reset timing cannot be verified. For a nondecreasing meter, the delta
  spanning the boundary cannot be split reliably and is not assigned to the
  new day. A reset whose new reading already exceeds the old reading is
  indistinguishable from a monotonic counter; that interval is marked
  incomplete rather than guessed. A reading exactly at the boundary is the new
  baseline. State is persisted across Home Assistant restarts.
- At startup a saved battery pool is scaled to the current measured battery
  energy while retaining its saved solar/grid ratio; an empty battery clears
  the pool. The ratio is only an estimate if energy changed while offline.
  Without an actual-energy sensor, a saved pool is retained but marked
  incomplete; if no pool exists, its mix is unavailable instead of assuming
  an empty battery.

The mix is an estimate based on sampled power and the specified sign
conventions. Stored mixes from before an upgrade cannot be retroactively
corrected.

## Development and tests

Use Python 3.13 and install `requirements.txt`, then run:

```sh
python -m unittest discover -s tests -v
python -m ruff check .
python -m ruff format . --check
```

The suite includes lightweight deterministic tests and smoke tests using the
installed Home Assistant core. `pycares<5` is pinned for the Home Assistant
2025.8 development environment because its pinned `aiodns` is incompatible
with pycares 5.
