"""Tests for the earnings in euro."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from homeassistant.util import dt as dt_util

from custom_components.enphase_envoy_local import earnings as earn
from custom_components.enphase_envoy_local.earnings import FIELDS, Earnings, Tariff

NL = Tariff(zone="NL", markup=0.02, energy_tax=0.10, vat=21.0, export_mode="net_metering", export_fee=0.0)
DYNAMIC = Tariff(zone="NL", markup=0.02, energy_tax=0.10, vat=21.0, export_mode="dynamic", export_fee=0.01)


def test_value_splits_self_use_export_and_import():
    value = NL.value(0.08, 1000, 400, 500)
    price = (0.08 + 0.02 + 0.10) * 1.21
    assert value["savings"] == pytest.approx(0.6 * price)
    assert value["export"] == pytest.approx(0.4 * price)
    assert value["import_cost"] == pytest.approx(0.5 * price)
    assert value["export_wh"] == 400
    assert value["negative"] == 0
    assert set(value) == set(FIELDS)


def test_value_without_export_meter_is_all_self_use():
    value = NL.value(0.08, 1000, None)
    assert value["savings"] == pytest.approx((0.08 + 0.12) * 1.21)
    assert value["export"] == 0


def test_export_at_a_negative_price_costs_money():
    value = DYNAMIC.value(-0.05, 1000, 1000)
    assert value["export"] == pytest.approx(-0.06)
    assert value["negative"] == pytest.approx(0.06)
    assert value["savings"] == 0


def _earnings(hass, tariff=NL, investment=None, forecast=None, data=None):
    options = {
        earn.CONF_ZONE: tariff.zone, earn.CONF_MARKUP: tariff.markup, earn.CONF_ENERGY_TAX: tariff.energy_tax,
        earn.CONF_VAT: tariff.vat, earn.CONF_EXPORT_MODE: tariff.export_mode, earn.CONF_EXPORT_FEE: tariff.export_fee,
    }
    if investment:
        options[earn.CONF_INVESTMENT] = investment
    coordinator = SimpleNamespace(
        config_entry=SimpleNamespace(entry_id="abc", options=options), forecast=forecast, data=data
    )
    return Earnings(hass, coordinator)


async def test_periods_history_and_records(hass):
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    with patch.object(dt_util, "utcnow", return_value=now), patch.object(dt_util, "now", return_value=dt_util.as_local(now)):
        e = _earnings(hass, investment=1000)
        for days_ago, wh in ((400, 30000), (45, 5000), (20, 9000), (1, 4000), (0, 2000)):
            e._add(now - timedelta(days=days_ago), NL.value(0.08, wh, wh / 2, 1000))
        price = 0.2 * 1.21
        assert e.period("day")["total"] == pytest.approx(2 * price, abs=0.01)
        assert e.period("yesterday")["total"] == pytest.approx(4 * price, abs=0.01)
        assert e.period("last_month")["total"] == pytest.approx(9 * price, abs=0.01)
        assert e.period("last_year")["total"] == pytest.approx(30 * price, abs=0.01)
        assert e.period("total")["total"] == pytest.approx(50 * price, abs=0.01)
        # Import minus export: 1 kWh bought, 1 kWh sold today.
        assert e.period("day")["net_cost"] == pytest.approx(0.0, abs=0.01)
        assert e.best_day() == (pytest.approx(30 * price, abs=0.01), "2025-11-05")
        months = {m[0]: m for m in e.months()}
        assert months["2026-12"][1] + months["2026-12"][2] == pytest.approx(6 * price, abs=0.02)
        assert months["2026-11"][3] == 9.0
        assert e.recent_days()[-1][0] == "2026-12-10"
        assert e.recovered_pct() == pytest.approx(50 * price / 10, abs=0.1)
        assert e.remaining() == pytest.approx(1000 - 50 * price, abs=0.01)
        assert e.payback_date() > now.date()
        snapshot = e._snapshot()
        assert len(snapshot["days"]) == 5 and "market_cache" not in snapshot


async def test_forecast_value_needs_the_prices_of_that_day(hass):
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    now = datetime(2026, 6, 10, 8, 0, tzinfo=UTC)
    with patch.object(dt_util, "utcnow", return_value=now):
        start = dt_util.as_utc(dt_util.start_of_local_day())
        hourly = {start + timedelta(hours=h): 1000.0 for h in range(8, 20)}  # 12 kWh today
        hourly |= {start + timedelta(days=1, hours=h): 500.0 for h in range(8, 20)}
        forecast = SimpleNamespace(data=SimpleNamespace(hourly=hourly))
        data = SimpleNamespace(grid_export_lifetime=None)
        e = _earnings(hass, forecast=forecast, data=data)
        e.points = [(start + timedelta(minutes=15 * q), 0.08) for q in range(96)]
        today = e.forecast_value(0)
        assert today["kwh"] == 12.0
        assert today["value"] == pytest.approx(12 * 0.2 * 1.21, abs=0.01)
        assert len(today["hourly"]) == 12
        assert e.forecast_value(1) is None  # tomorrow's prices are not there yet
        assert e.price_average_today() == pytest.approx(0.242)


async def test_fixed_tariff_with_off_peak(hass):
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    tariff = Tariff(
        zone="NL", markup=0, energy_tax=0, vat=0, export_mode="dynamic", export_fee=0.01,
        source="fixed", fixed_price=0.30, fixed_price_low=0.22, export_price_fixed=0.07,
    )
    monday_noon = datetime(2026, 12, 7, 11, 0, tzinfo=UTC)
    monday_night = datetime(2026, 12, 7, 23, 30, tzinfo=UTC)
    saturday = datetime(2026, 12, 12, 11, 0, tzinfo=UTC)
    assert tariff.pair(None, monday_noon) == (0.30, pytest.approx(0.06))
    assert tariff.pair(None, monday_night)[0] == 0.22
    assert tariff.pair(None, saturday)[0] == 0.22
    tariff.export_mode = "net_metering"
    assert tariff.pair(None, monday_noon) == (0.30, pytest.approx(0.29))


async def test_price_sensor_of_the_supplier(hass):
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    e = _earnings(hass)
    e.coordinator.config_entry.options.update(
        {earn.CONF_PRICE_SOURCE: "entity", earn.CONF_PRICE_ENTITY: "sensor.supplier_price", earn.CONF_EXPORT_MODE: "dynamic",
         earn.CONF_EXPORT_PRICE: 0.05}
    )
    assert e.prices_at(dt_util.utcnow()) is None  # no value yet
    hass.states.async_set("sensor.supplier_price", "28.5", {"unit_of_measurement": "ct/kWh"})
    hass.states.async_set("sensor.gas_price", "1.2", {"unit_of_measurement": "EUR/m³"})
    market, price, export = e.prices_at(dt_util.utcnow())
    assert market is None and price == pytest.approx(0.285) and export == pytest.approx(0.05)
    assert e.price_now()[1] == 0.285
    assert len(e.hourly_prices()) == 48
    assert earn.suggest_price_entity(hass) == "sensor.supplier_price"
    assert earn.unit_factor("EUR/MWh") == 0.001


async def test_options_flow_asks_what_belongs_to_the_contract(hass, mock_client, token):
    from custom_components.enphase_envoy_local.const import DOMAIN

    from .test_sensor import _entry

    entry = _entry(token)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry_ids = {s.entity_id for s in hass.states.async_all("sensor")}
    assert any(i.endswith("opbrengst_totaal") or i.endswith("earnings_total") for i in registry_ids)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "earnings"})
    assert result["step_id"] == "earnings"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {earn.CONF_EARNINGS: True, earn.CONF_PRICE_SOURCE: "fixed"},
    )
    assert result["step_id"] == "earnings_fixed"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {earn.CONF_FIXED_PRICE: 0.31, earn.CONF_EXPORT_PRICE: 0.0}
    )
    assert result["step_id"] == "earnings_common"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {earn.CONF_EXPORT_MODE: "net_metering", earn.CONF_EXPORT_FEE: 0.0, earn.CONF_INVESTMENT: 9000},
    )
    assert result["type"] == "create_entry"
    assert entry.options[earn.CONF_PRICE_SOURCE] == "fixed"
    assert entry.options[earn.CONF_FIXED_PRICE] == 0.31
    await hass.async_block_till_done()
    assert DOMAIN in hass.config.components
    # With an investment the payback sensors are there, and the price is the fixed one.
    prices = [s for s in hass.states.async_all("sensor") if s.attributes.get("unit_of_measurement") == "EUR/kWh"]
    assert any(s.state == "0.31" for s in prices)


def test_parse_earlier_years():
    rows = earn.parse_earlier("2020: 3900 kWh, 520 euro\n2021; 4.100,5 ; 610,25\n2022: 3800\nonzin\n")
    assert rows == [(2020, 3900.0, 520.0), (2021, 4100.5, 610.25), (2022, 3800.0, None)]


def test_years_before_the_data_come_from_enlighten():
    from types import SimpleNamespace

    e = earn.Earnings.__new__(earn.Earnings)
    # 10 days from 2022-12-27, then Home Assistant data starts on 2023-01-02
    e.coordinator = SimpleNamespace(
        layout={"lifetime_energy": {"start_date": "2022-12-27", "production": [1000] * 10}},
        config_entry=SimpleNamespace(options={}),
    )
    e.data = {"total": {"since": "2023-01-02T10:00:00+00:00", "wh": 0, "savings": 0, "export": 0}}
    assert e._enlighten_years() == {2022: 5.0, 2023: 1.0}
    rows = e.earlier()
    assert rows[0][0] == 2022 and rows[0][3] == 5.0 and rows[0][4] is True
    e.coordinator.config_entry.options = {earn.CONF_EARLIER: "2022: 7000 kWh, 900 euro"}
    assert e.earlier()[0] == [2022, 900.0, 0.0, 7000.0, False]


async def test_options_flow_enlighten_login_leaves_prices_alone(hass, mock_client, token):
    from unittest.mock import patch

    from custom_components.enphase_envoy_local import config_flow as cf

    from .test_sensor import _entry

    entry = _entry(token)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.config_entries.async_update_entry(entry, options={**entry.options, earn.CONF_PRICE_SOURCE: "entity", earn.CONF_PRICE_ENTITY: "sensor.x"})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "enlighten" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "enlighten"})
    assert result["step_id"] == "enlighten"
    with patch.object(cf, "_validate_auth", return_value=({"username": "me@example.com", "password": "pw"}, {})), patch.object(
        hass.config_entries, "async_schedule_reload"
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"username": "me@example.com", "password": "pw"}
        )
    assert result["type"] == "create_entry"
    assert entry.options[earn.CONF_PRICE_SOURCE] == "entity"
    assert entry.options[earn.CONF_PRICE_ENTITY] == "sensor.x"
    assert entry.data["username"] == "me@example.com"
