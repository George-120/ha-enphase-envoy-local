"""Data update coordinator for Enphase Envoy Local."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    EnlightenAuthError,
    EnlightenError,
    EnvoyAuthError,
    EnvoyClient,
    EnvoyData,
    EnvoyError,
    PhaseData,
    merge_device_data,
    merge_inventory,
    parse_home,
    parse_production,
)
from .health import AlertTracker, apply_health
from .const import (
    CLOUD_OFFLINE_ALERT,
    CONF_ALERT_CLOUD,
    CONF_ALERT_NO_OUTPUT,
    CONF_ALERT_UNDERPERFORM,
    CONF_UNDERPERFORM_THRESHOLD,
    DEFAULT_UNDERPERFORM_THRESHOLD,
    NO_OUTPUT_ALERT,
    UNDERPERFORM_ALERT,
    CONF_FIRMWARE,
    CONF_INVERTER_SENSORS,
    CONF_EXT_GRID_EXPORT,
    CONF_EXT_GRID_IMPORT,
    CONF_EXT_GRID_INVERT,
    CONF_EXT_GRID_SIGN,
    CONF_EXT_PRODUCTION_SIGN,
    CONF_EXT_GRID_PHASES,
    CONF_EXT_GRID_POWER,
    CONF_EXT_PRODUCTION_POWER,
    CONF_LIVE_ESTIMATE,
    CONF_SCAN_INTERVAL,
    CONF_SERIAL,
    CONF_TOKEN,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    INVERTER_INTERVAL,
    LOGIN_BACKOFF_MINUTES,
    TOKEN_RENEW_BEFORE,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
METER_RETRY = timedelta(minutes=15)
INVENTORY_INTERVAL = timedelta(minutes=15)
SLOW_INTERVAL = timedelta(minutes=5)
SEED_VERSION = 4  # bump to take the start of today from the recorder again
FREQ_RANGE = (49.0, 51.0)  # outside this a reading is a glitch, not the grid
LAYOUT_MAX_AGE = timedelta(days=7)

# (name, lifetime attribute, today attribute) of the counters that get a
# "today" value computed from the lifetime counter when the gateway has none.
DAILY_COUNTERS = (
    ("production", "production_lifetime", "production_today"),
    ("consumption", "consumption_lifetime", "consumption_today"),
    ("grid_import", "grid_import_lifetime", "grid_import_today"),
    ("grid_export", "grid_export_lifetime", "grid_export_today"),
)

type EnvoyConfigEntry = ConfigEntry[EnvoyCoordinator]


def _expected_at(hourly: dict, moment: datetime) -> float | None:
    """Forecast power (W) at a moment, interpolated between hour middles."""
    if not hourly:
        return None
    mids = sorted((end - timedelta(minutes=30), wh) for end, wh in hourly.items())
    for (t0, v0), (t1, v1) in zip(mids, mids[1:]):
        if t0 <= moment <= t1:
            k = (moment - t0) / (t1 - t0)
            return v0 + (v1 - v0) * k
    return None


def _estimate_live(data, hourly: dict | None = None) -> None:
    """Live power per panel between the microinverter reports.

    The microinverters report about every 15 minutes over the power line.
    With a production meter (every second) each panel keeps its share of what
    all panels reported last, multiplied by what the meter measures now.
    Without one, each panel's last report follows the expected solar curve of
    the forecast from the moment it reported until now (the sun, not clouds).
    """
    reported = {s: i.power for s, i in data.inverters.items() if i.power is not None and i.power >= 0}
    total = sum(reported.values())
    meter = data.production_power if (data.production_metered or data.production_external) else None
    now = dt_util.utcnow()
    for serial, inv in data.inverters.items():
        if serial not in reported:
            inv.power_estimate = None
            continue
        estimate = reported[serial]
        if meter is not None and total >= 5:
            estimate = max(0.0, meter) * reported[serial] / total
        elif hourly and inv.last_report:
            then = _expected_at(hourly, dt_util.as_utc(inv.last_report))
            current = _expected_at(hourly, now)
            if then is not None and current is not None:
                if then >= 20:
                    estimate = reported[serial] * min(3.0, max(0.0, current / then))
                elif current < 5:
                    estimate = 0.0
        if inv.max_power:
            estimate = min(estimate, inv.max_power * 1.1)
        inv.power_estimate = round(estimate, 1)


def _ts(value) -> float:
    """Statistics row start as a UNIX timestamp (float seconds or datetime)."""
    if isinstance(value, (int, float)):
        return value / 1000 if value > 1e11 else float(value)
    return value.timestamp() if value is not None else 0.0


class EnvoyCoordinator(DataUpdateCoordinator[EnvoyData]):
    """Polls the gateway and keeps the token valid."""

    config_entry: EnvoyConfigEntry

    def __init__(self, hass: HomeAssistant, entry: EnvoyConfigEntry) -> None:
        """Initialise."""
        interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.data.get(CONF_SERIAL)}",
            update_interval=timedelta(seconds=interval),
        )
        self.client = EnvoyClient(
            async_get_clientsession(hass, verify_ssl=False),
            None,
            entry.data[CONF_HOST],
            serial=entry.data.get(CONF_SERIAL),
            firmware=entry.data.get(CONF_FIRMWARE),
            username=entry.data.get(CONF_USERNAME),
            password=entry.data.get(CONF_PASSWORD),
            token=entry.data.get(CONF_TOKEN),
        )
        self.options_snapshot = dict(entry.options)
        self.inverter_sensors: bool = entry.options.get(CONF_INVERTER_SENSORS, True)
        self._next_login: datetime | None = None
        self._login_failures = 0
        self._last_inverters: list | None = None
        self._inverters_read: datetime | None = None
        self.last_token_error: str | None = None
        self._meters_next: datetime | None = None
        self._last_meters: tuple[list, list] | None = None
        self._store: Store[dict] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.daily"
        )
        self._daily: dict = {}
        self._seeding = False
        self.layout: dict | None = None
        self.layout_status: str | None = None
        self.forecast = None  # SolarForecast, set up in __init__ when enabled
        self.earnings = None  # Earnings, set up in __init__ when enabled
        self._alerts = AlertTracker()
        self._issues: set[str] = set()
        self._layout_store: Store[dict] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.layout"
        )
        self.info: dict[str, str | None] = {}
        self.inverter_details: dict[str, dict] = {}
        self._inventory_read: datetime | None = None
        self._last_device_data: dict | None = None
        self._last_home: dict | None = None
        self._last_pel: bool | None = None
        self._last_power_mode: bool | None = None
        self._slow_read: datetime | None = None
        self.gateway_device_id: str | None = None

    async def _async_setup(self) -> None:
        """Load day counters; refresh serial/firmware (an update may need a token)."""
        self._daily = await self._store.async_load() or {}
        self.layout = await self._layout_store.async_load()
        await self._async_read_inventory()
        try:
            info = await self.client.async_get_info()
        except EnvoyError as err:
            _LOGGER.debug("Could not read /info at startup: %s", err)
            return
        self.info = info
        if info.get("firmware") and info["firmware"] != self.config_entry.data.get(
            CONF_FIRMWARE
        ):
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={**self.config_entry.data, CONF_FIRMWARE: info["firmware"]},
            )

    # ------------------------------------------------------------------ token
    def _store_token(self) -> None:
        """Persist a new token in the config entry."""
        if self.client.token != self.config_entry.data.get(CONF_TOKEN):
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={**self.config_entry.data, CONF_TOKEN: self.client.token},
            )

    async def _async_renew_token(self, *, reason: str) -> bool:
        """Get a new token. Returns True on success.

        Rejected credentials start a re-authentication flow and are never
        retried by themselves, so the Enlighten account cannot get locked.
        Temporary failures back off 1, 2, 5, 10, 30 and 60 minutes.
        """
        now = dt_util.utcnow()
        if self._next_login and now < self._next_login:
            return False
        _LOGGER.debug("Requesting a new token from Enlighten (%s)", reason)
        try:
            await self.client.async_fetch_token()
        except EnlightenAuthError as err:
            self.last_token_error = str(err)
            raise ConfigEntryAuthFailed(str(err)) from err
        except EnlightenError as err:
            self.last_token_error = str(err)
            wait = LOGIN_BACKOFF_MINUTES[
                min(self._login_failures, len(LOGIN_BACKOFF_MINUTES) - 1)
            ]
            self._login_failures += 1
            self._next_login = now + timedelta(minutes=wait)
            _LOGGER.warning(
                "Could not get a token from Enlighten, retrying in %s min: %s",
                wait,
                err,
            )
            return False
        self._login_failures = 0
        self._next_login = None
        self.last_token_error = None
        self._store_token()
        return True

    async def _async_ensure_token(self) -> None:
        """Make sure there is a token that is not about to expire."""
        if not self.client.requires_token:
            return
        expires = self.client.token_expires
        now = dt_util.utcnow()
        if self.client.token and (expires is None or expires - now > TOKEN_RENEW_BEFORE):
            # Unknown expiry: keep using it; a 401 will trigger renewal.
            return
        if not self.client.has_credentials:
            if not self.client.token or (expires and expires <= now):
                raise ConfigEntryAuthFailed(
                    "The token has expired; enter a new token or Enlighten credentials"
                )
            return  # still valid for a while; nothing we can do automatically
        renewed = await self._async_renew_token(reason="token missing or expiring")
        if not renewed and (not self.client.token or (expires and expires <= now)):
            raise UpdateFailed(
                f"No valid token yet: {self.last_token_error or 'waiting to retry'}"
            )

    # ------------------------------------------------------------------- data
    async def _async_update_data(self) -> EnvoyData:
        """Fetch data from the gateway."""
        await self._async_ensure_token()
        try:
            started = dt_util.utcnow()
            try:
                production = await self.client.async_get_production()
            except EnvoyAuthError:
                # Token revoked or replaced: get a new one once, then retry.
                if not self.client.has_credentials:
                    raise ConfigEntryAuthFailed(
                        "The gateway rejected the token"
                    ) from None
                if not await self._async_renew_token(reason="token rejected"):
                    raise UpdateFailed(
                        f"Token rejected, renewing failed: {self.last_token_error}"
                    ) from None
                production = await self.client.async_get_production()

            api_v1 = await self.client.async_get_api_v1()

            now = dt_util.utcnow()
            if self.inverter_sensors and (
                self._inverters_read is None
                or now - self._inverters_read >= INVERTER_INTERVAL
            ):
                inverters = await self.client.async_get_inverters()
                if inverters is not None:
                    self._last_inverters = inverters
                device_data = await self.client.async_get_optional(
                    "/ivp/pdm/device_data"
                )
                if isinstance(device_data, dict):
                    self._last_device_data = device_data
                self._inverters_read = now
        except EnvoyAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except EnvoyError as err:
            raise UpdateFailed(str(err)) from err

        now = dt_util.utcnow()
        if self._inventory_read is None or now - self._inventory_read >= INVENTORY_INTERVAL:
            await self._async_read_inventory()
        if self._meters_next is None or now >= self._meters_next:
            meters = await self.client.async_get_meters()
            if meters is None:
                # Not metered or older firmware: try again much later.
                self._meters_next = now + METER_RETRY
                self._last_meters = None
            else:
                self._meters_next = None
                self._last_meters = meters

        if self._slow_read is None or now - self._slow_read >= SLOW_INTERVAL:
            self._slow_read = now
            self._last_home = await self.client.async_get_optional("/home.json")
            pel = await self.client.async_get_optional("/ivp/ss/pel_settings")
            self._last_pel = pel.get("PEL") if isinstance(pel, dict) else None
            self._last_power_mode = await self.client.async_get_production_mode()

        data = parse_production(
            production,
            api_v1,
            self._last_inverters if self.inverter_sensors else None,
            *(self._last_meters or (None, None)),
        )
        if self.inverter_sensors:
            merge_device_data(data, self._last_device_data)
            merge_inventory(data, self.inverter_details)
            if data.production_today is None and data.production_lifetime is None:
                # Only without any lifetime counter: the sum of the microinverters
                # runs some percent below the production meter (their reports lag
                # and they count their own AC), so the meter is used when present.
                today = [
                    i.energy_today
                    for i in data.inverters.values()
                    if i.energy_today is not None
                ]
                if today:
                    data.production_today = float(sum(today))
        self._apply_external_meters(data)
        data.network = parse_home(self._last_home)
        data.export_limit_enabled = (
            bool(self._last_pel) if self._last_pel is not None else None
        )
        data.production_forced_off = self._last_power_mode
        self._apply_daily(data)
        self._track_extremes(data)
        data.response_time = round((dt_util.utcnow() - started).total_seconds() * 1000, 0)
        if self.inverter_sensors and data.inverters:
            apply_health(
                data,
                self.layout,
                self.config_entry.options.get(
                    CONF_UNDERPERFORM_THRESHOLD, DEFAULT_UNDERPERFORM_THRESHOLD
                ),
            )
        if self.inverter_sensors and self.config_entry.options.get(CONF_LIVE_ESTIMATE, True):
            _estimate_live(data, self.forecast.data.hourly if self.forecast else None)
        self._remember_efficiency(data)
        self._update_issues(data)
        return data

    def _remember_efficiency(self, data: EnvoyData) -> None:
        """Keep each panel's efficiency of the day for the hours without sun.

        The value kept is the energy-weighted average of today (AC over DC in
        good light), not the last reading at dusk, which is low and misleading.
        """
        saved: dict[str, float] = self._daily.setdefault("efficiency", {})
        sums: dict[str, list[float]] = self._daily.setdefault("effsum", {})
        changed = False
        for serial, inv in data.inverters.items():
            live = inv.efficiency
            dc = inv.dc_power
            if live is not None and dc is not None and dc >= 30 and inv.power is not None:
                acc = sums.setdefault(serial, [0.0, 0.0])
                acc[0] += inv.power
                acc[1] += dc
                average = round(min(100.0, acc[0] / acc[1] * 100), 1)
                if saved.get(serial) != average:
                    saved[serial] = average
                    changed = True
            inv.last_efficiency = live if live is not None else saved.get(serial)
        if changed:
            self._store.async_delay_save(lambda: self._daily, 60)

    def _update_issues(self, data: EnvoyData) -> None:
        """Raise or clear repair issues (Settings > Repairs) for lasting problems."""
        now = dt_util.utcnow()
        wanted: dict[str, tuple[str, dict[str, str]]] = {}
        options = self.config_entry.options
        for serial, inv in data.inverters.items():
            where = inv.array or (inv.phase or "")
            if options.get(CONF_ALERT_NO_OUTPUT, True) and self._alerts.lasting(f"no_output_{serial}", bool(inv.no_output), now, NO_OUTPUT_ALERT):
                wanted[f"no_output_{serial}"] = (
                    "inverter_no_output",
                    {"serial": serial, "where": where},
                )
            if options.get(CONF_ALERT_UNDERPERFORM, True) and self._alerts.lasting(
                f"underperforming_{serial}", bool(inv.underperforming), now, UNDERPERFORM_ALERT
            ):
                wanted[f"underperforming_{serial}"] = (
                    "inverter_underperforming",
                    {
                        "serial": serial,
                        "where": where,
                        "performance": f"{inv.performance_week or inv.performance or 0:.0f}",
                    },
                )
        if options.get(CONF_ALERT_CLOUD, True) and data.network and self._alerts.lasting(
            "cloud", data.network.cloud_connected is False, now, CLOUD_OFFLINE_ALERT
        ):
            wanted["cloud_offline"] = ("cloud_offline", {"serial": self.client.serial or ""})

        entry_id = self.config_entry.entry_id
        for key, (translation_key, placeholders) in wanted.items():
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"{entry_id}_{key}",
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=translation_key,
                translation_placeholders=placeholders,
            )
        for key in self._issues - set(wanted):
            ir.async_delete_issue(self.hass, DOMAIN, f"{entry_id}_{key}")
        self._issues = set(wanted)

    @callback
    def async_clear_issues(self) -> None:
        """Remove this gateway's repair issues (on unload)."""
        for key in self._issues:
            ir.async_delete_issue(
                self.hass, DOMAIN, f"{self.config_entry.entry_id}_{key}"
            )
        self._issues = set()

    @callback
    def async_schedule_layout_refresh(self) -> None:
        """Fetch the panel layout in the background when it is missing or old."""
        if (self.layout or {}).get("source") == "manual":
            self.layout_status = "manual"
            return
        if not self.client.has_credentials:
            if not self.layout:
                self.layout_status = "no Enlighten e-mail/password (token only)"
            return
        fetched = (self.layout or {}).get("fetched")
        if (
            fetched
            and "lifetime_energy" in (self.layout or {})
            and dt_util.utcnow() - dt_util.parse_datetime(fetched) < LAYOUT_MAX_AGE
        ):
            return
        self.config_entry.async_create_background_task(
            self.hass, self._async_fetch_layout(), f"{DOMAIN} panel layout"
        )

    async def _async_fetch_layout(self) -> bool:
        serials = set(self.data.inverters) if self.data else set()
        try:
            layout = await self.client.async_fetch_layout(serials)
        except EnvoyError as err:
            _LOGGER.info("Panel layout not available from Enlighten: %s", err)
            self.layout_status = "; ".join(getattr(self.client, "layout_trace", None) or []) or str(err)
            self.async_update_listeners()
            return False
        if layout is None:
            self.layout_status = "; ".join(getattr(self.client, "layout_trace", None) or [])
            _LOGGER.info("Enlighten has no panel layout for this system: %s", self.layout_status)
            self.async_update_listeners()
            return False
        self.layout_status = "ok"
        layout["fetched"] = dt_util.utcnow().isoformat()
        self.layout = layout
        await self._layout_store.async_save(layout)
        self.async_update_listeners()
        return True

    async def async_set_manual_layout(self, arrays: list[dict]) -> None:
        """Store a layout the user drew in the card; it wins over Enlighten."""
        known = set(self.data.inverters) if self.data else set()
        clean, seen = [], set()
        for arr in arrays:
            modules = []
            for mod in arr.get("modules") or []:
                serial = str(mod.get("serial") or "")
                if serial not in known or serial in seen:
                    continue
                seen.add(serial)
                w, h = (200, 100) if float(mod.get("w", 100)) > float(mod.get("h", 200)) else (100, 200)
                modules.append(
                    {
                        "serial": serial,
                        "x": round(float(mod.get("x", 0)), 1),
                        "y": round(float(mod.get("y", 0)), 1),
                        "w": w,
                        "h": h,
                    }
                )
            if modules:
                clean.append({"label": str(arr.get("label") or "")[:40], "modules": modules})
        if not clean:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="empty_layout"
            )
        self.layout = {
            "source": "manual",
            "system_id": (self.layout or {}).get("system_id"),
            "arrays": clean,
            "fetched": dt_util.utcnow().isoformat(),
        }
        self.layout_status = "manual"
        await self._layout_store.async_save(self.layout)
        self.async_update_listeners()

    async def async_reset_layout(self) -> None:
        """Forget the drawn layout and use Enlighten (or the phase grouping) again."""
        self.layout = None
        self.layout_status = None
        await self._layout_store.async_remove()
        self.async_update_listeners()
        self.async_schedule_layout_refresh()

    async def async_refresh_layout(self) -> None:
        """Fetch the panel layout now (button)."""
        if not self.client.has_credentials:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="no_credentials"
            )
        if not await self._async_fetch_layout():
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="no_layout"
            )

    def force_full_refresh(self) -> None:
        """Next update reads everything again (refresh button)."""
        self._inverters_read = None
        self._inventory_read = None
        self._slow_read = None
        self._meters_next = None

    async def async_set_production(self, enabled: bool) -> None:
        """Switch production of all microinverters on or off."""
        try:
            await self.client.async_set_production(enabled)
        except EnvoyAuthError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="needs_installer"
            ) from err
        except EnvoyError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self._last_power_mode = not enabled
        self._slow_read = dt_util.utcnow()
        await self.async_request_refresh()

    async def async_renew_token(self) -> None:
        """Get a new token right now (button)."""
        if not self.client.has_credentials:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="no_credentials"
            )
        self._next_login = None
        if not await self._async_renew_token(reason="requested by user"):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": self.last_token_error or "?"},
            )
        await self.client.async_check_jwt()
        self.async_update_listeners()

    async def _async_read_inventory(self) -> None:
        """Part numbers, firmware and producing/communicating flags (hourly)."""
        inventory = await self.client.async_get_inventory()
        self._inventory_read = dt_util.utcnow()
        if inventory is not None:
            self.inverter_details = inventory

    def _track_extremes(self, data: EnvoyData) -> None:
        """Peak production, highest/lowest grid voltage and frequency of today."""
        now = dt_util.utcnow()
        ext: dict = self._daily.setdefault("ext", {})
        changed = False

        def keep(key: str, value: float | None, better) -> None:
            nonlocal changed
            if value is None:
                return
            old = ext.get(key)
            if old is None or better(value, old[0]):
                ext[key] = [round(value, 2), now.isoformat()]
                changed = True

        keep("peak", data.production_power, lambda new, old: new > old)
        volts = [p.voltage for p in data.grid_phases or data.production_phases if p.voltage]
        if volts:
            keep("vmax", max(volts), lambda new, old: new > old)
            keep("vmin", min(volts), lambda new, old: new < old)
            # Inverters disconnect at 253 V; time spent above 250 V is the warning sign.
            last = ext.get("tick")
            if last and max(volts) > 250:
                elapsed = (now - dt_util.parse_datetime(last)).total_seconds()
                if 0 < elapsed < 600:
                    ext["above"] = round(ext.get("above", 0) + elapsed / 60, 2)
                    changed = True
            ext["tick"] = now.isoformat()
        freq = data.frequency if data.frequency and FREQ_RANGE[0] <= data.frequency <= FREQ_RANGE[1] else None
        keep("fmin", freq, lambda new, old: new < old)
        keep("fmax", freq, lambda new, old: new > old)
        for key in ("fmin", "fmax"):  # drop glitches kept by older versions
            if ext.get(key) and not FREQ_RANGE[0] <= ext[key][0] <= FREQ_RANGE[1]:
                ext.pop(key)

        def val(key: str) -> tuple[float | None, datetime | None]:
            item = ext.get(key)
            return (item[0], dt_util.parse_datetime(item[1])) if item else (None, None)

        data.peak_power_today, data.peak_power_time = val("peak")
        data.grid_voltage_max_today, data.grid_voltage_max_time = val("vmax")
        data.grid_voltage_min_today, data.grid_voltage_min_time = val("vmin")
        data.frequency_min_today = val("fmin")[0]
        data.frequency_max_today = val("fmax")[0]
        data.minutes_above_250v_today = round(ext.get("above", 0), 1) if volts or ext.get("above") else None
        if changed:
            self._store.async_delay_save(lambda: self._daily, 60)

    def _ext_value(self, key: str, energy: bool = False) -> float | None:
        """A linked Home Assistant sensor in W (or Wh for energy)."""
        entity_id = self.config_entry.options.get(key)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        unit = state.attributes.get("unit_of_measurement")
        factor = (
            {"Wh": 1.0, "kWh": 1000.0, "MWh": 1_000_000.0} if energy
            else {"W": 1.0, "kW": 1000.0, "MW": 1_000_000.0}
        ).get(unit, 1.0)
        return value * factor

    def _ext_meter(self, key: str, sign: float = 1.0) -> PhaseData | None:
        """Everything a linked meter measures, like one channel of a CT.

        Only the power sensor is linked; voltage, current, power factor,
        apparent and reactive power and frequency are found on the same
        device (for a three-phase meter: the sensors of the same channel).
        """
        entity_id = self.config_entry.options.get(key)
        power = self._ext_value(key)
        if not entity_id or power is None:
            return None
        found = self._siblings(entity_id)

        def read(device_class: str) -> float | None:
            sib = found.get(device_class)
            state = self.hass.states.get(sib) if sib else None
            try:
                value = float(state.state) if state else None
            except (TypeError, ValueError):
                return None
            if value is None:
                return None
            unit = state.attributes.get("unit_of_measurement")
            if device_class in ("apparent_power", "reactive_power") and unit in ("kVA", "kvar"):
                value *= 1000
            if device_class == "current" and unit == "mA":
                value /= 1000
            return value

        pf = read("power_factor")
        pf_state = self.hass.states.get(found["power_factor"]) if "power_factor" in found else None
        if pf is not None and (
            abs(pf) > 1.5 or (pf_state and pf_state.attributes.get("unit_of_measurement") == "%")
        ):  # some meters (Shelly Gen1 among them) report %
            pf /= 100
        phase = PhaseData(
            power=round(power * sign, 1),
            voltage=read("voltage"),
            current=read("current"),
            apparent_power=read("apparent_power"),
            reactive_power=None if read("reactive_power") is None else read("reactive_power") * sign,
            power_factor=None if pf is None else round(abs(pf), 3),
        )
        # Meters without a power-factor sensor (Shelly Plus 1PM, PM Mini, Plug)
        # still measure voltage and current: S = V x I.
        if (
            phase.apparent_power is None
            and phase.power_factor is None
            and phase.voltage
            and phase.current is not None
        ):
            phase.apparent_power = round(max(abs(phase.power or 0), abs(phase.voltage * phase.current)), 1)
        if phase.apparent_power is None and phase.power_factor:
            phase.apparent_power = round(abs(phase.power) / phase.power_factor, 1)
        if phase.reactive_power is None and phase.apparent_power:
            phase.reactive_power = round(max(0.0, phase.apparent_power**2 - (phase.power or 0) ** 2) ** 0.5, 1)
        if phase.power_factor is None and phase.apparent_power:
            phase.power_factor = round(min(1.0, abs(phase.power) / phase.apparent_power), 3)
        if phase.power_factor is not None and phase.apparent_power is not None and phase.apparent_power < 5:
            phase.power_factor = None  # no load: cos phi means nothing
        phase.frequency = read("frequency")
        return phase

    def _siblings(self, entity_id: str) -> dict[str, str]:
        """Device-class -> entity id of the sensors measured with this one."""
        cache = self.__dict__.setdefault("_sibling_cache", {})
        if entity_id in cache:
            return cache[entity_id]
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(self.hass)
        entry = registry.async_get(entity_id)
        result: dict[str, str] = {}
        if entry and entry.device_id:
            own_object = entity_id.split(".", 1)[1]
            own_unique = str(entry.unique_id or "")

            def common(a: str, b: str) -> int:
                n = 0
                for x, y in zip(a, b, strict=False):
                    if x != y:
                        break
                    n += 1
                return n

            # Per device class the sensor that shares the longest name (or
            # unique id) with the linked power sensor: on a three-phase meter
            # that is the same channel ("..._phase_a_voltage", "em:0-a_pf").
            best: dict[str, tuple[int, int, str]] = {}
            for other in er.async_entries_for_device(registry, entry.device_id):
                if other.domain != "sensor" or other.disabled_by or other.entity_id == entity_id:
                    continue
                state = self.hass.states.get(other.entity_id)
                device_class = (state.attributes.get("device_class") if state else None) or other.device_class or other.original_device_class
                if not device_class:
                    continue
                score = max(
                    common(own_object, other.entity_id.split(".", 1)[1]),
                    common(own_unique, str(other.unique_id or "")) if own_unique else 0,
                )
                key = (score, -len(other.entity_id), other.entity_id)
                if str(device_class) not in best or key > best[str(device_class)]:
                    best[str(device_class)] = key
            result = {dc: key[2] for dc, key in best.items()}
            if result:
                cache[entity_id] = result
        return result

    def _apply_external_meters(self, data: EnvoyData) -> None:
        """Fill in what the gateway's own CTs would give, from linked sensors.

        A linked meter always wins over the gateway's own (slower) readings:
        a Shelly measures every second, the gateway's production comes from
        reports every few minutes or its CTs.
        """
        opts = self.config_entry.options
        if not any(opts.get(k) for k in (CONF_EXT_PRODUCTION_POWER, CONF_EXT_GRID_POWER, CONF_EXT_GRID_IMPORT, CONF_EXT_GRID_EXPORT, *CONF_EXT_GRID_PHASES)):
            return
        if opts.get(CONF_EXT_PRODUCTION_POWER):
            prod = self._ext_meter(
                CONF_EXT_PRODUCTION_POWER, -1.0 if opts.get(CONF_EXT_PRODUCTION_SIGN) == "negative" else 1.0
            )
            if prod is not None:
                prod.power = max(0.0, prod.power or 0.0)
                data.production_power = prod.power
                data.production_external = True
                data.production_phases = [prod]
                data.production_power_factor = prod.power_factor
                data.production_apparent_power = prod.apparent_power
                data.production_reactive_power = prod.reactive_power
                if data.frequency is None:
                    data.frequency = prod.frequency
        # Our convention: grid power positive = import, negative = export.
        export_positive = opts.get(CONF_EXT_GRID_SIGN) == "positive" or (
            CONF_EXT_GRID_SIGN not in opts and opts.get(CONF_EXT_GRID_INVERT)
        )
        sign = -1.0 if export_positive else 1.0
        grid = self._ext_value(CONF_EXT_GRID_POWER)
        phases = [self._ext_value(k) for k in CONF_EXT_GRID_PHASES]
        channels = [m for m in (self._ext_meter(k, sign) for k in CONF_EXT_GRID_PHASES) if m is not None]
        if not channels and opts.get(CONF_EXT_GRID_POWER):
            single = self._ext_meter(CONF_EXT_GRID_POWER, sign)
            channels = [single] if single is not None else []
        if channels:
            data.grid_phases = channels
            apparent = [c.apparent_power for c in channels]
            if all(a is not None for a in apparent):
                data.grid_apparent_power = round(sum(apparent), 1)
                total = sum(c.power or 0 for c in channels)
                if data.grid_apparent_power >= 1:
                    data.power_factor = round(min(1.0, abs(total) / data.grid_apparent_power), 3)
            reactive = [c.reactive_power for c in channels]
            if all(r is not None for r in reactive):
                data.grid_reactive_power = round(sum(reactive), 1)
            freqs = [c.frequency for c in channels]
            if data.frequency is None and any(f is not None for f in freqs):
                data.frequency = next(f for f in freqs if f is not None)
        if grid is None and any(p is not None for p in phases):
            grid = sum(p for p in phases if p is not None)
        if grid is not None:
            data.net_power = round(grid * sign, 1)
            if data.production_power is not None:
                data.consumption_power = round(max(0.0, data.production_power + data.net_power), 1)
            data.consumption_metered = True
        if any(p is not None for p in phases):
            data.net_phases = [PhaseData(power=None if p is None else round(p * sign, 1)) for p in phases]
        imp = self._ext_value(CONF_EXT_GRID_IMPORT, energy=True)
        exp = self._ext_value(CONF_EXT_GRID_EXPORT, energy=True)
        if imp is not None:
            data.grid_import_lifetime = imp
        if exp is not None:
            data.grid_export_lifetime = exp
        if imp is not None and exp is not None and data.production_lifetime is not None:
            data.consumption_lifetime = data.production_lifetime + imp - exp
            data.consumption_metered = True

    def _apply_daily(self, data: EnvoyData) -> None:
        """Fill in 'today' from the lifetime counters, reset at local midnight.

        Firmware 8 reports the lifetime counter as 'today', and the meters have
        no daily counter at all, so the start-of-day value is kept on disk.
        """
        today = dt_util.now().date().isoformat()
        if self._daily.get("date") != today:
            # Close the day: what each counter made since its start of day.
            closed: dict[str, float] = {}
            for name, lifetime_attr, _ in DAILY_COUNTERS:
                start = (self._daily.get("base") or {}).get(name)
                lifetime = getattr(data, lifetime_attr)
                if start is not None and lifetime is not None and lifetime >= start:
                    closed[name] = round(lifetime - start, 1)
            yesterday_date = (dt_util.now().date() - timedelta(days=1)).isoformat()
            self._daily = {
                "date": today,
                "base": {},
                "efficiency": self._daily.get("efficiency", {}),
                "yesterday": (
                    {"date": yesterday_date, **closed}
                    if self._daily.get("date") == yesterday_date and closed
                    else {}
                ),
            }
        base: dict[str, float] = self._daily.setdefault("base", {})
        changed = False
        for name, lifetime_attr, today_attr in DAILY_COUNTERS:
            lifetime = getattr(data, lifetime_attr)
            if lifetime is None:
                continue
            reported = getattr(data, today_attr)
            start = base.get(name)
            if reported is not None:
                start_from_device = lifetime - reported
                if start is None or abs(start - start_from_device) > 1:
                    base[name] = start_from_device
                    changed = True
                continue
            if start is None or lifetime < start:
                # First reading of the day (or the counter was reset).
                base[name] = start = lifetime
                changed = True
            setattr(data, today_attr, round(lifetime - start, 3))
        if changed:
            self._store.async_delay_save(lambda: self._daily, 30)
        yesterday = self._daily.get("yesterday") or {}
        for name, _, today_attr in DAILY_COUNTERS:
            value = yesterday.get(name)
            if value is not None:
                setattr(data, today_attr.replace("_today", "_yesterday"), value)
        if self._daily.get("seeded") != f"{today}/{SEED_VERSION}" and not self._seeding:
            self._seeding = True
            self.config_entry.async_create_background_task(
                self.hass, self._async_seed_today(today), "enphase_envoy_local seed today"
            )

    async def _async_seed_today(self, today: str) -> None:
        """Take today's start values and extremes from the recorder.

        After a restart, a reinstall or an update during the day the counters
        on disk can be missing or wrong; the recorder knows what the lifetime
        counters read at midnight and what the peaks of today were.
        """
        try:
            await self._async_seed(today)
        except Exception as err:  # noqa: BLE001 - seeding is a best effort
            _LOGGER.debug("Could not take today's values from the recorder: %s", err)
        finally:
            self._seeding = False
            if self._daily.get("date") == today:
                self._daily["seeded"] = f"{today}/{SEED_VERSION}"
                self._store.async_delay_save(lambda: self._daily, 5)

    async def _async_seed(self, today: str) -> None:
        if "recorder" not in self.hass.config.components:
            return
        for _ in range(30):  # the first reading of the gateway must be in
            if self.data is not None:
                break
            await asyncio.sleep(2)
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import statistics_during_period
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(self.hass)
        serial = self.config_entry.data.get(CONF_SERIAL)

        def entity(key: str) -> str | None:
            return registry.async_get_entity_id("sensor", DOMAIN, f"{serial}_{key}")

        midnight = dt_util.as_utc(dt_util.start_of_local_day())
        counters = {name: entity(lifetime_attr) for name, lifetime_attr, _ in DAILY_COUNTERS}
        ids = [i for i in counters.values() if i]
        if ids:
            # The hourly statistics row of 23:00-24:00 holds the counter at midnight.
            rows_by_id = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass, midnight - timedelta(hours=1), midnight, set(ids), "hour", None, {"state"},
            )
            base = self._daily.setdefault("base", {})
            lifetimes = {n: la for n, la, _ in DAILY_COUNTERS}
            for name, entity_id in counters.items():
                rows = rows_by_id.get(entity_id) if entity_id else None
                current = self.hass.states.get(entity_id) if entity_id else None
                if not rows or current is None or rows[-1].get("state") is None:
                    continue
                scale = {"Wh": 1.0, "kWh": 1000.0, "MWh": 1_000_000.0}.get(
                    current.attributes.get("unit_of_measurement"), 1.0
                )
                number = float(rows[-1]["state"]) * scale
                lifetime = getattr(self.data, lifetimes[name], None) if self.data else None
                if lifetime is not None and 0 <= lifetime - number < 500_000:
                    if abs(base.get(name, -1e12) - number) > 1:
                        _LOGGER.debug("Start of day for %s from the recorder: %s Wh", name, number)
                    base[name] = number

        # Yesterday's totals from the daily statistics, when the day was not closed here.
        if ids:
            days = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass, midnight - timedelta(days=1), midnight, set(ids), "day", None, {"change"},
            )
            closed: dict[str, float] = {}
            for name, entity_id in counters.items():
                current = self.hass.states.get(entity_id) if entity_id else None
                # The answer also holds today's running row: take yesterday's exactly.
                want = (midnight - timedelta(days=1)).timestamp()
                row = next(
                    (
                        r for r in (days.get(entity_id) or [] if entity_id else [])
                        if abs(_ts(r.get("start")) - want) < 1800
                    ),
                    None,
                )
                if row is None or current is None or row.get("change") is None:
                    continue
                scale = {"Wh": 1.0, "kWh": 1000.0, "MWh": 1_000_000.0}.get(
                    current.attributes.get("unit_of_measurement"), 1.0
                )
                value = float(row["change"]) * scale
                if 0 <= value < 500_000:
                    closed[name] = round(value, 1)
            if closed:
                self._daily["yesterday"] = {
                    "date": (dt_util.now().date() - timedelta(days=1)).isoformat(), **closed
                }

        # Peaks and extremes of today from the 5-minute statistics.
        keys = {
            "peak": (entity("production_power"), "max", max),
            "fmin": (entity("frequency"), "min", min),
            "fmax": (entity("frequency"), "max", max),
        }
        for phase in ("l1", "l2", "l3"):
            volt = entity(f"grid_phase_voltage_{phase}") or entity(f"production_phase_voltage_{phase}")
            keys[f"vmax_{phase}"] = (volt, "max", max)
            keys[f"vmin_{phase}"] = (volt, "min", min)
        stat_ids = {v[0] for v in keys.values() if v[0]}
        if not stat_ids:
            return
        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, midnight, None, stat_ids, "5minute", None, {"max", "min"}
        )
        ext: dict = self._daily.setdefault("ext", {})
        found: dict[str, list] = {}
        for key, (entity_id, kind, pick) in keys.items():
            best = None
            for row in stats.get(entity_id, []) if entity_id else []:
                value = row.get(kind)
                if value is None or (key.startswith("f") and not FREQ_RANGE[0] <= value <= FREQ_RANGE[1]):
                    continue
                if best is None or pick(value, best[0]) == value and value != best[0]:
                    start = row["start"]
                    when = dt_util.utc_from_timestamp(start) if isinstance(start, (int, float)) else dt_util.as_utc(start)
                    best = [round(float(value), 2), (when + timedelta(minutes=2, seconds=30)).isoformat()]
            if best:
                found[key.split("_")[0]] = (
                    best if key.split("_")[0] not in found
                    else (best if pick(best[0], found[key.split("_")[0]][0]) == best[0] else found[key.split("_")[0]])
                )
        better = {"peak": max, "vmax": max, "fmax": max, "vmin": min, "fmin": min}
        for key, item in found.items():
            old = ext.get(key)
            if old is None or better[key](item[0], old[0]) == item[0] and item[0] != old[0]:
                ext[key] = item
