"""What the solar panels earn, with day-ahead (EPEX SPOT) prices.

Prices: Energy-Charts (Fraunhofer ISE), free and without an account, every
European bidding zone, per quarter hour. Consumer price = (market + markup +
energy tax) x (1 + VAT), the same formula as the Easee Smart integration.

Every reading the production and the export since the previous reading are
valued at the price of that moment:

* self-use (production - export) saves the consumer price;
* export earns the consumer price with net metering ("salderen"), or the market
  price minus the export fee with a dynamic export contract.

Without an export meter all production is valued at the consumer price (the
same as net metering). The past is filled in once from the long-term
statistics, so totals and the payback time are there from the first day.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
import re
from typing import TYPE_CHECKING, Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

if TYPE_CHECKING:
    from .coordinator import EnvoyCoordinator

_LOGGER = logging.getLogger(__name__)

API_URL = "https://api.energy-charts.info/price"
STORAGE_VERSION = 1
BACKFILL_DAYS = 3660  # the whole history the statistics hold (up to ten years)
BACKFILL_VERSION = 5  # bump to rebuild the past from the statistics

# What is kept per day, month, year and in total (EUR and Wh).
FIELDS = ("savings", "export", "wh", "export_wh", "import_cost", "import_wh", "negative")

CONF_EARNINGS = "earnings"
CONF_ZONE = "price_zone"
CONF_MARKUP = "price_markup"
CONF_ENERGY_TAX = "price_energy_tax"
CONF_VAT = "price_vat"
CONF_EXPORT_MODE = "export_mode"  # net_metering | dynamic
CONF_EXPORT_FEE = "export_fee"
CONF_INVESTMENT = "investment"
CONF_EARLIER = "earlier_years"  # text, one line per year: "2020: 3900 kWh, 520 euro"
# Where the price comes from: dynamic (day-ahead) | fixed (own tariff) | entity (a price sensor).
CONF_PRICE_SOURCE = "price_source"
CONF_FIXED_PRICE = "fixed_price"  # EUR/kWh all-in
CONF_FIXED_PRICE_LOW = "fixed_price_low"  # off-peak (nights and weekends), optional
CONF_EXPORT_PRICE = "export_price_fixed"  # feed-in tariff without net metering
CONF_PRICE_ENTITY = "price_entity"
CONF_EXPORT_PRICE_ENTITY = "export_price_entity"
SOURCE_DYNAMIC, SOURCE_FIXED, SOURCE_ENTITY = "dynamic", "fixed", "entity"
PRICE_SOURCES = [SOURCE_DYNAMIC, SOURCE_FIXED, SOURCE_ENTITY]
DEFAULT_FIXED_PRICE = 0.25

BIDDING_ZONES = [
    "NL", "BE", "DE-LU", "AT", "FR", "CH", "DK1", "DK2", "NO1", "NO2", "NO3", "NO4", "NO5",
    "SE1", "SE2", "SE3", "SE4", "FI", "PL", "CZ", "SK", "HU", "SI", "HR", "IT-North",
    "ES", "PT", "EE", "LV", "LT",
]
COUNTRY_ZONE = {
    "NL": "NL", "BE": "BE", "DE": "DE-LU", "LU": "DE-LU", "AT": "AT", "FR": "FR", "CH": "CH",
    "DK": "DK1", "NO": "NO1", "SE": "SE3", "FI": "FI", "PL": "PL", "CZ": "CZ", "SK": "SK",
    "HU": "HU", "SI": "SI", "HR": "HR", "IT": "IT-North", "ES": "ES", "PT": "PT",
    "EE": "EE", "LV": "LV", "LT": "LT",
}
ZONE_DEFAULTS = {
    "NL": {"energy_tax": 0.0916, "vat": 21.0, "export_mode": "net_metering"},
    "BE": {"energy_tax": 0.0, "vat": 6.0, "export_mode": "dynamic"},
    "DE-LU": {"energy_tax": 0.0, "vat": 19.0, "export_mode": "dynamic"},
    "AT": {"energy_tax": 0.0, "vat": 20.0, "export_mode": "dynamic"},
    "FR": {"energy_tax": 0.0, "vat": 20.0, "export_mode": "dynamic"},
}


def default_zone(hass: HomeAssistant) -> str:
    return COUNTRY_ZONE.get((hass.config.country or "").upper(), "NL")


def zone_defaults(zone: str) -> dict[str, Any]:
    return ZONE_DEFAULTS.get(zone, {"energy_tax": 0.0, "vat": 0.0, "export_mode": "dynamic"})


def consumer_price(market: float, markup: float, energy_tax: float, vat_pct: float) -> float:
    """(market + markup + energy tax) x (1 + VAT), EUR/kWh."""
    return (market + markup + energy_tax) * (1 + vat_pct / 100)


def off_peak(moment: datetime) -> bool:
    """Nights (23:00-07:00) and weekends: the usual off-peak hours."""
    local = dt_util.as_local(moment)
    return local.weekday() >= 5 or local.hour >= 23 or local.hour < 7


def entity_price(hass: HomeAssistant, entity_id: str | None) -> float | None:
    """EUR/kWh a price sensor shows now (ct/kWh and EUR/MWh are converted)."""
    state = hass.states.get(entity_id) if entity_id else None
    if state is None:
        return None
    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None
    return value * unit_factor(state.attributes.get("unit_of_measurement"))


def unit_factor(unit: str | None) -> float:
    """Factor from the unit of a price sensor to EUR/kWh."""
    text = (unit or "").lower().replace(" ", "")
    if "mwh" in text:
        return 0.001
    if text.startswith(("ct", "c/", "cent", "¢", "öre", "ore")):
        return 0.01
    return 1.0


def suggest_price_entity(hass: HomeAssistant) -> str | None:
    """A sensor that looks like the electricity price of an energy supplier."""
    words = ("price", "prijs", "tarief", "tariff", "preis", "stroom", "electric", "strom")
    best: tuple[int, str] | None = None
    for state in hass.states.async_all("sensor"):
        unit = (state.attributes.get("unit_of_measurement") or "").lower()
        eid = state.entity_id
        if "kwh" not in unit or not any(c in unit for c in ("eur", "€", "ct", "cent")):
            continue
        if DOMAIN in eid or "envoy" in eid or "gas" in eid:
            continue
        try:
            float(state.state)
        except (TypeError, ValueError):
            continue
        score = sum(word in eid for word in words) - 2 * any(w in eid for w in ("export", "teruglever", "return", "einspeis"))
        if best is None or score > best[0]:
            best = (score, eid)
    return best[1] if best else None


@dataclass
class Tariff:
    """The user's contract."""

    zone: str
    markup: float
    energy_tax: float
    vat: float
    export_mode: str
    export_fee: float
    source: str = SOURCE_DYNAMIC
    fixed_price: float = DEFAULT_FIXED_PRICE
    fixed_price_low: float | None = None
    export_price_fixed: float = 0.0

    def import_price(self, market: float) -> float:
        """Consumer price for a market price (dynamic contract)."""
        return consumer_price(market, self.markup, self.energy_tax, self.vat)

    def export_price(self, market: float) -> float:
        """What export earns for a market price (dynamic contract)."""
        pair = self.pair(market, None)
        return pair[1] if pair else 0.0

    def pair(
        self,
        market: float | None,
        moment: datetime | None,
        entity_import: float | None = None,
        entity_export: float | None = None,
    ) -> tuple[float, float] | None:
        """(import, export) EUR/kWh, or None while the price is not known.

        Net metering: export is worth what import costs. Otherwise the market
        price (dynamic), the supplier's sensor or the fixed feed-in tariff.
        The export fee is taken off in every case.
        """
        if self.source == SOURCE_FIXED:
            low = self.fixed_price_low
            price = low if low is not None and moment is not None and off_peak(moment) else self.fixed_price
        elif self.source == SOURCE_ENTITY:
            price = entity_import
        else:
            price = None if market is None else self.import_price(market)
        if price is None:
            return None
        if self.export_mode == "net_metering":
            export = price
        elif self.source == SOURCE_DYNAMIC:
            export = market
        elif self.source == SOURCE_ENTITY and entity_export is not None:
            export = entity_export
        else:
            export = self.export_price_fixed
        return price, export - self.export_fee

    def value(
        self, market: float, production_wh: float, export_wh: float | None, import_wh: float | None = None
    ) -> dict[str, float]:
        """Value of these Wh at a market price (dynamic contract)."""
        pair = self.pair(market, None)
        return value_of(pair[0], pair[1], production_wh, export_wh, import_wh)


def value_of(
    import_price: float, export_price: float, production_wh: float, export_wh: float | None,
    import_wh: float | None = None,
) -> dict[str, float]:
    """EUR saved by self-use, earned by export and paid for import, for these Wh.

    ``negative`` is what export cost while the export price was below zero.
    Without an export meter all production counts as self-use.
    """
    out = dict.fromkeys(FIELDS, 0.0)
    out["wh"] = production_wh
    if import_wh is not None and import_wh > 0:
        out["import_wh"] = import_wh
        out["import_cost"] = import_wh / 1000 * import_price
    if export_wh is None:
        out["savings"] = production_wh / 1000 * import_price
        return out
    export_wh = min(max(export_wh, 0.0), production_wh)
    out["savings"] = (production_wh - export_wh) / 1000 * import_price
    out["export"] = export_wh / 1000 * export_price
    out["export_wh"] = export_wh
    if export_price < 0:
        out["negative"] = -out["export"]
    return out


def parse_prices(data: dict[str, Any]) -> list[tuple[datetime, float]]:
    """[(start UTC, market EUR/kWh)] from an Energy-Charts answer."""
    out: list[tuple[datetime, float]] = []
    for ts, price in zip(data.get("unix_seconds") or [], data.get("price") or [], strict=False):
        if price is not None:
            out.append((datetime.fromtimestamp(int(ts), tz=UTC), float(price) / 1000))
    return sorted(out)


def price_at(points: list[tuple[datetime, float]], moment: datetime) -> float | None:
    """Market price of the slot that contains this moment."""
    found = None
    for start, price in points:
        if start <= moment:
            found = (start, price)
        else:
            break
    if found and moment - found[0] <= timedelta(hours=1):
        return found[1]
    return None


def parse_earlier(text: str | None) -> list[tuple[int, float, float | None]]:
    """Years from before Home Assistant had data: (year, kWh, euro or None).

    One line per year, for example "2021: 3900 kWh, 520 euro" or just
    "2021: 3900" (the euro is then estimated from the recorded average).
    """
    rows: dict[int, tuple[float, float | None]] = {}
    for line in (text or "").splitlines():
        found = re.match(r"^\s*(\d{4})\s*[:;=\-]?\s*([\d.,]+)\s*(?:kwh)?\s*(?:[;,/]|euro|eur|€)?\s*([\d.,]+)?", line, re.I)
        if not found:
            continue
        def number(raw: str | None) -> float | None:
            if not raw:
                return None
            raw = raw.strip(".,")
            if "," in raw and "." in raw:
                raw = raw.replace(".", "").replace(",", ".")
            elif "," in raw:
                raw = raw.replace(",", ".")
            elif raw.count(".") == 1 and len(raw.split(".")[1]) == 3:
                raw = raw.replace(".", "")  # 3.900 is thousands
            try:
                return float(raw)
            except ValueError:
                return None
        year, kwh, euro = int(found.group(1)), number(found.group(2)), number(found.group(3))
        if kwh is not None and 1990 < year < 2100:
            rows[year] = (kwh, euro)
    return [(year, kwh, euro) for year, (kwh, euro) in sorted(rows.items())]



class Earnings:
    """Keeps what the panels saved and earned, per day, month, year and in total."""

    def __init__(self, hass: HomeAssistant, coordinator: EnvoyCoordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self._store: Store[dict] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{coordinator.config_entry.entry_id}.earnings"
        )
        self.data: dict[str, Any] = {}
        self.points: list[tuple[datetime, float]] = []
        self._fetched: datetime | None = None
        self.error: str | None = None
        self._cache_store: Store[dict] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{coordinator.config_entry.entry_id}.market_prices"
        )
        self._last: tuple[float, float | None, float | None] | None = None  # production, export, import Wh
        self._loaded = False
        self._backfilling = False
        self._generation = 0
        self._hist: dict[str, Any] = {}
        self._hist_stamp: tuple[str, int] | None = None

    # --------------------------------------------------------------- tariff
    @property
    def tariff(self) -> Tariff:
        opts = self.coordinator.config_entry.options
        zone = opts.get(CONF_ZONE) or default_zone(self.hass)
        defaults = zone_defaults(zone)
        low = opts.get(CONF_FIXED_PRICE_LOW)
        return Tariff(
            zone=zone,
            markup=float(opts.get(CONF_MARKUP, 0.0)),
            energy_tax=float(opts.get(CONF_ENERGY_TAX, defaults["energy_tax"])),
            vat=float(opts.get(CONF_VAT, defaults["vat"])),
            export_mode=opts.get(CONF_EXPORT_MODE, defaults["export_mode"]),
            export_fee=float(opts.get(CONF_EXPORT_FEE, 0.0)),
            source=opts.get(CONF_PRICE_SOURCE, SOURCE_DYNAMIC),
            fixed_price=float(opts.get(CONF_FIXED_PRICE, DEFAULT_FIXED_PRICE)),
            fixed_price_low=float(low) if low not in (None, "") else None,
            export_price_fixed=float(opts.get(CONF_EXPORT_PRICE, 0.0)),
        )

    def _signature(self) -> list[Any]:
        """Changes when the contract changes: the past is then valued again."""
        t = self.tariff
        opts = self.coordinator.config_entry.options
        return [
            t.source, t.zone, t.markup, t.energy_tax, t.vat, t.export_mode, t.export_fee, t.fixed_price,
            t.fixed_price_low, t.export_price_fixed, opts.get(CONF_PRICE_ENTITY), opts.get(CONF_EXPORT_PRICE_ENTITY),
        ]

    def prices_at(self, moment: datetime) -> tuple[float | None, float, float] | None:
        """(market, import, export) EUR/kWh at a moment of today or tomorrow."""
        t = self.tariff
        opts = self.coordinator.config_entry.options
        market = price_at(self.points, moment) if t.source == SOURCE_DYNAMIC else None
        pair = t.pair(
            market, moment,
            entity_price(self.hass, opts.get(CONF_PRICE_ENTITY)),
            entity_price(self.hass, opts.get(CONF_EXPORT_PRICE_ENTITY)),
        )
        return (market, pair[0], pair[1]) if pair else None

    @property
    def investment(self) -> float | None:
        value = self.coordinator.config_entry.options.get(CONF_INVESTMENT)
        return float(value) if value else None

    def _enlighten_years(self) -> dict[int, float]:
        """kWh per year from Enlighten's lifetime history, for the days before Home Assistant had data."""
        layout = getattr(self.coordinator, "layout", None) or {}
        life = layout.get("lifetime_energy") or {}
        since = (self.data.get("total") or {}).get("since")
        first = dt_util.parse_datetime(since) if since else None
        try:
            start = datetime.fromisoformat(life["start_date"]).date()
        except (KeyError, ValueError, TypeError):
            return {}
        cutoff = dt_util.as_local(first).date() if first else None
        years: dict[int, float] = {}
        for index, wh in enumerate(life.get("production") or []):
            day = start + timedelta(days=index)
            if cutoff is None or day >= cutoff:
                break
            years[day.year] = years.get(day.year, 0.0) + (wh or 0) / 1000
        return {year: kwh for year, kwh in years.items() if kwh > 0}

    def earlier(self) -> list[list[Any]]:
        """[[year, savings, export, kWh, estimated], ...] for the years before the data.

        From Enlighten's history when the account is linked, over which
        lines typed in the options win.
        """
        manual = {year: (kwh, euro) for year, kwh, euro in parse_earlier(self.coordinator.config_entry.options.get(CONF_EARLIER))}
        rows: dict[int, tuple[float, float | None]] = {year: (kwh, None) for year, kwh in self._enlighten_years().items()}
        rows.update(manual)
        if not rows:
            return []
        total = self.data.get("total") or {}
        recorded = (total.get("savings", 0.0) + total.get("export", 0.0)) / (total["wh"] / 1000) if total.get("wh", 0) > 1000 else 0.0
        return [
            [year, round(euro if euro is not None else kwh * recorded, 2), 0.0, round(kwh, 1), euro is None]
            for year, (kwh, euro) in sorted(rows.items())
        ]

    def since_total(self) -> str | None:
        """When the total starts: the first reading, or the first year entered by hand."""
        since = (self.data.get("total") or {}).get("since")
        early = self.earlier()
        if early:
            first = datetime(early[0][0], 1, 1, tzinfo=UTC)
            parsed = dt_util.parse_datetime(since) if since else None
            if parsed is None or first < parsed:
                return first.isoformat()
        return since

    # ----------------------------------------------------------------- prices
    async def _async_prices(self, start: datetime, end: datetime) -> list[tuple[datetime, float]]:
        session = async_get_clientsession(self.hass)
        params = {"bzn": self.tariff.zone, "start": start.date().isoformat(), "end": end.date().isoformat()}
        async with session.get(API_URL, params=params, timeout=aiohttp.ClientTimeout(total=60)) as resp:
            resp.raise_for_status()
            return parse_prices(await resp.json(content_type=None))

    async def _async_refresh_prices(self) -> None:
        if self.tariff.source != SOURCE_DYNAMIC:
            self.error = None
            if self.tariff.source == SOURCE_ENTITY and self.prices_at(dt_util.utcnow()) is None:
                self.error = "price sensor has no value"
            return
        now = dt_util.utcnow()
        has_tomorrow = any(
            dt_util.as_local(p[0]).date() == dt_util.now().date() + timedelta(days=1) for p in self.points
        )
        age = (now - self._fetched).total_seconds() if self._fetched else 1e9
        if self.points and age < (900 if not has_tomorrow and dt_util.now().hour >= 12 else 3 * 3600):
            return
        self._fetched = now
        try:
            today = dt_util.now()
            self.points = await self._async_prices(today - timedelta(days=1), today + timedelta(days=2))
            self.error = None
        except Exception as err:  # noqa: BLE001 - prices must never break the integration
            self.error = str(err) or type(err).__name__
            _LOGGER.info("Day-ahead prices not available: %s", self.error)

    # ---------------------------------------------------------------- buckets
    def _keys(self, moment: datetime) -> dict[str, str]:
        local = dt_util.as_local(moment)
        return {"day": local.date().isoformat(), "month": local.strftime("%Y-%m"), "year": str(local.year)}

    def _add(self, moment: datetime, value: dict[str, float]) -> None:
        keys = self._keys(moment)
        for period, key in keys.items():
            bucket = self.data.setdefault(period, {})
            if bucket.get("key") != key:
                bucket.clear()
                bucket["key"] = key
            for field in FIELDS:
                bucket[field] = bucket.get(field, 0.0) + value.get(field, 0.0)
        total = self.data.setdefault("total", {})
        for field in FIELDS:
            total[field] = total.get(field, 0.0) + value.get(field, 0.0)
        total.setdefault("since", moment.isoformat())
        day = self.data.setdefault("days", {}).setdefault(keys["day"], [0.0] * len(FIELDS))
        for index, field in enumerate(FIELDS):
            day[index] += value.get(field, 0.0)

    @staticmethod
    def _shape(bucket: dict[str, float]) -> dict[str, float]:
        out = {
            field: (bucket.get(field, 0.0) if field.endswith("wh") else round(bucket.get(field, 0.0), 2))
            for field in FIELDS
        }
        out["total"] = round(bucket.get("savings", 0.0) + bucket.get("export", 0.0), 2)
        # What the grid cost after export: import minus what export brought in.
        out["net_cost"] = round(bucket.get("import_cost", 0.0) - bucket.get("export", 0.0), 2)
        return out

    def period(self, name: str) -> dict[str, float] | None:
        """The FIELDS plus 'total' and 'net_cost' of a period.

        'day', 'month', 'year', 'total', or from the days kept: 'yesterday',
        'last_month', 'last_year'.
        """
        if name in ("yesterday", "last_month", "last_year"):
            return self._shape(self._history()[name]) if self.data.get("days") else None
        bucket = self.data.get(name)
        if not bucket:
            return None
        if name == "total":
            bucket = dict(bucket)
            for _year, euro, _export, kwh, _estimated in self.earlier():
                bucket["savings"] = bucket.get("savings", 0.0) + euro
                bucket["wh"] = bucket.get("wh", 0.0) + kwh * 1000
        if name != "total" and bucket.get("key") != self._keys(dt_util.utcnow())[name]:
            return self._shape({})
        return self._shape(bucket)

    # ---------------------------------------------------------------- history
    def _history(self) -> dict[str, Any]:
        """Sums over the closed days; computed once a day (and after a backfill)."""
        now = dt_util.now()
        today = now.date()
        stamp = (today.isoformat(), self._generation)
        if self._hist_stamp == stamp:
            return self._hist
        yesterday = (today - timedelta(days=1)).isoformat()
        last_month = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        last_year = str(today.year - 1)
        recent_from = (today - timedelta(days=30)).isoformat()
        list_from = (today - timedelta(days=34)).isoformat()
        sums: dict[str, dict[str, float]] = {k: dict.fromkeys(FIELDS, 0.0) for k in ("yesterday", "last_month", "last_year", "recent")}
        months: dict[str, list[float]] = {}
        years: dict[str, list[float]] = {}
        best: tuple[float, str] | None = None
        days_this_year = 0
        recent_days: list[list[Any]] = []

        def add(target: dict[str, float], row: list[float]) -> None:
            for index, field in enumerate(FIELDS):
                target[field] += row[index]

        for key, row in sorted((self.data.get("days") or {}).items()):
            if key >= today.isoformat() or len(row) < len(FIELDS):
                continue
            earned = row[0] + row[1]
            if key == yesterday:
                add(sums["yesterday"], row)
            if key[:7] == last_month:
                add(sums["last_month"], row)
            if key[:4] == last_year:
                add(sums["last_year"], row)
            if key >= recent_from:
                add(sums["recent"], row)
            if key >= list_from:
                recent_days.append([key, round(row[0], 2), round(row[1], 2), round(row[2] / 1000, 2), round(row[4], 2)])
            if key[:4] == str(today.year):
                days_this_year += 1
            for bucket, name in ((months, key[:7]), (years, key[:4])):
                agg = bucket.setdefault(name, [0.0, 0.0, 0.0, 0.0])
                agg[0] += row[0]
                agg[1] += row[1]
                agg[2] += row[2] / 1000
                agg[3] += row[4]
            if best is None or earned > best[0]:
                best = (earned, key)
        recent = sums["recent"]
        self._hist = {
            **sums,
            "months": months,
            "years": years,
            "best": best,
            "days_this_year": days_this_year,
            "recent_days": recent_days,
            # Share of the production used at home lately; 1 without an export meter.
            "self_share": (
                max(0.0, min(1.0, 1 - recent["export_wh"] / recent["wh"])) if recent["wh"] > 1000 else None
            ),
        }
        self._hist_stamp = stamp
        return self._hist

    def months(self) -> list[list[Any]]:
        """[[YYYY-MM, savings, export, kWh, import cost], ...] of every month (for the cards)."""
        hist = self._history()
        months = {k: list(v) for k, v in hist["months"].items()}
        today = self.period("day")
        if today:
            agg = months.setdefault(dt_util.now().strftime("%Y-%m"), [0.0, 0.0, 0.0, 0.0])
            agg[0] += today["savings"]
            agg[1] += today["export"]
            agg[2] += today["wh"] / 1000
            agg[3] += today["import_cost"]
        return [[k, round(v[0], 2), round(v[1], 2), round(v[2], 1), round(v[3], 2)] for k, v in sorted(months.items())]

    def recent_days(self) -> list[list[Any]]:
        """[[date, savings, export, kWh, import cost], ...] of the last five weeks, today included."""
        rows = list(self._history()["recent_days"])
        today = self.period("day")
        if today:
            rows.append([
                dt_util.now().date().isoformat(), today["savings"], today["export"],
                round(today["wh"] / 1000, 2), today["import_cost"],
            ])
        return rows

    def best_day(self) -> tuple[float, str] | None:
        """(EUR, date) of the day that earned most, today included."""
        best = self._history()["best"]
        today = self.period("day")
        if today and (best is None or today["total"] > best[0]):
            return today["total"], dt_util.now().date().isoformat()
        return (round(best[0], 2), best[1]) if best else None

    def average_day(self) -> float | None:
        """Average earned per day this year."""
        year = self.period("year")
        days = self._history()["days_this_year"] + 1
        return round(year["total"] / days, 2) if year and days >= 2 else None

    def _snapshot(self) -> dict[str, Any]:
        """What goes to disk: the days rounded, to keep the file small."""
        data = dict(self.data)
        data["days"] = {k: [round(x, 4) for x in v] for k, v in (self.data.get("days") or {}).items()}
        return data

    # ----------------------------------------------------------------- update
    async def async_update(self, *_: Any) -> None:
        """Called after every gateway reading."""
        if not self._loaded:
            self.data = await self._store.async_load() or {}
            # The hourly market prices used to be in the same file, which was
            # then written every minute: they have their own file now.
            old_cache = self.data.pop("market_cache", None)
            if old_cache and not await self._cache_store.async_load():
                await self._cache_store.async_save(old_cache)
            self._loaded = True
        await self._async_refresh_prices()
        retry = self.data.get("backfill_retry")
        due = retry is None or dt_util.utcnow() >= dt_util.parse_datetime(retry)
        stale = self.data.get("backfill") != BACKFILL_VERSION or self.data.get("tariff") != self._signature()
        if (stale and due) and not self._backfilling:
            self._backfilling = True
            self.coordinator.config_entry.async_create_background_task(
                self.hass, self._async_backfill(), f"{DOMAIN} earnings backfill"
            )
        data = self.coordinator.data
        if data is None or data.production_lifetime is None:
            return
        now = dt_util.utcnow()
        current = (data.production_lifetime, data.grid_export_lifetime, data.grid_import_lifetime)
        previous, self._last = self._last, current
        prices = self.prices_at(now)
        if previous is None or prices is None or self._backfilling:
            return

        def delta(index: int) -> float | None:
            if current[index] is None or previous[index] is None:
                return None
            change = current[index] - previous[index]
            return change if 0 <= change <= 5000 else None  # not a counter jump

        produced = delta(0)
        imported = delta(2)
        if produced is None or (produced <= 0 and not imported):
            return
        self._add(now, value_of(prices[1], prices[2], produced, delta(1) if produced > 0 else 0.0, imported))
        self._store.async_delay_save(self._snapshot, 60)

    # ---------------------------------------------------------- the past
    async def _async_backfill(self) -> None:
        """Value the past production once, from the hourly statistics."""
        try:
            await self._async_do_backfill()
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Could not fill in past earnings: %s", err)
            self.data["backfill_retry"] = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
        finally:
            self._backfilling = False

    async def _async_do_backfill(self) -> None:
        # Other integrations (e.g. the core Enphase one, with the longest
        # history) must be loaded first, or their counters are not found.
        for _ in range(60):
            if self.hass.is_running:
                break
            await asyncio.sleep(10)
        await asyncio.sleep(30)
        signature = self._signature()

        def nothing_to_do() -> None:
            self.data["backfill"] = BACKFILL_VERSION
            self.data["tariff"] = signature
            self.data.pop("backfill_retry", None)

        if "recorder" not in self.hass.config.components:
            nothing_to_do()
            return
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import statistics_during_period

        registry = er.async_get(self.hass)
        serial = self.coordinator.config_entry.data.get("serial")
        own_prod = registry.async_get_entity_id("sensor", DOMAIN, f"{serial}_production_lifetime")
        own_exp = registry.async_get_entity_id("sensor", DOMAIN, f"{serial}_grid_export_lifetime")
        # The longest production history: ours or another lifetime counter of this gateway.
        candidates = [own_prod] if own_prod else []
        for state in self.hass.states.async_all("sensor"):
            eid = state.entity_id
            if (
                serial and serial in eid and eid not in candidates
                and state.attributes.get("state_class") == "total_increasing"
                and state.attributes.get("unit_of_measurement") in ("Wh", "kWh", "MWh")
                and "produc" in eid and ("lifetime" in eid or "totaal" in eid) and "net" not in eid
            ):
                candidates.append(eid)
        own_imp = registry.async_get_entity_id("sensor", DOMAIN, f"{serial}_grid_import_lifetime")
        # Our own meters first; the core Enphase integration (often with a
        # much longer history) fills in the hours from before ours.
        exports = [e for e in (own_exp, registry.async_get_entity_id("sensor", "enphase_envoy", f"{serial}_lifetime_net_production")) if e]
        imports = [e for e in (own_imp, registry.async_get_entity_id("sensor", "enphase_envoy", f"{serial}_lifetime_net_consumption")) if e]
        end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        start = end - timedelta(days=BACKFILL_DAYS)
        ids = {*candidates, *exports, *imports}
        if not ids:
            nothing_to_do()
            return
        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, start, end, ids, "hour", None, {"change"}
        )
        units = {eid: (self.hass.states.get(eid).attributes.get("unit_of_measurement") if self.hass.states.get(eid) else "kWh") for eid in ids}
        factor = {"Wh": 1.0, "kWh": 1000.0, "MWh": 1_000_000.0}

        def series(eid: str | None, limit: float = 10_000) -> dict[datetime, float]:
            out: dict[datetime, float] = {}
            for row in stats.get(eid, []) if eid else []:
                if row.get("change") is None:
                    continue
                s = row["start"]
                moment = dt_util.utc_from_timestamp(s) if isinstance(s, (int, float)) else dt_util.as_utc(s)
                wh = float(row["change"]) * factor.get(units.get(eid), 1000.0)
                if 0 <= wh <= limit:  # leave out counter jumps
                    out[moment] = wh
            return out

        production = max((series(eid) for eid in candidates), key=len, default={})

        def merged(entity_ids: list[str], limit: float) -> dict[datetime, float]:
            out: dict[datetime, float] = {}
            for eid in reversed(entity_ids):
                out.update(series(eid, limit))
            return out

        export = merged(exports, 10_000)
        imported = merged(imports, 60_000)  # a car charging next to the house
        if not production:
            nothing_to_do()
            return
        first = min(production)
        until = end
        tariff = self.tariff
        hours = sorted(
            m for m in {*production, *imported}
            if first <= m < until and (production.get(m, 0) > 0 or imported.get(m, 0) > 0)
        )
        missing_chunks = 0
        market: dict[datetime, float] = {}
        sensor_import: dict[datetime, float] = {}
        sensor_export: dict[datetime, float] = {}
        now_import = now_export = None
        if tariff.source == SOURCE_DYNAMIC:
            market, missing_chunks = await self._async_past_market(hours, first, until)
        elif tariff.source == SOURCE_ENTITY:
            # What the supplier's sensor showed in the past, where the
            # statistics have it; otherwise what it shows now.
            opts = self.coordinator.config_entry.options
            price_ids = [e for e in (opts.get(CONF_PRICE_ENTITY), opts.get(CONF_EXPORT_PRICE_ENTITY)) if e]
            means = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, start, end, set(price_ids), "hour", None, {"mean"}
            ) if price_ids else {}

            def price_series(eid: str | None) -> dict[datetime, float]:
                state = self.hass.states.get(eid) if eid else None
                scale = unit_factor(state.attributes.get("unit_of_measurement")) if state else 1.0
                out: dict[datetime, float] = {}
                for row in means.get(eid, []) if eid else []:
                    if row.get("mean") is None:
                        continue
                    s = row["start"]
                    moment = dt_util.utc_from_timestamp(s) if isinstance(s, (int, float)) else dt_util.as_utc(s)
                    out[moment] = float(row["mean"]) * scale
                return out

            sensor_import = price_series(opts.get(CONF_PRICE_ENTITY))
            sensor_export = price_series(opts.get(CONF_EXPORT_PRICE_ENTITY))
            now_import = entity_price(self.hass, opts.get(CONF_PRICE_ENTITY))
            now_export = entity_price(self.hass, opts.get(CONF_EXPORT_PRICE_ENTITY))
        # The past is rebuilt from scratch; live tracking continues from here.
        self.data = {"total": {}}
        without_price = 0
        for count, moment in enumerate(hours):
            pair = tariff.pair(
                market.get(moment), moment,
                sensor_import.get(moment, now_import), sensor_export.get(moment, now_export),
            )
            if pair is None:
                without_price += 1
                continue
            # An hour without an export reading (from before the meter): all
            # production at the consumer price, the same as net metering.
            self._add(
                moment,
                value_of(pair[0], pair[1], production.get(moment, 0.0), export.get(moment), imported.get(moment)),
            )
            if count % 2000 == 1999:
                await asyncio.sleep(0)  # ten years is 87,000 hours: let the rest run
        self.data["total"]["since"] = first.isoformat()
        self.data["tariff"] = signature
        if missing_chunks:
            # Try the missing prices again in an hour; the totals so far stay.
            self.data["backfill_retry"] = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
        else:
            self.data["backfill"] = BACKFILL_VERSION
        self.data["backfill_info"] = {
            "hours": len(production), "hours_without_price": without_price,
            "export_hours": len(export), "import_hours": len(imported),
            "price_chunks_failed": missing_chunks, "until": until.isoformat(),
        }
        self._last = None
        self._generation += 1
        await self._store.async_save(self._snapshot())
        self.coordinator.async_update_listeners()

    async def _async_past_market(
        self, hours: list[datetime], first: datetime, until: datetime
    ) -> tuple[dict[datetime, float], int]:
        """Hourly market prices of the past: ({hour: EUR/kWh}, chunks that failed).

        Kept on disk between runs, so only what is missing is fetched.
        """
        cache: dict[str, float] = dict(await self._cache_store.async_load() or {})
        zone = self.tariff.zone
        if cache.get("zone") not in (None, zone):
            cache = {}  # another bidding zone: other prices
        cache.pop("zone", None)

        def add_prices(points: list[tuple[datetime, float]]) -> None:
            hourly: dict[int, list[float]] = {}
            for moment, price in points:
                hourly.setdefault(int(moment.timestamp()) // 3600, []).append(price)
            for hour, values in hourly.items():
                cache[str(hour)] = round(sum(values) / len(values), 5)

        add_prices(self.points)
        wanted = {int(m.timestamp()) // 3600 for m in hours}
        cursor = first
        missing_chunks = 0
        while cursor < until:
            chunk_end = min(cursor + timedelta(days=14), until + timedelta(days=1))
            lo, hi = int(cursor.timestamp()) // 3600, int(chunk_end.timestamp()) // 3600
            if any(str(h) not in cache for h in wanted if lo <= h < hi):
                for attempt in range(3):
                    try:
                        add_prices(await self._async_prices(cursor, chunk_end))
                        break
                    except Exception as err:  # noqa: BLE001 - often too many requests
                        if attempt == 2:
                            missing_chunks += 1
                            _LOGGER.info("Past prices not available (%s): %s", cursor.date(), err)
                        else:
                            await asyncio.sleep(10 * (attempt + 1))
                await asyncio.sleep(2)  # be gentle with the free API
            cursor = chunk_end
        market = {datetime.fromtimestamp(int(h) * 3600, tz=UTC): p for h, p in cache.items()}
        await self._cache_store.async_save({**cache, "zone": zone})
        return market, missing_chunks

    # ---------------------------------------------------------------- derived
    def payback_years(self) -> float | None:
        """Years left until the investment is earned back, at the pace so far."""
        investment = self.investment
        total = self.period("total")
        since = dt_util.parse_datetime(self.since_total() or "") if total else None
        if not investment or not total or not since:
            return None
        days = max(1.0, (dt_util.utcnow() - since).total_seconds() / 86400)
        if days < 30 or total["total"] <= 0:
            return None
        per_year = total["total"] / days * 365
        return round(max(0.0, (investment - total["total"]) / per_year), 1)

    def price_now(self) -> tuple[float | None, float | None, float | None]:
        """(market, import, export) EUR/kWh now; market only with a dynamic contract."""
        prices = self.prices_at(dt_util.utcnow())
        if prices is None:
            return None, None, None
        return prices[0], round(prices[1], 4), round(prices[2], 4)

    def _slots(self) -> list[tuple[datetime, float, float]]:
        """(start, import, export) of every price slot from today on."""
        since = dt_util.as_utc(dt_util.start_of_local_day())
        t = self.tariff
        if t.source == SOURCE_DYNAMIC:
            out = []
            for start, market in self.points:
                pair = t.pair(market, start) if start >= since else None
                if pair:
                    out.append((start, pair[0], pair[1]))
            return out
        # A fixed tariff or a sensor: the same price all day (or peak/off-peak).
        out = []
        for hour in range(48):
            start = since + timedelta(hours=hour)
            prices = self.prices_at(start)
            if prices:
                out.append((start, prices[1], prices[2]))
        return out

    def hourly_prices(self) -> list[list[Any]]:
        """[[start ISO, import EUR/kWh], ...] for today and tomorrow (for the card)."""
        return [[start.isoformat(), round(price, 4)] for start, price, _ in self._slots()]

    def price_average_today(self) -> float | None:
        """Average consumer price of today, EUR/kWh."""
        start = dt_util.as_utc(dt_util.start_of_local_day())
        prices = [p for s, p, _ in self._slots() if start <= s < start + timedelta(days=1)]
        return round(sum(prices) / len(prices), 4) if prices else None

    # ----------------------------------------------------------- investment
    def recovered_pct(self) -> float | None:
        """Share of the investment the panels have earned back so far."""
        total = self.period("total")
        if not self.investment or not total:
            return None
        return round(total["total"] / self.investment * 100, 1)

    def remaining(self) -> float | None:
        """EUR still to earn back."""
        total = self.period("total")
        if not self.investment or not total:
            return None
        return round(max(0.0, self.investment - total["total"]), 2)

    def payback_date(self) -> Any:
        """The day the investment is earned back, at the pace so far."""
        years = self.payback_years()
        if years is None:
            return None
        return (dt_util.now() + timedelta(days=years * 365.25)).date()

    # ------------------------------------------------------------- forecast
    def forecast_value(self, offset: int) -> dict[str, Any] | None:
        """What the forecast production of a day (0 = today) is worth.

        Every forecast hour at the day-ahead price of that hour: the part
        usually used at home at the consumer price, the rest at the export
        price. None while the prices of that day are not published yet.
        """
        forecast = getattr(self.coordinator, "forecast", None)
        hourly = forecast.data.hourly if forecast is not None and forecast.data else None
        slots: dict[int, list[tuple[float, float]]] = {}
        for moment, price, export_price in self._slots():
            slots.setdefault(int(moment.timestamp()) // 3600, []).append((price, export_price))
        if not hourly or not slots:
            return None
        start = dt_util.as_utc(dt_util.start_of_local_day(dt_util.now() + timedelta(days=offset)))
        end = start + timedelta(days=1)
        share = self._history()["self_share"]
        if share is None:
            share = 1.0
        if self.coordinator.data is None or self.coordinator.data.grid_export_lifetime is None:
            share = 1.0
        total = kwh = 0.0
        rows: list[list[Any]] = []
        for hour_end, wh in sorted(hourly.items()):
            if not start < hour_end <= end or not wh or wh <= 0:
                continue
            begin = hour_end - timedelta(hours=1)
            prices = slots.get(int(begin.timestamp()) // 3600)
            if not prices:
                return None
            per_kwh = sum(share * p + (1 - share) * x for p, x in prices) / len(prices)
            value = wh / 1000 * per_kwh
            total += value
            kwh += wh / 1000
            rows.append([begin.isoformat(), round(wh / 1000, 3), round(value, 3)])
        if not rows:
            return None
        return {"value": round(total, 2), "kwh": round(kwh, 2), "hourly": rows, "self_share": round(share, 2)}
