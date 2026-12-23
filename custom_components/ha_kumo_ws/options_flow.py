"""The options screens: the Configure menu of an entry."""

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

import probatio
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import (
    ConfigEntryState,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, UnitOfTemperature
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.util.unit_conversion import TemperatureDeltaConverter

from .adapters import SignedProber, async_discover_addresses
from .const import (
    CONF_CIDRS,
    CONF_CN105_CODES,
    CONF_CN105_INTERVAL,
    CONF_CONNECTION_MODE,
    CONF_FAN_PARK,
    CONF_FP_DEFAULTS,
    CONF_FP_ENABLED,
    CONF_FP_SMART_FAN,
    CONF_FP_USE_DEFAULTS,
    CONF_IP_OVERRIDES,
    CONF_POLL_INTERVAL,
    CONF_REFRESH_ON_CONNECT,
    CONF_REFRESH_TOKEN,
    CONF_REMOTE_TEMP,
    CONF_RS_SECTION,
    CONF_RS_TRIM,
    CONF_RT_ENTITY,
    CONF_RT_INTERVAL,
    CONF_RT_LOST_AFTER,
    CONF_RT_MANAGE_SOURCE,
    CONF_RT_STALE_AFTER,
    CONF_RT_STALE_AUTO,
    CONF_SETUP_METHOD,
    CONF_SOCKET_IDLE_DISCONNECT,
    CONF_TARGET_TEMP_STEP,
    DEFAULT_OPTIONS,
    DEFAULT_RT_INTERVAL,
    DEFAULT_RT_LOST_AFTER,
    DOMAIN,
    FP_LIMITS,
    FP_MINUTES,
    FP_SECTIONS,
    FP_TEMPERATURES,
    MAX_POLL_INTERVAL,
    MIN_CN105_INTERVAL,
    MIN_POLL_INTERVAL,
    RS_KEYS,
    RS_LIMITS,
    RS_MINUTES,
    RS_TEMPERATURES,
    RT_STALE_MAX,
    RT_STALE_MIN,
    TARGET_TEMP_STEPS,
)
from .flow_helpers import (
    CIDR_LIST,
    CONF_BACKUP,
    MULTILINE,
    cn105_options,
    cn105_schema,
    control_defaults,
    control_defaults_schema,
    summarize,
    unit_label,
    unit_rows,
    valid_cidr,
    valid_ip,
)
from .hub import KumoConfigEntry, KumoHub
from .pykumo2.credentials.service import CredentialService, RefreshResult
from .pykumo2.domain.enums import SetupMethod
from .remote_temp import async_longest_report_gap, auto_stale_after
from .smart_control import ControlOptions
from .storage import async_load_service

_LOGGER = logging.getLogger(__name__)

CONF_UNIT = "unit"
CONF_ADDRESS = "address"
CONF_RESCAN = "rescan"
MODES = ["auto", "local_only", "cloud_only"]


class KumoOptionsFlow(OptionsFlowWithReload):
    """Options menu, filtered by setup method. Credential steps never change options."""

    config_entry: KumoConfigEntry

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}
        self._serial = ""
        self._rescan = False
        self._export = "backup"
        self._task: asyncio.Task[Any] | None = None
        self._report: dict[str, str] = {}
        self._service: CredentialService | None = None

    @property
    def _method(self) -> SetupMethod:
        method = SetupMethod.parse(self.config_entry.data.get(CONF_SETUP_METHOD))
        return method or SetupMethod.CLOUD_WS

    @property
    def _has_cloud(self) -> bool:
        data = self.config_entry.data
        return bool(
            data.get(CONF_USERNAME) and (data.get(CONF_PASSWORD) or data.get(CONF_REFRESH_TOKEN))
        )

    @property
    def _local_capable(self) -> bool:
        return self._method is not SetupMethod.CLOUD_WS

    def _current(self) -> dict[str, Any]:
        return {**DEFAULT_OPTIONS, **self.config_entry.options}

    def _hub(self) -> KumoHub | None:
        entry = self.config_entry
        return entry.runtime_data if entry.state is ConfigEntryState.LOADED else None

    async def _async_credentials(self) -> CredentialService:
        """The loaded hub's service (hot reload), else one over the Store."""
        hub = self._hub()
        if hub is not None and hub.credentials is not None:
            return hub.credentials
        if self._service is None:
            entry = self.config_entry
            self._service = await async_load_service(
                self.hass, entry.unique_id or entry.entry_id, SignedProber()
            )
        return self._service

    async def _async_unit_labels(self) -> dict[str, str]:
        """Serial to "Name (serial)", sorted by serial."""
        service = await self._async_credentials()
        return {
            serial: unit_label(serial, service.meta(serial).get("name") or unit.label)
            for serial, unit in sorted(service.all().items())
        }

    async def _async_device_labels(self) -> dict[str, str]:
        """Loaded entry: every device, cloud included; else the stored units."""
        if (hub := self._hub()) is None:
            return await self._async_unit_labels()
        return {
            serial: unit_label(serial, device.name)
            for serial, device in sorted(hub.devices.items())
        }

    async def _async_unit_options(self) -> list[SelectOptionDict]:
        labels = await self._async_unit_labels()
        return [SelectOptionDict(value=serial, label=label) for serial, label in labels.items()]

    def _finish_unchanged(self) -> ConfigFlowResult:
        """End without touching options, so the entry is not reloaded."""
        return self.async_create_entry(data=dict(self.config_entry.options))

    def _modes(self) -> list[str]:
        if self._method is SetupMethod.CLOUD_WS:
            return []
        if self._method is SetupMethod.LOCAL_BACKUP and not self._has_cloud:
            return ["local_only"]
        return MODES

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Options menu."""
        menu = ["connection", "climate", "fan_park"]
        if self._local_capable:
            menu += ["network", "cn105", "remote_temp", "credentials"]
        else:
            menu.append("remote_temp")
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Mode, polling and socket settings."""
        current = self._current()
        if user_input is not None:
            return self.async_create_entry(data={**current, **user_input})
        schema: dict[probatio.Marker, Any] = {}
        modes = self._modes()
        if len(modes) > 1:
            schema[probatio.Required(CONF_CONNECTION_MODE)] = SelectSelector(
                SelectSelectorConfig(options=modes, translation_key="connection_mode")
            )
        if self._local_capable:  # the cloud pushes changes; only local units are polled
            schema[probatio.Required(CONF_POLL_INTERVAL)] = probatio.All(
                _seconds(MIN_POLL_INTERVAL, MAX_POLL_INTERVAL), probatio.Coerce(int)
            )
        if self._has_cloud:
            schema[probatio.Required(CONF_SOCKET_IDLE_DISCONNECT)] = probatio.All(
                _seconds(60, 3600), probatio.Coerce(int)
            )
            schema[probatio.Required(CONF_REFRESH_ON_CONNECT)] = BooleanSelector()
        return self.async_show_form(
            step_id="connection",
            data_schema=self.add_suggested_values_to_schema(probatio.Schema(schema), current),
        )

    async def async_step_network(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Scan CIDRs, pinned addresses and a manual rescan."""
        current = self._current()
        errors: dict[str, str] = {}
        if user_input is not None:
            cidrs = [c.strip() for c in user_input.get(CONF_CIDRS) or [] if c.strip()]
            if not all(valid_cidr(c) for c in cidrs):
                errors[CONF_CIDRS] = "invalid_cidr"
            else:
                self._options = {**current, CONF_CIDRS: cidrs}
                self._rescan = bool(user_input.get(CONF_RESCAN))
                if serial := user_input.get(CONF_UNIT):
                    self._serial = serial
                    return await self.async_step_network_pin()
                return await self._async_network_done()
        schema: dict[probatio.Marker, Any] = {probatio.Optional(CONF_CIDRS): CIDR_LIST}
        if units := await self._async_unit_options():
            schema[probatio.Optional(CONF_UNIT)] = SelectSelector(
                SelectSelectorConfig(options=units)
            )
        schema[probatio.Required(CONF_RESCAN, default=False)] = BooleanSelector()
        pins = [f"{s} = {ip}" for s, ip in sorted(current[CONF_IP_OVERRIDES].items())]
        return self.async_show_form(
            step_id="network",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(schema), user_input or {CONF_CIDRS: current[CONF_CIDRS]}
            ),
            errors=errors,
            description_placeholders={"pins": summarize(pins)},
        )

    async def async_step_network_pin(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pin an address for one unit, or clear the pin."""
        errors: dict[str, str] = {}
        overrides = dict(self._options[CONF_IP_OVERRIDES])
        if user_input is not None:
            address = str(user_input.get(CONF_ADDRESS) or "").strip()
            if address and not valid_ip(address):
                errors[CONF_ADDRESS] = "invalid_ip"
            else:
                if address:
                    overrides[self._serial] = address
                else:
                    overrides.pop(self._serial, None)
                    await (await self._async_credentials()).async_clear_pin(self._serial)
                self._options[CONF_IP_OVERRIDES] = overrides
                return await self._async_network_done()
        service = await self._async_credentials()
        unit = service.get(self._serial)
        schema = probatio.Schema({probatio.Optional(CONF_ADDRESS): str})
        suggested = user_input or {CONF_ADDRESS: overrides.get(self._serial)}
        return self.async_show_form(
            step_id="network_pin",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
            description_placeholders={
                "unit": (unit.label if unit else "") or self._serial,
                "address": (unit.address if unit else "") or "-",
            },
        )

    async def _async_network_done(self) -> ConfigFlowResult:
        if self._rescan:
            return await self.async_step_rescan()
        return self.async_create_entry(data=self._options)

    async def _async_rescan(self, cidrs: list[str]) -> dict[str, str]:
        service = await self._async_credentials()
        found = await async_discover_addresses(self.hass, service.all(), cidrs)
        for serial, address in found.items():
            await service.async_set_address(serial, address)
        return found

    async def async_step_rescan(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Find units on the configured (or default) subnets now."""
        if self._task is None:
            self._task = self.hass.async_create_task(
                self._async_rescan(list(self._options[CONF_CIDRS])),
                f"{DOMAIN} rescan",
                eager_start=False,
            )
        if not self._task.done():
            return self.async_show_progress(
                step_id="rescan", progress_action="rescan", progress_task=self._task
            )
        task, self._task = self._task, None
        try:
            found: dict[str, str] = task.result()
        except Exception:
            _LOGGER.exception("Rescan failed")
            found = {}
        total = len((await self._async_credentials()).all())
        self._report = {"found": str(len(found)), "total": str(total)}
        return self.async_show_progress_done(next_step_id="rescan_result")

    async def async_step_rescan_result(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Rescan summary."""
        if user_input is not None:
            return self.async_create_entry(data=self._options)
        return self.async_show_form(
            step_id="rescan_result",
            data_schema=probatio.Schema({}),
            description_placeholders=self._report,
        )

    async def async_step_climate(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Climate display options."""
        current = self._current()
        if user_input is not None:
            return self.async_create_entry(data={**current, **user_input})
        schema = probatio.Schema(
            {
                probatio.Required(CONF_TARGET_TEMP_STEP): SelectSelector(
                    SelectSelectorConfig(
                        options=list(TARGET_TEMP_STEPS),
                        mode=SelectSelectorMode.LIST,
                        translation_key="target_temp_step",
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="climate", data_schema=self.add_suggested_values_to_schema(schema, current)
        )

    async def async_step_cn105(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """CN105 telemetry (experimental)."""
        current = self._current()
        if user_input is not None:
            return self.async_create_entry(
                data={
                    **current,
                    **cn105_options(user_input),
                    CONF_CN105_INTERVAL: int(user_input[CONF_CN105_INTERVAL]),
                }
            )
        schema = cn105_schema().extend(
            {probatio.Required(CONF_CN105_INTERVAL): _seconds(MIN_CN105_INTERVAL, 3600)}
        )
        suggested = {**current, CONF_CN105_CODES: [str(c) for c in current[CONF_CN105_CODES]]}
        return self.async_show_form(
            step_id="cn105", data_schema=self.add_suggested_values_to_schema(schema, suggested)
        )

    async def async_step_remote_temp(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick a unit to map a Home Assistant temperature sensor to."""
        labels = await self._async_device_labels()
        if not labels:
            return self.async_abort(reason="no_units")
        if user_input is not None:
            self._serial = user_input[CONF_UNIT]
            return await self.async_step_remote_temp_unit()
        mapped = [
            f"{labels.get(serial, serial)} = {value.get(CONF_RT_ENTITY)}"
            for serial, value in sorted(self._current()[CONF_REMOTE_TEMP].items())
        ]
        units = [SelectOptionDict(value=serial, label=label) for serial, label in labels.items()]
        return self.async_show_form(
            step_id="remote_temp",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_UNIT): SelectSelector(SelectSelectorConfig(options=units))}
            ),
            description_placeholders={"mapped": summarize(mapped)},
        )

    async def async_step_remote_temp_unit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sensor, interval and source handling for one unit; no sensor removes the mapping."""
        current = self._current()
        mapping = {k: dict(v) for k, v in current[CONF_REMOTE_TEMP].items()}
        unit = self.hass.config.units.temperature_unit
        if user_input is not None:
            if entity_id := user_input.get(CONF_RT_ENTITY):
                entry = {
                    CONF_RT_ENTITY: entity_id,
                    CONF_RT_LOST_AFTER: round(float(user_input[CONF_RT_LOST_AFTER]) * 60),
                }
                if self._local_capable:
                    entry[CONF_RT_INTERVAL] = int(user_input[CONF_RT_INTERVAL])
                    entry[CONF_RT_MANAGE_SOURCE] = bool(user_input[CONF_RT_MANAGE_SOURCE])
                if not user_input[CONF_RT_STALE_AUTO]:
                    entry[CONF_RT_STALE_AFTER] = round(float(user_input[CONF_RT_STALE_AFTER]) * 60)
                if self._has_cloud:
                    entry |= {
                        key: _control_value(key, value, unit)
                        for key, value in user_input[CONF_RS_SECTION].items()
                    }
                mapping[self._serial] = entry
            else:
                mapping.pop(self._serial, None)
            return self.async_create_entry(data={**current, CONF_REMOTE_TEMP: mapping})
        existing = mapping.get(self._serial, {})
        labels = await self._async_device_labels()
        gap = None
        if entity_id := existing.get(CONF_RT_ENTITY):
            gap = await async_longest_report_gap(self.hass, entity_id)
        auto = auto_stale_after(gap)
        fields: dict[probatio.Marker, Any] = {
            probatio.Optional(CONF_RT_ENTITY): EntitySelector(
                EntitySelectorConfig(domain="sensor", device_class=SensorDeviceClass.TEMPERATURE)
            )
        }
        if self._local_capable:
            fields[probatio.Required(CONF_RT_INTERVAL)] = _seconds(5, 300)
            fields[probatio.Required(CONF_RT_MANAGE_SOURCE)] = BooleanSelector()
        fields[probatio.Required(CONF_RT_STALE_AUTO)] = BooleanSelector()
        fields[probatio.Required(CONF_RT_STALE_AFTER)] = _minutes(
            RT_STALE_MIN // 60, RT_STALE_MAX // 60
        )
        fields[probatio.Required(CONF_RT_LOST_AFTER)] = _minutes(1, 120)
        if self._has_cloud:
            fields[probatio.Required(CONF_RS_SECTION)] = section(
                probatio.Schema(
                    {probatio.Required(key): _control_selector(key, unit) for key in RS_KEYS}
                ),
                {"collapsed": True},
            )
        schema = probatio.Schema(fields)
        suggested: dict[str, Any] = {
            CONF_RT_ENTITY: existing.get(CONF_RT_ENTITY),
            CONF_RT_INTERVAL: existing.get(CONF_RT_INTERVAL, DEFAULT_RT_INTERVAL),
            CONF_RT_MANAGE_SOURCE: existing.get(CONF_RT_MANAGE_SOURCE, True),
            CONF_RS_SECTION: {key: _control_display(key, existing, unit) for key in RS_KEYS},
            CONF_RT_STALE_AUTO: CONF_RT_STALE_AFTER not in existing,
            CONF_RT_STALE_AFTER: round(existing.get(CONF_RT_STALE_AFTER, auto) / 60),
            CONF_RT_LOST_AFTER: round(existing.get(CONF_RT_LOST_AFTER, DEFAULT_RT_LOST_AFTER) / 60),
        }
        return self.async_show_form(
            step_id="remote_temp_unit",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            description_placeholders={
                "unit": labels.get(self._serial, self._serial),
                "gap": "unknown" if gap is None else f"{gap / 60:.0f} min",
                "auto": f"{auto / 60:.0f} min",
            },
        )

    async def async_step_fan_park(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """All-units defaults, and optionally a unit to tune."""
        labels = await self._async_device_labels()
        if not labels:
            return self.async_abort(reason="no_devices")
        current = self._current()
        if user_input is not None:
            current = {**current, CONF_FP_DEFAULTS: control_defaults(user_input)}
            if not (serial := user_input.get(CONF_UNIT)):
                return self.async_create_entry(data=current)
            self._options, self._serial = current, serial
            return await self.async_step_fan_park_unit()
        units = current[CONF_FAN_PARK]
        defaults = current[CONF_FP_DEFAULTS] or {}
        enabled = [
            label
            for serial, label in labels.items()
            if ControlOptions.from_options(units.get(serial, defaults)).active
        ]
        choices = [SelectOptionDict(value=serial, label=label) for serial, label in labels.items()]
        schema = control_defaults_schema().extend(
            {probatio.Optional(CONF_UNIT): SelectSelector(SelectSelectorConfig(options=choices))}
        )
        return self.async_show_form(
            step_id="fan_park",
            data_schema=self.add_suggested_values_to_schema(schema, control_defaults(defaults)),
            description_placeholders={"enabled": summarize(enabled)},
        )

    async def async_step_fan_park_unit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Dynamic fan control and automatic off for one unit; stored in Celsius and seconds."""
        current = self._options or self._current()
        parks = {k: dict(v) for k, v in current[CONF_FAN_PARK].items()}
        defaults = current[CONF_FP_DEFAULTS] or {}
        unit = self.hass.config.units.temperature_unit
        if user_input is not None:
            if user_input.get(CONF_FP_USE_DEFAULTS):
                parks.pop(self._serial, None)
                return self.async_create_entry(data={**current, CONF_FAN_PARK: parks})
            flat = {key: value for name in FP_SECTIONS for key, value in user_input[name].items()}
            if (
                flat[CONF_FP_SMART_FAN]
                or flat[CONF_FP_ENABLED]
                or ControlOptions.from_options(defaults).active
            ):
                parks[self._serial] = {
                    key: _control_value(key, value, unit) for key, value in flat.items()
                }
            else:
                parks.pop(self._serial, None)
            return self.async_create_entry(data={**current, CONF_FAN_PARK: parks})
        existing = parks.get(self._serial, defaults)
        fields: dict[probatio.Marker, Any] = {
            probatio.Optional(CONF_FP_USE_DEFAULTS, default=False): BooleanSelector()
        }
        for name, keys in FP_SECTIONS.items():
            fields[probatio.Required(name)] = section(
                probatio.Schema(
                    {probatio.Required(key): _control_selector(key, unit) for key in keys}
                )
            )
        schema = probatio.Schema(fields)
        suggested: dict[str, Any] = {
            CONF_FP_USE_DEFAULTS: self._serial not in parks,
            **{
                name: {key: _control_display(key, existing, unit) for key in keys}
                for name, keys in FP_SECTIONS.items()
            },
        }
        labels = await self._async_device_labels()
        return self.async_show_form(
            step_id="fan_park_unit",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            description_placeholders={"unit": labels.get(self._serial, self._serial)},
        )

    # No update listener or reload here; the hub hot-reloads credentials itself.

    async def async_step_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Credentials submenu."""
        menu = ["view_credentials", "export_kumo_cache", "import_credentials"]
        if self._has_cloud:
            menu.append("refresh_from_cloud")
        return self.async_show_menu(step_id="credentials", menu_options=menu)

    async def async_step_view_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Warning before secrets are shown (backup format)."""
        self._export = "backup"
        if user_input is not None:
            return await self.async_step_credentials_copy()
        return self.async_show_form(step_id="view_credentials", data_schema=probatio.Schema({}))

    async def async_step_export_kumo_cache(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Warning before secrets are shown (kumo_cache format)."""
        self._export = "kumo_cache"
        if user_input is not None:
            return await self.async_step_credentials_copy()
        return self.async_show_form(step_id="export_kumo_cache", data_schema=probatio.Schema({}))

    async def async_step_credentials_copy(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Table without secrets; the JSON copy field is the only place they appear."""
        if user_input is not None:
            return self._finish_unchanged()
        service = await self._async_credentials()
        if self._export == "backup":
            text, fmt = service.export_backup(), "ha_kumo_ws backup"
        else:
            text, fmt = service.export_kumo_cache(), "kumo_cache"
        schema = probatio.Schema(
            {probatio.Optional(CONF_BACKUP, description={"suggested_value": text}): MULTILINE}
        )
        return self.async_show_form(
            step_id="credentials_copy",
            data_schema=schema,
            description_placeholders={"units": unit_rows(service.all(), None), "format": fmt},
        )

    async def async_step_import_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Merge a backup, kumo_cache or kumo.cfg into the stored credentials."""
        errors: dict[str, str] = {}
        if user_input is not None:
            service = await self._async_credentials()
            report = await service.async_import(user_input[CONF_BACKUP])
            rejected = {k: v for k, v in report.rejected.items() if k != "import"}
            if report.added or report.updated or report.unchanged or rejected:
                self._report = {
                    "added": summarize(report.added),
                    "updated": summarize(report.updated),
                    "unchanged": summarize(report.unchanged),
                    "kept": summarize(report.kept_old_pair),
                    "rejected": summarize(f"{k}: {v}" for k, v in sorted(rejected.items())),
                }
                return await self.async_step_import_result()
            errors["base"] = "invalid_backup" if "import" in report.rejected else "no_units"
        schema = probatio.Schema({probatio.Required(CONF_BACKUP): MULTILINE})
        return self.async_show_form(
            step_id="import_credentials",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    async def async_step_import_result(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Merge report."""
        if user_input is not None:
            return self._finish_unchanged()
        return self.async_show_form(
            step_id="import_result",
            data_schema=probatio.Schema({}),
            description_placeholders=self._report,
        )

    async def async_step_refresh_from_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Fetch credentials from the cloud now (currently broken)."""
        hub = self._hub()
        if self._task is None:
            if hub is None or hub.credentials is None or hub.stopping:
                return self.async_abort(reason="not_loaded")
            serials = sorted({*hub.devices, *hub.credentials.all()})
            self._task = hub.async_create_task(
                hub.credentials.async_request_refresh(serials, reason="user", force=True),
                "credential refresh",
            )
        if not self._task.done():
            return self.async_show_progress(
                step_id="refresh_from_cloud",
                progress_action="refresh_from_cloud",
                progress_task=self._task,
            )
        task, self._task = self._task, None
        try:
            result: RefreshResult = task.result()
        except asyncio.CancelledError:
            result = RefreshResult(error="cancelled")
        except Exception as err:
            _LOGGER.error("Credential refresh failed: %s", type(err).__name__)
            result = RefreshResult(error="unknown")
        missing = [f"{serial} ({reason})" for serial, reason in sorted(result.missing.items())]
        self._report = {
            "refreshed": summarize(result.refreshed),
            "missing": summarize(missing),
            "error": result.error or "-",
        }
        return self.async_show_progress_done(next_step_id="refresh_result")

    async def async_step_refresh_result(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Refresh summary."""
        if user_input is not None:
            return self._finish_unchanged()
        return self.async_show_form(
            step_id="refresh_result",
            data_schema=probatio.Schema({}),
            description_placeholders=self._report,
        )


def _delta(celsius: float, unit: str) -> float:
    return round(TemperatureDeltaConverter.convert(celsius, UnitOfTemperature.CELSIUS, unit), 2)


_LIMITS = {**FP_LIMITS, **RS_LIMITS}
_TEMPERATURES = FP_TEMPERATURES | RS_TEMPERATURES
_MINUTES = FP_MINUTES | RS_MINUTES


def _control_selector(key: str, unit: str) -> BooleanSelector | NumberSelector:
    if key not in _LIMITS:
        return BooleanSelector()
    _, low, high = _LIMITS[key]
    if key in _TEMPERATURES:
        return NumberSelector(
            NumberSelectorConfig(
                min=_delta(low, unit),
                max=_delta(high, unit),
                step=0.05,
                unit_of_measurement=unit,
                mode=NumberSelectorMode.BOX,
            )
        )
    if key in _MINUTES:
        return NumberSelector(
            NumberSelectorConfig(
                min=low / 60,
                max=high / 60,
                step=1,
                unit_of_measurement="min",
                mode=NumberSelectorMode.BOX,
            )
        )
    return _seconds(int(low), int(high))


def _control_display(key: str, stored: Mapping[str, Any], unit: str) -> Any:
    """Stored value (or default) in the form's unit."""
    if key not in _LIMITS:
        return bool(stored.get(key, key == CONF_RS_TRIM))
    value = float(stored.get(key, _LIMITS[key][0]))
    if key in _TEMPERATURES:
        return _delta(value, unit)
    return round(value / 60) if key in _MINUTES else round(value)


def _control_value(key: str, value: Any, unit: str) -> Any:
    """Form value to the stored unit: Celsius or seconds."""
    if key not in _LIMITS:
        return bool(value)
    if key in _TEMPERATURES:
        return round(
            TemperatureDeltaConverter.convert(float(value), unit, UnitOfTemperature.CELSIUS), 2
        )
    return round(float(value) * 60) if key in _MINUTES else round(float(value))


def _minutes(minimum: int, maximum: int) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=minimum,
            max=maximum,
            step=1,
            unit_of_measurement="min",
            mode=NumberSelectorMode.BOX,
        )
    )


def _seconds(minimum: int, maximum: int) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=minimum,
            max=maximum,
            step=1,
            unit_of_measurement="s",
            mode=NumberSelectorMode.BOX,
        )
    )
