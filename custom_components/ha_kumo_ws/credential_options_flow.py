"""The credential screens of the options menu: view, back up, import and refresh."""

import asyncio
import logging
from typing import Any

import probatio
from homeassistant.config_entries import ConfigEntryState, ConfigFlowResult, OptionsFlowWithReload
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME

from .adapters import SignedProber
from .const import CONF_REFRESH_TOKEN
from .flow_helpers import CONF_BACKUP, MULTILINE, summarize, unit_rows
from .hub import KumoConfigEntry, KumoHub
from .pykumo2.credentials.service import CredentialService, RefreshResult
from .storage import async_load_service

_LOGGER = logging.getLogger(__name__)


class CredentialOptionsFlow(OptionsFlowWithReload):
    """Credential steps, which never change options."""

    config_entry: KumoConfigEntry

    def __init__(self) -> None:
        self._export = "backup"
        self._task: asyncio.Task[Any] | None = None
        self._report: dict[str, str] = {}
        self._service: CredentialService | None = None

    @property
    def _has_cloud(self) -> bool:
        data = self.config_entry.data
        return bool(
            data.get(CONF_USERNAME) and (data.get(CONF_PASSWORD) or data.get(CONF_REFRESH_TOKEN))
        )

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

    def _finish_unchanged(self) -> ConfigFlowResult:
        """End without touching options, so the entry is not reloaded."""
        return self.async_create_entry(data=dict(self.config_entry.options))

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
