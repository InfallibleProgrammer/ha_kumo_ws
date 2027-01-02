# Mitsubishi Comfort (cloud + local) for Home Assistant

Control Mitsubishi Electric heat pumps and mini-splits from Home Assistant through the **Mitsubishi Comfort app's cloud (Kumo Cloud v3)**. Updates arrive live over a WebSocket instead of polling. If you also have local unit credentials, the integration talks to your Wi-Fi adapters directly on your network.

[![Open this repository in the Home Assistant Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=InfallibleProgrammer&repository=ha-kumo-comfort&category=integration)
[![Tests](https://github.com/InfallibleProgrammer/ha-kumo-comfort/actions/workflows/tests.yml/badge.svg)](https://github.com/InfallibleProgrammer/ha-kumo-comfort/actions/workflows/tests.yml)
[![Validate](https://github.com/InfallibleProgrammer/ha-kumo-comfort/actions/workflows/validate.yml/badge.svg)](https://github.com/InfallibleProgrammer/ha-kumo-comfort/actions/workflows/validate.yml)
[![Latest release](https://img.shields.io/github/v/release/InfallibleProgrammer/ha-kumo-comfort)](https://github.com/InfallibleProgrammer/ha-kumo-comfort/releases)

> **Forked from [EnumC/ha_kumo_ws](https://github.com/EnumC/ha_kumo_ws)** and now developed as its own project. Thank you to [EnumC](https://github.com/EnumC) for building the original integration. See [Coming from EnumC's version](#coming-from-enumcs-version).

## Contents

- [Requirements](#requirements)
- [Installation](#installation)
- [Setup](#setup)
- [Supported devices](#supported-devices)
- [What you get](#what-you-get)
- [How data updates](#how-data-updates)
- [Configuration options](#configuration-options)
- [Smart control](#smart-control)
- [Remote temperature sensor](#remote-temperature-sensor)
- [HVAC action](#hvac-action)
- [Examples](#examples)
- [Known limitations](#known-limitations)
- [Troubleshooting](#troubleshooting)
- [Removal](#removal)
- [Coming from EnumC's version](#coming-from-enumcs-version)
- [Security](#security)
- [Development](#development)
- [Credits](#credits)

## Requirements

- **Home Assistant 2026.11 or later.**
- A Mitsubishi Comfort (formerly Kumo Cloud) account with your units added in the app.
- Optional: local unit credentials, to talk to the adapters on your network (see [Setup](#setup)).

## Installation

### Marketplace (recommended)

Click the **Open in Marketplace** button above, or add the repository by hand:

1. In Home Assistant, open **Marketplace** (formerly HACS).
2. Add `https://github.com/InfallibleProgrammer/ha-kumo-comfort` as a custom repository with type **Integration**.
3. Open **Mitsubishi Comfort (cloud + local)**, install it, and restart Home Assistant.

Searching the store for "Mitsubishi Comfort" finds EnumC's version, not this one. If you have that one installed, see [Coming from EnumC's version](#coming-from-enumcs-version).

### Manual

Copy `custom_components/kumo_comfort` from the [latest release](https://github.com/InfallibleProgrammer/ha-kumo-comfort/releases) into the `custom_components` folder of your Home Assistant configuration, then restart Home Assistant.

## Setup

Go to **Settings → Devices & services → Add integration** and pick **Mitsubishi Comfort (cloud + local)**. Choose a setup method:

| Method | When to use it |
|---|---|
| **Cloud websocket only** (recommended) | Most setups. Sign in with your Mitsubishi Comfort email and password, then choose the sites to add. |
| **Existing local unit credential backup** | You used [dlarrick/hass-kumo](https://github.com/dlarrick/hass-kumo) before. Paste the contents of the `kumo_cache.json` it saved in your Home Assistant configuration folder. Units are then reached on your network first, with the cloud as a fallback. Not yet tested on a real adapter, see [Known limitations](#known-limitations). Keep a copy of that file until setup is done. |
| Fetch local credentials from the cloud | Currently broken on Mitsubishi's side; use one of the above. |

During setup you can also map a Home Assistant temperature sensor to each unit (see [Remote temperature sensor](#remote-temperature-sensor)) and turn on [Smart control](#smart-control). Both can be changed later under **Configure**.

Your password is used once, to sign in, and isn't stored. Home Assistant keeps only Kumo's refresh token, which renews itself every time the integration talks to the cloud and stays valid for a year after the last renewal. It's redacted from diagnostics. Existing setups switch over by themselves on their first sign-in after updating. If the token is ever rejected (for example after you change your Mitsubishi password, or if Home Assistant was off for more than a year), Home Assistant shows a repair notice and asks you to sign in again.

## Supported devices

Mitsubishi Electric indoor units that work with the Mitsubishi Comfort app through a Kumo Wi-Fi adapter: wall-mounted, ceiling cassette, ducted and floor units. Each indoor unit becomes one device in Home Assistant.

What a unit can do (modes, fan speeds, vane positions, setpoint range) comes from the unit itself, so the climate entity only offers what your unit supports. For example, some units have no automatic fan speed.

Wireless temperature sensors paired to a unit in the Mitsubishi app (PAC-USWHS003-TH-1) show up as sensors.

## What you get

**Climate entity** for each unit: on/off, modes (heat, cool, auto/heat-cool, dry, fan), target temperature (two setpoints in auto), fan speed and vane direction. Fahrenheit setpoints match the Mitsubishi app's own conversion table, so 70 °F here is 70 °F in the app.

**Sensors and controls**

| Entity | Available on | Notes |
|---|---|---|
| Humidity | units that report it | Unknown while the unit has no reading, for example when its sensor stops reporting. |
| Filter | all | Problem sensor; on when the unit asks for a filter clean. |
| Indoor unit communication | cloud setups | Problem sensor; on when Kumo reports a communication fault between the adapter and the unit. |
| Kumo Cloud connection | cloud setups | Diagnostic. |
| Wi-Fi signal, Two-figure code, Active connection, Link state | all | Diagnostic. The two-figure code is Kumo's unit code. It is not necessarily an error: units running normally often show one (for example A0). |
| Cloud calls (last hour), Cloud rate limit remaining | cloud setups | Diagnostic; Mitsubishi rate-limits cloud calls. |
| Unit room temperature, Setpoint shift | units with a remote temperature sensor | Diagnostic; what the unit measures, and how far cloud steering moved its setpoint. |
| Wireless sensor temperature, battery and signal | units with a paired wireless sensor | |
| Temperature source (select), Local temperature calibration (number), Active thermistor | local credentials | |
| Reboot adapter, Refresh local credentials (buttons) | local credentials | |
| Local connection | local credentials | Diagnostic. |
| Outdoor temperature, Compressor, Compressor frequency, Compressor runtime, Sub mode, Fan stage, Return air temperature | local credentials with CN105 telemetry on | Experimental; see [Configuration options](#configuration-options). |

The integration also provides **diagnostics** (Settings → Devices & services → the integration → ⋮ → Download diagnostics), with credentials, serial numbers, site IDs, addresses and names redacted.

## How data updates

- **Cloud:** Mitsubishi pushes changes over a WebSocket as they happen, so the climate entity normally updates within seconds. If no push arrives for 15 minutes, the integration fetches the state over REST as a backstop.
- **Local** (with local credentials): each unit is polled on your network every 30 seconds by default, and commands go to the adapter directly. If the adapter stops answering, the unit falls back to the cloud and switches back once the adapter recovers.
- **Commands** are queued per unit. Updates that arrive while a command is in flight are checked against it, so the entity doesn't jump back to an old value.

## Configuration options

Open **Settings → Devices & services → Mitsubishi Comfort (cloud + local) → Configure**:

| Section | What it covers |
|---|---|
| Connection | Connection mode (auto: local first, cloud as fallback), local poll interval (only with a local connection), cloud socket idle disconnect, and whether to refresh state when the socket reconnects. |
| Climate | Target temperature step. |
| Smart control | Dynamic fan control and automatic off, per unit. See [Smart control](#smart-control). |
| Network | Pin unit IP addresses, or rescan the network for adapters (local credentials). |
| CN105 telemetry (experimental) | Extra telemetry read over the unit's CN105 bus through the adapter: outdoor temperature, compressor, sub mode and more. Only one local client should talk to a unit at a time. |
| Remote temperature sensor | Map a Home Assistant temperature sensor to a unit. See [Remote temperature sensor](#remote-temperature-sensor). |
| Unit credentials | View, export (as `kumo_cache.json`), import or refresh local unit credentials. |

## Smart control

### Dynamic fan control
- When enabled, the climate entity gets a **Dynamic** fan mode. Picking it lets the integration set the fan speed; picking any other speed hands control back to you.
- The speed scales with how far the room is from the setpoint: the quietest speed at or past the setpoint, the strongest at "Full speed at" or more.
- Speed changes are rate limited and use hysteresis, so the fan doesn't hunt between two speeds. The unit's own fan control is left alone during defrost and hot adjust.
- A speed changed from the remote while Dynamic is active is set back after the hold time.

### Automatic off
- Mitsubishi units keep the indoor fan running after the room reaches the setpoint, and there is no fan-off command. When enabled, the unit is powered off once the room has passed the setpoint by the off margin for the dwell time, and powered back on in the same mode once it drifts back past the restart margin.
- While held off, the climate entity keeps showing the intended mode with action Idle.
- The hold survives Home Assistant restarts. If the room temperature (from the mapped sensor, or else from the unit) stays unavailable for 15 minutes, the unit is powered back on.
- Turning the unit off or changing the mode from Home Assistant, or powering it on externally, cancels the hold. Kumo Cloud sometimes reports a unit as on by mistake, so on a cloud connection the unit is first asked for its status. If it doesn't answer, the next live update decides. Turn the unit off from Home Assistant rather than the remote: an off from the remote can't be seen while the unit is already held off.

### Options

| Option | Default | Range |
|---|---|---|
| Dynamic fan control | Off | |
| Full speed at | 2.0 °C from setpoint | 1.0–5.0 °C |
| Fan hysteresis | 0.25 °C | 0.0–1.0 °C |
| Fan hold (minimum time between speed changes) | 120 s | 30–900 s |
| Automatic off | Off | |
| Off margin (past setpoint before turning off) | 0.5 °C | 0.0–2.0 °C |
| Restart margin (past setpoint before turning back on) | 1.0 °C | 0.5–3.0 °C |
| Dwell (time past the off margin before turning off) | 3 min | 1–30 min |
| Idle dwell (shorter dwell when the unit reports standby or a compressor stop) | 1 min | 0–10 min |
| Minimum on time | 10 min | 0–60 min |
| Minimum off time | 5 min | 3–60 min |

## Remote temperature sensor

A Home Assistant temperature sensor can be mapped to a unit under **Remote temperature sensor** in the options. Units with local credentials receive the sensor reading directly. Units reached only through the cloud are steered instead, as described below.

- With "Manage the temperature source" on, the unit is switched to the sensor, and back to its previous source when the sensor is unavailable for the unavailable timeout (default 30 min) or the mapping is removed. If the unit drops the setting on its own (adapter reset), it is switched back.
- The unit is only switched to the sensor while the sensor is reporting. "Stale after" is derived from the sensor's recorded history (1.5 times its longest reporting gap over the last day, 5 to 30 min), and can be overridden with a custom value.

### Cloud-only units
The Kumo Cloud can't accept a remote temperature, so a unit reached only through the cloud is steered. The integration keeps your target temperature in Home Assistant and adjusts the unit's setpoint so the room sensor reaches it.

- It learns the difference between the unit's own reading and the room sensor while the unit is running, and adds that difference to the setpoint it sends. A slow correction removes any remaining miss.
- The climate entity shows the room sensor temperature and your target, not the shifted setpoint. Smart control uses them too.
- If the sensor is unavailable for the unavailable timeout, or the mapping is removed, the unit setpoint is set back to your target.
- Tuning values are in the collapsed **Cloud steering** section of the unit's remote temperature options.
- A room sensor is recommended for ductless units, which otherwise measure the air returning into the unit. It also improves automatic off.

## HVAC action

| Unit state | hvac_action |
|---|---|
| Off | Off |
| Held off by automatic off | Idle |
| Defrost (status, or CN105 0x09 sub mode) | Defrosting |
| Hot adjust (status), or CN105 0x09 preheat | Preheating |
| Fan mode | Fan |
| Standby (status), CN105 0x09 standby, or CN105 0x06 compressor stopped | Idle |
| Dry | Drying |
| Heat / Cool | Heating / Cooling |
| Auto | Heating or Cooling from the active side, unknown when it can't be told |

The Compressor sensor needs CN105 code 0x06. The 0x03 runtime counter is still exposed as a sensor but isn't used to infer compressor activity, because it rises whenever the unit is on.

## Examples

- **Get told about a unit fault.** Create an automation that sends a notification when the **Indoor unit communication** sensor turns on (reports a problem).
- **Filter reminders.** Notify, or add a to-do item, when **Filter** turns on.
- **Quiet nights.** Use Smart control's Dynamic fan mode with a bedroom temperature sensor mapped to the unit, so the fan runs only as fast as the room needs.
- **Room-accurate comfort on cloud-only units.** Map a sensor near where you sit; cloud steering adjusts the unit's setpoint so that spot reaches your target.

## Known limitations

- **Local control hasn't been tested on a real adapter yet.** It's covered by automated tests only, because the maintainer's unit is cloud-only. If you use it, please [share how it goes](https://github.com/InfallibleProgrammer/ha-kumo-comfort/issues/26).
- **The cloud can't accept a remote temperature.** Cloud-only units use setpoint steering instead (see above). Feeding the sensor reading straight to the unit needs local credentials.
- **Fetching local credentials from the cloud is broken** on Mitsubishi's side. Import a `kumo_cache.json` backup instead.
- **Cloud rate limits.** Mitsubishi limits cloud calls; the integration keeps headroom for your commands, and the two diagnostic sensors show the remaining budget.
- **Filter alerts can lag.** After you clear a filter alert in the app, Home Assistant follows what the cloud reports, which can take a little while to update.
- **Units differ.** Fan speeds, vane positions and modes depend on the unit; unsupported ones aren't offered.
- **CN105 telemetry is experimental.** Only one local client should talk to a unit's CN105 bus at a time.

## Troubleshooting

- **Repair notices.** Home Assistant raises a repair when the cloud login is rejected (sign in again from the notice), when local credentials stop working (refresh or re-import them), or when a mapped remote temperature sensor is lost.
- **A unit stops updating.** Check the **Kumo Cloud connection** and **Indoor unit communication** sensors, and the unit in the Mitsubishi app. If the app can't reach it either, the adapter or the unit needs attention (often a power cycle of the unit's breaker).
- **A unit you removed is still listed.** Once it's gone from your Mitsubishi Comfort account, reload the integration (or wait for the daily refresh), then open the unit's device page and choose **Delete** from the ⋮ menu. Units still in the account can't be deleted, and neither can units that still answer on your network. Entries that only use local credentials have no account to check against, so their units can't be deleted this way.
- **Debug logs.** On the integration's page, choose **Enable debug logging**, reproduce the problem, then **Disable debug logging** to download the log. For local units, the log includes each request to the adapter and its reply, with names, addresses and unknown text hidden. Serial numbers are shortened to their last 4 characters, and passwords and tokens are left out. Home Assistant's own messages aren't changed, so still look through a log before posting it.
- **Diagnostics.** Download diagnostics from the integration's ⋮ menu; sensitive values are redacted.
- **Report problems** with the [bug report form](https://github.com/InfallibleProgrammer/ha-kumo-comfort/issues/new?template=bug_report.yml).

## Versions

Versions follow Home Assistant's format: year, month and release. **2027.1.0** is the first release of January 2027, 2027.1.1 the second. The number says when a release came out, not how much changed, so read the release notes for anything you need to do. Betas end in b1, b2 and so on. Versions up to 2.6.0-beta.8 used the older numbering.

The number isn't the Home Assistant version you need. That is 2026.11 or later for now. Once it is a year old, the last 12 months of Home Assistant will be supported.

## Removal

1. Go to **Settings → Devices & services → Mitsubishi Comfort (cloud + local)**, open the ⋮ menu and choose **Delete**. This removes the devices and entities.
2. Remove the integration from **Marketplace** (or delete `custom_components/kumo_comfort` if you installed it by hand).
3. Restart Home Assistant.

Nothing is changed in your Mitsubishi Comfort account or on the units.

## Moving from the ha_kumo_ws domain

Up to v2.6.0-beta.7, this integration used the domain `ha_kumo_ws`, like EnumC's version. The Marketplace can't update across that change, so it has to be set up again once:

1. Write down your options (such as smart control and room sensors) and any entities you renamed. They aren't kept.
2. If your units have local credentials, export them under **Configure** in the integration. The backup works in the new version.
3. Under **Settings → Devices & services**, delete the integration.
4. Uninstall it in **Marketplace** and restart Home Assistant.
5. [Install this version](#installation), restart, and [set it up](#setup) again.
6. Check the entity IDs. They can come back different, for example `climate.master_bedroom` instead of `climate.master_bedroom_master_bedroom`. Change them back to the old ones, and your dashboards and automations work again and the history continues.
7. If you share units with Apple Home through HomeKit Bridge, reload the bridge. Each unit shows up as a new accessory, so set its room again and add it back to your scenes and automations.

Some sensors, such as humidity, only appear once they have a value.

Don't run both at the same time: they would control the same units.

## Coming from EnumC's version

This project was forked from [EnumC/ha_kumo_ws](https://github.com/EnumC/ha_kumo_ws) and is now developed on its own. It has its own domain, `kumo_comfort`, so a setup made with EnumC's version doesn't carry over. Follow the steps in [Moving from the ha_kumo_ws domain](#moving-from-the-ha_kumo_ws-domain).

Compared with EnumC's version 2.4.1:

- **Your password isn't stored.** Only Kumo's self-renewing refresh token is kept. Existing setups switch over automatically. If you go back, you'll be asked to sign in again.
- **Local units start even if Kumo rejects the login**, as long as every unit has local credentials.
- **Fahrenheit setpoints** use the Mitsubishi Comfort app's own conversion table.
- **A unit no longer jumps back to its old state** about 10 seconds after a command when the cloud reports late.
- **Setpoint steering** starts from the current target when it is turned on again.
- **Units removed from your account** can be deleted in Home Assistant.
- New **Indoor unit communication** problem sensor (cloud setups). The "Error code" sensor is renamed **Two-figure code**; its entity ID is unchanged.
- **Debug logs** show the traffic with local adapters, with private values hidden and serial numbers shortened to their last 4 characters.
- Automated tests, type checks and security scans run on every change, plus a weekly check against the newest Home Assistant release and beta.

Release notes for each version are on the [releases page](https://github.com/InfallibleProgrammer/ha-kumo-comfort/releases).

## Security

Please report vulnerabilities privately as described in the [security policy](SECURITY.md), not in a public issue.

## Development

The integration lives in `custom_components/kumo_comfort/`. The protocol client, `pykumo2/`, holds the cloud REST and socket client, the local adapter client and the state model. Python files stay at 800 lines or fewer, which CI checks.

```bash
uv sync                                  # dev environment (Home Assistant 2026.12.3)
uv run ruff check . && uv run ruff format --check .
uv run mypy custom_components/kumo_comfort
uv run pytest
```

No unit to test on? `tests/simulator.py` simulates real models, so far the PMFY-P06NBMU-ER5 (a one-way ceiling cassette): it takes the integration's commands and sends back the status messages Kumo would. `tests/test_simulator.py` shows how to use it. Each model is based on messages recorded from that unit, in `tests/recordings/<model number>/`. So far they cover heat, fan and off, so recordings of other units and modes are welcome. To make one, turn on debug logging, use the unit, and run:

```bash
uv run python scripts/log_to_recording.py home-assistant.log out/
```

It puts each unit in a folder named after its model number and leaves out serial numbers, IDs and dates. Still read the files before sharing them.

Pull requests are also tested on the oldest supported Home Assistant version, which is set in `hacs.json`.

Pull requests use the [template](.github/pull_request_template.md), a type prefix in the title (`feat:`, `fix:`, `docs:`, `ci:`, `chore:`, `refactor:`) and squash merges.

## Credits

- [EnumC/ha_kumo_ws](https://github.com/EnumC/ha_kumo_ws): the WebSocket integration this project was forked from.
- [dlarrick/hass-kumo](https://github.com/dlarrick/hass-kumo), [jjustinwilson/comfort_HA](https://github.com/jjustinwilson/comfort_HA) and [ventz/kumo-cloud-v3-api-comfort-client](https://github.com/ventz/kumo-cloud-v3-api-comfort-client), whose work EnumC's integration started from.
- The Fahrenheit conversion table comes from [ha-comfort](custom_components/kumo_comfort/pykumo2/NOTICE.md) (MIT).

Licensed under the [MIT License](LICENSE).
