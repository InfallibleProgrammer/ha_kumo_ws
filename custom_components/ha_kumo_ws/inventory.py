"""The list of units: read from the cloud, and stored for starts without it."""

import logging
from collections.abc import Sequence
from typing import Any

from .adapters import CloudInventory, ZoneRecord
from .coordinator import KumoDevice
from .pykumo2.cloud.budget import CloudCallLedger
from .pykumo2.cloud.codec import CloudCodec
from .pykumo2.cloud.rest import CloudRestClient
from .pykumo2.credentials.service import CredentialService
from .pykumo2.errors import KumoError
from .pykumo2.util.redact import short_serial

_LOGGER = logging.getLogger(__name__)

# Device and initial state values by serial.
type Units = dict[str, tuple[KumoDevice, dict[str, Any]]]


class UnitInventory:
    """Finds the units of one entry. The hub decides what to do with them."""

    def __init__(
        self,
        rest: CloudRestClient | None,
        codec: CloudCodec | None,
        credentials: CredentialService | None,
        ledger: CloudCallLedger,
        site_ids: Sequence[str],
    ) -> None:
        self._rest = rest
        self._codec = codec
        self._credentials = credentials
        self._ledger = ledger
        self._site_ids = site_ids
        # Every serial in the latest cloud listing; None until one succeeds.
        self.listed: frozenset[str] | None = None

    def stored(self) -> Units:
        """The units known from local credentials and earlier fetches."""
        if self._credentials is None:
            return {}
        serials = {*self._credentials.all(), *self._credentials.meta_serials()}
        return {serial: (self.stored_device(serial), {}) for serial in sorted(serials)}

    def stored_device(self, serial: str) -> KumoDevice:
        assert self._credentials is not None
        unit = self._credentials.get(serial)
        meta = self._credentials.meta(serial)
        return KumoDevice(
            serial=serial,
            name=meta.get("name") or (unit.label if unit else "") or serial,
            site_id=meta.get("site_id", ""),
            mac=(unit.mac if unit else "") or meta.get("mac", ""),
            model=meta.get("model"),
        )

    async def async_fetch(self) -> Units:
        """The units in the account, with their current state. Names and models are stored."""
        assert self._rest is not None
        assert self._codec is not None
        result: Units = {}
        records: list[ZoneRecord] = await CloudInventory(self._rest, self._site_ids).async_zones()
        self.listed = frozenset(record.serial for record in records if record.serial)
        for record in records:
            decoded = self._codec.decode_zone(record.zone)
            if decoded is None:
                continue
            serial, values = decoded
            meta = self._credentials.meta(serial) if self._credentials is not None else {}
            unit = self._credentials.get(serial) if self._credentials is not None else None
            has_mhk2 = record.adapter.get("hasMhk2")
            device = KumoDevice(
                serial=serial,
                name=values.get("name") or serial,
                site_id=record.site_id,
                mac=record.mac or (unit.mac if unit else "") or meta.get("mac", ""),
                model=values.get("model_number") or meta.get("model"),
                has_mhk2=has_mhk2 if isinstance(has_mhk2, bool) else None,
            )
            result[serial] = (device, values)
        for serial, (device, values) in result.items():
            if not self._ledger.allow(False):
                continue
            try:
                details = await self._rest.get_device(serial)
            except KumoError as err:
                _LOGGER.debug("Device details for %s unavailable: %s", short_serial(serial), err)
                continue
            extra = self._codec.decode_device(details)
            device.model = extra.get("model_number") or device.model
            result[serial] = (device, {**extra, **values})
        await self._async_save(result)
        return result

    async def _async_save(self, units: Units) -> None:
        """Cache names, sites and models so local-capable entries start offline."""
        creds = self._credentials
        if creds is None:
            return
        for serial, (device, _values) in units.items():
            meta = {"name": device.name, "site_id": device.site_id, "mac": device.mac}
            if device.model:
                meta["model"] = device.model
            if any(creds.meta(serial).get(k) != v for k, v in meta.items()):
                await creds.async_set_meta(serial, **meta)
