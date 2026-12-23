"""Setup, reauth, reconfigure and DHCP flows."""

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import replace
from typing import Any

import probatio
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .adapters import (
    CloudInventory,
    CryptoSerialSource,
    PasswordSource,
    async_discover_addresses,
)
from .cloud_client import cloud_http_client
from .const import (
    CONF_CIDRS,
    CONF_CONNECTION_MODE,
    CONF_FP_DEFAULTS,
    CONF_REFRESH_TOKEN,
    CONF_REMOTE_TEMP,
    CONF_RT_ENTITY,
    CONF_SETUP_METHOD,
    CONF_SITE_IDS,
    CREDENTIAL_FETCH_TIMEOUT_S,
    DEFAULT_OPTIONS,
    DOMAIN,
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
from .options_flow import KumoOptionsFlow
from .pykumo2.clock import SystemClock
from .pykumo2.cloud.budget import CloudCallLedger
from .pykumo2.cloud.rest import CloudRestClient
from .pykumo2.cloud.socket import CloudSocketSession
from .pykumo2.cloud.tokens import TokenManager
from .pykumo2.credentials import codec
from .pykumo2.credentials.models import UnitCredentials
from .pykumo2.credentials.provider import CloudCredentialProvider, FetchResult
from .pykumo2.domain.enums import SetupMethod
from .pykumo2.errors import AuthenticationError, KumoError
from .storage import async_load_service, async_save_units

_LOGGER = logging.getLogger(__name__)
TITLE = "Mitsubishi Comfort"
TITLE_LOCAL = "Mitsubishi Comfort (local)"
CONF_ACTION = "action"
LOGIN_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_USERNAME): TextSelector(
            TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
        ),
        probatio.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
        ),
    }
)
PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def local_unique_id(serials: Iterable[str]) -> str:
    """unique_id of a local_backup entry: local:{sha1(sorted serials)[:12]}."""
    joined = ",".join(sorted(serials))
    return "local:" + hashlib.sha1(joined.encode(), usedforsecurity=False).hexdigest()[:12]


def _same_account(unique_id: str | None, username: str) -> bool:
    """Email capitals don't matter; an entry keeps the spelling it was set up with."""
    return unique_id is not None and unique_id.casefold() == username.casefold()


def _usable(unit: UnitCredentials) -> bool:
    try:
        unit.validate()
    except ValueError:
        return False
    return True


def _without_password(data: Mapping[str, Any], token: str | None) -> dict[str, Any]:
    """Entry data with the refresh token in place of the password (kept if no token)."""
    if not token:
        return dict(data)
    return {**{k: v for k, v in data.items() if k != CONF_PASSWORD}, CONF_REFRESH_TOKEN: token}


def _cloud_client(
    flow: ConfigFlow, login: Mapping[str, str], clock: SystemClock, ledger: CloudCallLedger
) -> tuple[CloudRestClient, TokenManager]:
    client = cloud_http_client(flow.hass)
    rest = CloudRestClient(client, ledger, clock)
    tokens = TokenManager(rest, login[CONF_USERNAME], login[CONF_PASSWORD], clock)
    rest.bind_tokens(tokens)
    return rest, tokens


class KumoConfigFlow(ConfigFlow, domain=DOMAIN):
    """Mitsubishi Comfort config flow."""

    VERSION = 2
    MINOR_VERSION = 1

    def __init__(self) -> None:
        self._method = SetupMethod.CLOUD_WS
        self._login: dict[str, str] = {}
        self._sites: dict[str, str] = {}
        self._site_ids: list[str] = []
        self._units: dict[str, UnitCredentials] = {}
        self._decode_errors: list[str] = []
        self._cidrs: list[str] = []
        self._cn105: dict[str, Any] = {}
        self._control: dict[str, bool] = {}
        self._remote_temp: dict[str, dict[str, Any]] = {}
        self._unit_labels: dict[str, str] = {}
        self._after_control: Callable[[], Awaitable[ConfigFlowResult]] | None = None
        self._addresses: dict[str, str] = {}
        self._missing: dict[str, str] = {}
        self._fetch_failed = False
        self._task: asyncio.Task[Any] | None = None
        # Refresh token from the latest successful login; stored instead of the password.
        self._refresh_token: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> KumoOptionsFlow:
        """Options flow."""
        return KumoOptionsFlow()

    async def _async_fetch_sites(self, login: Mapping[str, str]) -> dict[str, str]:
        """Log in and list sites; raises AuthenticationError or KumoError."""
        clock = SystemClock()
        rest, tokens = _cloud_client(self, login, clock, CloudCallLedger(clock))
        try:
            sites = await rest.get_sites()
        finally:
            await rest.async_close()
        self._refresh_token = tokens.refresh_token
        return {str(s["id"]): str(s.get("name") or s["id"]) for s in sites if s.get("id")}

    async def _async_validate(self, login: Mapping[str, Any]) -> dict[str, str]:
        errors: dict[str, str] = {}
        try:
            self._sites = await self._async_fetch_sites(login)
        except AuthenticationError:
            errors["base"] = "invalid_auth"
        except KumoError:
            errors["base"] = "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error during login")
            errors["base"] = "unknown"
        return errors

    async def _async_fetch_credentials(self) -> FetchResult:
        """CloudCredentialProvider run over a temporary REST client and socket."""
        clock = SystemClock()
        ledger = CloudCallLedger(clock)
        rest, tokens = _cloud_client(self, self._login, clock, ledger)
        socket = CloudSocketSession(tokens, ledger, clock)
        provider = CloudCredentialProvider(
            CloudInventory(rest, self._site_ids),
            CryptoSerialSource(rest),
            PasswordSource(socket),
            clock,
        )
        try:
            async with asyncio.timeout(CREDENTIAL_FETCH_TIMEOUT_S + 30):
                return await provider.fetch(None, timeout=CREDENTIAL_FETCH_TIMEOUT_S)
        finally:
            await socket.async_close()
            await rest.async_close()
            self._refresh_token = tokens.refresh_token or self._refresh_token

    def _create_entry(
        self, method: SetupMethod, mode: str, *, title: str = TITLE
    ) -> ConfigFlowResult:
        data: dict[str, Any] = {CONF_SETUP_METHOD: method.value}
        if self._login:
            login = _without_password(self._login, self._refresh_token)
            data |= {**login, CONF_SITE_IDS: self._site_ids}
        options = {
            **DEFAULT_OPTIONS,
            **self._cn105,
            CONF_FP_DEFAULTS: self._control,
            CONF_CONNECTION_MODE: mode,
            CONF_CIDRS: self._cidrs,
            CONF_REMOTE_TEMP: {
                serial: {CONF_RT_ENTITY: entity} for serial, entity in self._remote_temp.items()
            },
        }
        return self.async_create_entry(title=title, data=data, options=options)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick a setup method."""
        return self.async_show_menu(
            step_id="user", menu_options=["cloud_ws", "import_backup", "cloud_fetch"]
        )

    async def async_step_import_backup(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Paste a credentials backup or a hass-kumo kumo_cache."""
        return await self._async_backup_step("import_backup", user_input)

    async def _async_backup_step(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        skipped = "-"
        if user_input is not None:
            cidrs = [c.strip() for c in user_input.get(CONF_CIDRS) or [] if c.strip()]
            try:
                decoded = codec.decode(user_input[CONF_BACKUP])
            except ValueError:
                errors["base"] = "invalid_backup"
            else:
                skipped = summarize(decoded.errors)
                if not decoded.units:
                    errors["base"] = "no_units"
                elif not all(valid_cidr(c) for c in cidrs):
                    errors[CONF_CIDRS] = "invalid_cidr"
                else:
                    self._units = {unit.serial: unit for unit in decoded.units}
                    self._decode_errors = decoded.errors
                    self._cidrs = cidrs
                    uid = local_unique_id(self._units)
                    if self.source == SOURCE_RECONFIGURE:
                        if self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, uid):
                            return self.async_abort(reason="already_configured")
                    else:
                        self._method = SetupMethod.LOCAL_BACKUP
                        await self.async_set_unique_id(uid)
                        self._abort_if_unique_id_configured()
                    return await self.async_step_discover()
        schema = probatio.Schema(
            {probatio.Required(CONF_BACKUP): MULTILINE, probatio.Optional(CONF_CIDRS): CIDR_LIST}
        )
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            description_placeholders={"skipped": skipped},
        )

    async def async_step_discover(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Probe stored addresses, then scan the subnets for the rest."""
        if self._task is None:
            self._task = self.hass.async_create_task(
                async_discover_addresses(self.hass, self._units, self._cidrs),
                f"{DOMAIN} discovery",
                eager_start=False,
            )
        if not self._task.done():
            return self.async_show_progress(
                step_id="discover", progress_action="discover", progress_task=self._task
            )
        task, self._task = self._task, None
        try:
            self._addresses = task.result()
        except Exception:
            _LOGGER.exception("Unit discovery failed")
            self._addresses = {}
        return self.async_show_progress_done(next_step_id="confirm_addresses")

    async def async_step_confirm_addresses(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """One address per unit, prefilled with what discovery verified."""
        errors: dict[str, str] = {}
        if user_input is not None:
            addresses = {s: str(user_input.get(s) or "").strip() for s in self._units}
            errors = {s: "invalid_ip" for s, a in addresses.items() if a and not valid_ip(a)}
            if not errors:
                now = time.time()
                self._units = {
                    serial: replace(
                        unit,
                        address=addresses[serial],
                        verified_at=now
                        if addresses[serial] and self._addresses.get(serial) == addresses[serial]
                        else unit.verified_at,
                    )
                    for serial, unit in self._units.items()
                }
                return await self._async_finish_units()
        schema = probatio.Schema({probatio.Optional(serial): str for serial in sorted(self._units)})
        suggested = user_input
        if suggested is None:
            suggested = {s: self._addresses.get(s) or u.address for s, u in self._units.items()}
        return self.async_show_form(
            step_id="confirm_addresses",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
            description_placeholders={
                "units": unit_rows(self._units, self._addresses),
                "skipped": summarize(self._decode_errors),
            },
        )

    async def _async_finish_units(self) -> ConfigFlowResult:
        """Reconfigure updates the entry; a new entry asks about CN105 first."""
        if self.source == SOURCE_RECONFIGURE:
            units = list(self._units.values())
            entry = self._get_reconfigure_entry()
            await async_save_units(self.hass, entry.unique_id or entry.entry_id, units)
            return self.async_update_reload_and_abort(
                entry,
                data_updates={CONF_SETUP_METHOD: SetupMethod.CLOUD_FETCH.value},
                options={
                    **DEFAULT_OPTIONS,
                    **entry.options,
                    CONF_CONNECTION_MODE: "auto",
                    CONF_CIDRS: self._cidrs,
                },
            )
        if not any(_usable(unit) for unit in self._units.values()):
            return await self._async_ask_control(self._async_create_local_entry)
        return await self.async_step_cn105()

    async def async_step_cn105(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Opt in to CN105 telemetry; offered only with usable local credentials."""
        if user_input is None:
            return self.async_show_form(
                step_id="cn105", data_schema=cn105_schema(), last_step=False
            )
        self._cn105 = cn105_options(user_input)
        return await self._async_ask_control(self._async_create_local_entry)

    async def _async_ask_control(
        self, then: Callable[[], Awaitable[ConfigFlowResult]]
    ) -> ConfigFlowResult:
        self._after_control = then
        return await self.async_step_remote_sensors()

    async def _async_remote_sensor_units(self) -> dict[str, str]:
        """Serial to label for the units that can take a room sensor."""
        if self._method is not SetupMethod.CLOUD_WS:
            return {s: unit_label(s, unit.label) for s, unit in sorted(self._units.items())}
        clock = SystemClock()
        rest, tokens = _cloud_client(self, self._login, clock, CloudCallLedger(clock))
        try:
            infos = await CloudInventory(rest, self._site_ids).async_list_units()
        except KumoError as err:
            _LOGGER.debug("Cloud unit listing failed: %s", type(err).__name__)
            return {}
        except Exception:
            _LOGGER.exception("Unexpected error listing the units")
            return {}
        finally:
            await rest.async_close()
            self._refresh_token = tokens.refresh_token or self._refresh_token
        return {
            i.serial: unit_label(i.serial, i.label) for i in sorted(infos, key=lambda i: i.serial)
        }

    async def async_step_remote_sensors(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Optional Home Assistant room temperature sensor for each unit."""
        if not self._unit_labels:
            self._unit_labels = await self._async_remote_sensor_units()
            if not self._unit_labels:
                _LOGGER.debug("No units to map room sensors to; skipping step")
                return await self.async_step_smart_control()
        if user_input is None:
            selector = EntitySelector(
                EntitySelectorConfig(domain="sensor", device_class=SensorDeviceClass.TEMPERATURE)
            )
            return self.async_show_form(
                step_id="remote_sensors",
                data_schema=probatio.Schema(
                    {probatio.Optional(label): selector for label in self._unit_labels.values()}
                ),
                last_step=False,
            )
        self._remote_temp = {
            serial: entity
            for serial, label in self._unit_labels.items()
            if (entity := user_input.get(label))
        }
        return await self.async_step_smart_control()

    async def async_step_smart_control(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Dynamic fan control and automatic off for all units; each unit can be tuned later."""
        if user_input is None:
            return self.async_show_form(
                step_id="smart_control", data_schema=control_defaults_schema(), last_step=True
            )
        self._control = control_defaults(user_input)
        assert self._after_control is not None
        return await self._after_control()

    async def _async_create_cloud_entry(self) -> ConfigFlowResult:
        return self._create_entry(SetupMethod.CLOUD_WS, "cloud_only")

    async def _async_create_fetch_entry(self) -> ConfigFlowResult:
        return self._create_entry(SetupMethod.CLOUD_FETCH, "auto")

    async def _async_create_local_entry(self) -> ConfigFlowResult:
        """Write the Store first, then create the entry."""
        units = list(self._units.values())
        assert self.unique_id is not None
        await async_save_units(self.hass, self.unique_id, units)
        if self._method is SetupMethod.CLOUD_FETCH:
            return self._create_entry(SetupMethod.CLOUD_FETCH, "auto")
        return self._create_entry(SetupMethod.LOCAL_BACKUP, "local_only", title=TITLE_LOCAL)

    async def async_step_cloud_ws(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Cloud websocket only."""
        self._method = SetupMethod.CLOUD_WS
        return await self.async_step_cloud_login()

    async def async_step_cloud_fetch(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Fetch local credentials from the cloud (currently broken)."""
        self._method = SetupMethod.CLOUD_FETCH
        return await self.async_step_cloud_login()

    async def async_step_cloud_login(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Kumo Cloud login."""
        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME]
            await self.async_set_unique_id(username)
            self._abort_if_unique_id_configured()
            if any(_same_account(e.unique_id, username) for e in self._async_current_entries()):
                return self.async_abort(reason="already_configured")
            errors = await self._async_validate(user_input)
            if not errors:
                self._login = {
                    CONF_USERNAME: user_input[CONF_USERNAME],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                }
                return await self.async_step_sites()
        suggested = {CONF_USERNAME: user_input[CONF_USERNAME]} if user_input else None
        return self.async_show_form(
            step_id="cloud_login",
            data_schema=self.add_suggested_values_to_schema(LOGIN_SCHEMA, suggested),
            errors=errors,
        )

    async def async_step_sites(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick sites."""
        if user_input is not None:
            self._site_ids = list(user_input.get(CONF_SITE_IDS) or self._sites)
            if self._method is SetupMethod.CLOUD_FETCH:
                return await self.async_step_fetch_credentials()
            return await self._async_ask_control(self._async_create_cloud_entry)
        schema = probatio.Schema(
            {
                probatio.Optional(CONF_SITE_IDS, default=list(self._sites)): cv.multi_select(
                    self._sites
                )
            }
        )
        return self.async_show_form(
            step_id="sites",
            data_schema=schema,
            description_placeholders={"site_count": str(len(self._sites))},
        )

    async def async_step_fetch_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Fetch unit credentials through the cloud (60 s budget)."""
        if self._task is None:
            self._task = self.hass.async_create_task(
                self._async_fetch_credentials(), f"{DOMAIN} credential fetch", eager_start=False
            )
        if not self._task.done():
            return self.async_show_progress(
                step_id="fetch_credentials",
                progress_action="fetch_credentials",
                progress_task=self._task,
            )
        task, self._task = self._task, None
        self._fetch_failed = False
        fetched = FetchResult()
        try:
            fetched = task.result()
        except (KumoError, TimeoutError) as err:
            _LOGGER.warning("Credential fetch failed: %s", type(err).__name__)
            self._fetch_failed = True
        except Exception:
            _LOGGER.exception("Unexpected error during credential fetch")
            self._fetch_failed = True
        self._units.update({unit.serial: unit for unit in fetched.units})
        self._missing = {s: r for s, r in fetched.missing.items() if s not in self._units}
        if self._fetch_failed or self._missing:
            return self.async_show_progress_done(next_step_id="fetch_result")
        return self.async_show_progress_done(next_step_id="discover")

    async def async_step_fetch_result(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Some units have no credentials: retry, continue (cloud-routed) or abort."""
        if user_input is not None:
            action = user_input[CONF_ACTION]
            if action == "retry":
                return await self.async_step_fetch_credentials()
            if action == "abort":
                return self.async_abort(reason="fetch_aborted")
            if self._units:
                return await self.async_step_discover()
            return await self._async_ask_control(self._async_create_fetch_entry)
        schema = probatio.Schema(
            {
                probatio.Required(CONF_ACTION, default="retry"): SelectSelector(
                    SelectSelectorConfig(
                        options=["retry", "continue", "abort"], translation_key="fetch_action"
                    )
                )
            }
        )
        missing = [f"{serial} ({reason})" for serial, reason in sorted(self._missing.items())]
        return self.async_show_form(
            step_id="fetch_result",
            data_schema=schema,
            errors={"base": "credential_fetch_failed"} if self._fetch_failed else {},
            description_placeholders={
                "fetched": str(len(self._units)),
                "missing": summarize(missing),
            },
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Cloud login was rejected."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the account password again."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            login = {CONF_USERNAME: entry.data[CONF_USERNAME], **user_input}
            errors = await self._async_validate(login)
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, data=_without_password({**entry.data, **user_input}, self._refresh_token)
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=probatio.Schema({probatio.Required(CONF_PASSWORD): PASSWORD_SELECTOR}),
            description_placeholders={"username": entry.data[CONF_USERNAME]},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """cloud_ws: import a backup; local methods: add or replace the cloud login."""
        entry = self._get_reconfigure_entry()
        if entry.data.get(CONF_SETUP_METHOD) == SetupMethod.CLOUD_WS.value:
            return await self.async_step_reconfigure_import()
        return await self.async_step_reconfigure_login()

    async def async_step_reconfigure_import(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Import a backup into a cloud_ws entry; it becomes local first (auto)."""
        return await self._async_backup_step("reconfigure_import", user_input)

    async def async_step_reconfigure_login(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add or replace the cloud login; unlocks auto and cloud_only modes."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            fetched = entry.data.get(CONF_SETUP_METHOD) == SetupMethod.CLOUD_FETCH.value
            if fetched and not _same_account(entry.unique_id, user_input[CONF_USERNAME]):
                return self.async_abort(reason="wrong_account")
            errors = await self._async_validate(user_input)
            if not errors:
                login = {
                    **entry.data,
                    CONF_USERNAME: user_input[CONF_USERNAME],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                    CONF_SITE_IDS: list(entry.data.get(CONF_SITE_IDS) or []),
                }
                return self.async_update_reload_and_abort(
                    entry, data=_without_password(login, self._refresh_token)
                )
        username = (user_input or entry.data).get(CONF_USERNAME)
        return self.async_show_form(
            step_id="reconfigure_login",
            data_schema=self.add_suggested_values_to_schema(
                LOGIN_SCHEMA, {CONF_USERNAME: username} if username else None
            ),
            errors=errors,
        )

    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo) -> ConfigFlowResult:
        """A registered adapter renewed its lease: store the address for its unit."""
        mac, ip = discovery_info.macaddress, discovery_info.ip
        for entry in self._async_current_entries(include_ignore=False):
            if entry.state is ConfigEntryState.LOADED:
                if await entry.runtime_data.async_note_dhcp(mac, ip):
                    return self.async_abort(reason="already_configured")
                continue
            if entry.data.get(CONF_SETUP_METHOD) == SetupMethod.CLOUD_WS.value:
                continue
            try:
                service = await async_load_service(self.hass, entry.unique_id or entry.entry_id)
            except ValueError:
                continue
            target = dr.format_mac(mac)
            for serial, unit in service.all().items():
                if unit.mac and dr.format_mac(unit.mac) == target:
                    await service.async_set_address(serial, ip)
                    return self.async_abort(reason="already_configured")
        return self.async_abort(reason="not_kumo_device")
