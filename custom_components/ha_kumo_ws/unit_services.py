"""The background services that run for each unit: controllers and CN105 reads."""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback

from .cn105_task import Cn105Poller
from .const import (
    CONF_FAN_PARK,
    CONF_FP_DEFAULTS,
    CONF_REMOTE_TEMP,
    CONF_RT_ENTITY,
    CONF_RT_INTERVAL,
    CONF_RT_LOST_AFTER,
    CONF_RT_MANAGE_SOURCE,
    CONF_RT_STALE_AFTER,
    DEFAULT_RT_INTERVAL,
    DEFAULT_RT_LOST_AFTER,
)
from .coordinator import KumoDeviceCoordinator
from .pykumo2.domain.state import DeviceState
from .pykumo2.util.redact import short_serial
from .remote_steer import SetpointSteerer, async_restore_targets
from .remote_temp import (
    RemoteTempFeeder,
    SourceRecords,
    async_restore_source,
    default_stale_after,
)
from .smart_control import ControlOptions, ParkRecords, SmartController, async_release
from .steer_model import SteerOptions
from .steer_records import SteerRecords

if TYPE_CHECKING:
    from .hub import KumoHub


class UnitServices:
    """Starts and stops smart control, steering, sensor feeding and CN105 reads per unit."""

    def __init__(self, hub: KumoHub) -> None:
        self._hub = hub
        self._hass = hub.hass
        self._entry = hub.entry
        self._started = False
        self.cn105_pollers: dict[str, Cn105Poller] = {}
        self.feeders: dict[str, RemoteTempFeeder] = {}
        self.controllers: dict[str, SmartController] = {}
        self.steerers: dict[str, SetpointSteerer] = {}
        self.park_records = ParkRecords(hub.hass, hub.entry.entry_id)
        self.source_records = SourceRecords(hub.hass, hub.entry.entry_id)
        self.steer_records = SteerRecords(hub.hass, hub.entry.entry_id)

    async def async_load(self) -> None:
        """Load what the services stored before the last stop."""
        await self.park_records.async_load()
        await self.source_records.async_load()
        await self.steer_records.async_load()

    async def async_start(self) -> None:
        """Start the services of every unit, and forget units that no longer exist."""
        self._started = True
        units = self._hub.coordinators
        for serial in units:
            self.async_start_unit(serial)
        for serial in self.park_records.serials() - units.keys():
            self.park_records.pop(serial)
        for serial in self.source_records.serials() - units.keys():
            await self.source_records.async_pop(serial)
        for serial in self.steer_records.serials() - units.keys():
            await self.steer_records.async_pop(serial)

    async def async_stop(self) -> None:
        """Stop everything; steerers and feeders restore their unit, so it must still work.

        Controllers stop first, so they don't react to the restores. Parked units stay parked.
        """
        self._started = False
        for controller in self.controllers.values():
            await controller.async_stop()
        self.controllers.clear()
        for steerer in self.steerers.values():
            await steerer.async_stop()
        self.steerers.clear()
        for poller in self.cn105_pollers.values():
            await poller.async_stop()
        for feeder in self.feeders.values():
            await feeder.async_stop()
        self.feeders.clear()
        self.cn105_pollers.clear()

    async def async_remove_unit(self, serial: str) -> None:
        """Stop the services of a removed unit without restoring it, and forget its records."""
        await self.steer_records.async_clear_written(serial)
        if (controller := self.controllers.pop(serial, None)) is not None:
            await controller.async_stop()
        if (steerer := self.steerers.pop(serial, None)) is not None:
            await steerer.async_stop()
        if (poller := self.cn105_pollers.pop(serial, None)) is not None:
            await poller.async_stop()
        if (feeder := self.feeders.pop(serial, None)) is not None:
            await feeder.async_stop()
        self.park_records.pop(serial)
        await self.source_records.async_pop(serial)
        await self.steer_records.async_pop(serial)

    @callback
    def async_local_route_added(self, serial: str) -> None:
        """A steered unit that gained local credentials is fed instead."""
        if serial in self.steerers and not self._wants_steering(serial):
            self._hub.async_spawn(
                self._async_switch_to_feeder(serial), f"{short_serial(serial)} feeder switch"
            )

    @callback
    def async_start_unit(self, serial: str) -> None:
        """Steerer or feeder first so smart control sees virtual targets, then CN105 reads."""
        if not self._started or self._hub.stopping:
            return
        coordinator = self._hub.coordinators[serial]
        self._start_remote_temp(coordinator)
        self._start_control(coordinator)
        self._start_cn105(coordinator)

    def _wants_steering(self, serial: str) -> bool:
        """The unit has no local route, so a remote sensor steers the setpoint over the cloud."""
        if not self._hub.policy.has_cloud:
            return False
        return (
            self._hub.local is None
            or not self._hub.policy.has_local
            or not self._hub.local.has_unit(serial)
        )

    def _start_remote_temp(self, coordinator: KumoDeviceCoordinator) -> None:
        serial = coordinator.serial
        mapping = self.remote_temp_mapping(serial)
        entity_id = mapping.get(CONF_RT_ENTITY)
        lost_after = float(mapping.get(CONF_RT_LOST_AFTER) or DEFAULT_RT_LOST_AFTER)
        steer = self._wants_steering(serial)
        if not (steer and entity_id):
            # Without a restore owed, this only forgets the old target.
            self._hub.async_spawn(
                async_restore_targets(coordinator, self.steer_records),
                f"{short_serial(serial)} setpoint restore",
            )
        if steer:
            if entity_id and serial not in self.steerers:
                steerer = SetpointSteerer(
                    self._hass,
                    self._entry,
                    coordinator,
                    self.steer_records,
                    entity_id=entity_id,
                    options=SteerOptions.from_options(mapping),
                    stale_after=mapping.get(CONF_RT_STALE_AFTER),
                    lost_after=lost_after,
                )
                self.steerers[serial] = steerer
                steerer.async_start()
            return
        if self._hub.local is None:
            return
        manage_source = bool(mapping.get(CONF_RT_MANAGE_SOURCE, True))
        if self.source_records.pending(serial) and not (entity_id and manage_source):
            self._hub.async_spawn(
                async_restore_source(coordinator, self.source_records),
                f"{short_serial(serial)} temp source restore",
            )
        if entity_id and serial not in self.feeders:
            feeder = RemoteTempFeeder(
                self._hass,
                self._entry,
                coordinator,
                self.source_records,
                entity_id=entity_id,
                interval=float(mapping.get(CONF_RT_INTERVAL) or DEFAULT_RT_INTERVAL),
                manage_source=manage_source,
                stale_after=mapping.get(CONF_RT_STALE_AFTER),
                lost_after=lost_after,
            )
            self.feeders[serial] = feeder
            feeder.async_start()

    def _start_control(self, coordinator: KumoDeviceCoordinator) -> None:
        serial = coordinator.serial
        options = self.control_options(serial)
        if not options.auto_off and (record := self.park_records.get(serial)) is not None:
            self._hub.async_spawn(
                async_release(coordinator, self.park_records, record.mode),
                f"{short_serial(serial)} fan park release",
            )
        if options.active and serial not in self.controllers:
            controller = SmartController(
                self._hass,
                self._entry,
                coordinator,
                self.park_records,
                options=options,
                entity_id=self.remote_temp_mapping(serial).get(CONF_RT_ENTITY),
            )
            self.controllers[serial] = controller
            controller.async_start()

    def _start_cn105(self, coordinator: KumoDeviceCoordinator) -> None:
        serial = coordinator.serial
        if self._hub.local is None or not self._hub.cn105_enabled or serial in self.cn105_pollers:
            return
        poller = Cn105Poller(
            self._hass,
            self._entry,
            coordinator,
            self._hub.local,
            codes=self._hub.cn105_codes,
            interval=self._hub.cn105_interval,
        )
        self.cn105_pollers[serial] = poller
        poller.async_start()

    async def _async_switch_to_feeder(self, serial: str) -> None:
        """A steered unit gained local credentials: restore its setpoint and feed it instead."""
        if (steerer := self.steerers.get(serial)) is None:
            return
        await steerer.async_stop()
        self.steerers.pop(serial, None)
        if self._started and not self._hub.stopping and serial in self._hub.coordinators:
            self._start_remote_temp(self._hub.coordinators[serial])

    def control_options(self, serial: str) -> ControlOptions:
        """Smart control options for serial, else the all-units defaults."""
        unit = (self._hub.options[CONF_FAN_PARK] or {}).get(serial)
        return ControlOptions.from_options(
            (self._hub.options[CONF_FP_DEFAULTS] or {}) if unit is None else unit
        )

    def remote_temp_mapping(self, serial: str) -> Mapping[str, Any]:
        """Remote temperature options for serial; empty when unmapped."""
        mapping: Mapping[str, Any] = (self._hub.options[CONF_REMOTE_TEMP] or {}).get(serial) or {}
        return mapping

    def remote_stale_after(self, serial: str) -> float:
        """Seconds without a report before the remote sensor of serial counts as stale."""
        if (feeder := self.feeders.get(serial)) is not None:
            return feeder.stale_after
        if (steerer := self.steerers.get(serial)) is not None:
            return steerer.stale_after
        return default_stale_after(self.remote_temp_mapping(serial).get(CONF_RT_STALE_AFTER))

    def targets(self, serial: str, state: DeviceState) -> tuple[float | None, float | None]:
        """Virtual heat and cool targets while steering, else the unit setpoints."""
        if (steerer := self.steerers.get(serial)) is not None:
            heat, cool = steerer.targets
            return (
                state.sp_heat if heat is None else heat,
                state.sp_cool if cool is None else cool,
            )
        return state.sp_heat, state.sp_cool
