"""Tests for Budget Thuis gas readings."""

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from aiobudgetthuis import BudgetThuisConnectionError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.budget_thuis.const import DOMAIN
from custom_components.budget_thuis.gas import GasBudgetThuisClient

from .conftest import TEST_ENTRY_ID

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant_custom_component.common import MockConfigEntry

TZ = ZoneInfo("Europe/Amsterdam")
NOW = datetime(2026, 2, 2, 12, 0, tzinfo=TZ)


def _row(
    day: str, usage: float, cost: float | None, *, estimated: bool = False
) -> dict:
    row = {
        "periodFrom": f"{day}T00:00:00+01:00",
        "usageGasConsumption": {"rawUsage": usage, "isInterpolated": estimated},
    }
    if cost is not None:
        row["costsGasConsumption"] = {"totalRawCosts": {"amountGross": cost}}
    return row


async def test_gas_summary_uses_completed_days_and_separate_gas_cost() -> None:
    client = GasBudgetThuisClient(MagicMock())
    payload = {
        "overviewPeriods": [
            {
                "usageCostsPerPeriod": [
                    _row("2026-02-02", 99, 99),
                    _row("2026-01-31", 2.5, 3.75),
                    _row("2026-02-01", 1.25, 1.88, estimated=True),
                    {"periodFrom": "2026-02-03T00:00:00+01:00"},
                ]
            }
        ]
    }
    with patch.object(client, "_get_json", new_callable=AsyncMock) as fetch:
        fetch.return_value = payload
        summary = await client.gas_summary(
            "fake-token", "fake-contract", datetime(2026, 1, 29, tzinfo=TZ), NOW
        )

    assert summary is not None
    assert summary.latest.date == date(2026, 2, 1)
    assert summary.latest.usage == 1.25
    assert summary.latest.cost == 1.88
    assert summary.latest.estimated is True
    assert summary.month_usage == 1.25
    assert summary.month_cost == 1.88
    assert summary.month_days == 1
    assert fetch.await_args.args[3]["PeriodDuration"] == "Day"


async def test_missing_cost_is_not_reported_as_zero() -> None:
    client = GasBudgetThuisClient(MagicMock())
    with patch.object(client, "_get_json", new_callable=AsyncMock) as fetch:
        fetch.return_value = {
            "overviewPeriods": [
                {"usageCostsPerPeriod": [_row("2026-02-01", 1.0, None)]}
            ]
        }
        summary = await client.gas_summary(
            "fake-token", "fake-contract", datetime(2026, 1, 29, tzinfo=TZ), NOW
        )
    assert summary is not None
    assert summary.month_usage == 1.0
    assert summary.latest.cost is None
    assert summary.month_cost is None


async def test_no_gas_and_malformed_payload() -> None:
    client = GasBudgetThuisClient(MagicMock())
    with patch.object(client, "_get_json", new_callable=AsyncMock) as fetch:
        fetch.return_value = {"overviewPeriods": [{"usageCostsPerPeriod": []}]}
        assert (
            await client.gas_summary(
                "fake-token", "fake-contract", datetime(2026, 1, 29, tzinfo=TZ), NOW
            )
            is None
        )
        fetch.return_value = {"overviewPeriods": "invalid"}
        with pytest.raises(BudgetThuisConnectionError, match="malformed periods"):
            await client.gas_summary(
                "fake-token", "fake-contract", datetime(2026, 1, 29, tzinfo=TZ), NOW
            )


async def test_rollover_does_not_assign_previous_month_to_new_month() -> None:
    client = GasBudgetThuisClient(MagicMock())
    with patch.object(client, "_get_json", new_callable=AsyncMock) as fetch:
        fetch.return_value = {
            "overviewPeriods": [
                {"usageCostsPerPeriod": [_row("2026-01-31", 2.5, 3.75)]}
            ]
        }
        summary = await client.gas_summary(
            "fake-token",
            "fake-contract",
            datetime(2026, 1, 29, tzinfo=TZ),
            datetime(2026, 2, 1, 12, 0, tzinfo=TZ),
        )
    assert summary is not None
    assert summary.latest.date == date(2026, 1, 31)
    assert summary.month_usage is None
    assert summary.month_cost is None


@pytest.mark.freeze_time("2026-02-02 11:00:00+00:00")
async def test_gas_sensors_expose_values_and_dates(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    client = GasBudgetThuisClient(MagicMock())
    with patch.object(client, "_get_json", new_callable=AsyncMock) as fetch:
        fetch.return_value = {
            "overviewPeriods": [
                {"usageCostsPerPeriod": [_row("2026-02-01", 1.25, 1.88)]}
            ]
        }
        mock_client.gas_summary.return_value = await client.gas_summary(
            "fake-token", "fake-contract", datetime(2026, 1, 29, tzinfo=TZ), NOW
        )
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED
    registry = er.async_get(hass)

    def state(key: str):
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{TEST_ENTRY_ID}_{key}"
        )
        assert entity_id is not None
        return hass.states.get(entity_id)

    latest = state("gas_usage_latest")
    assert latest.state == "1.25"
    assert latest.attributes["reading_date"] == "2026-02-01"
    assert latest.attributes["estimated"] is False
    month = state("gas_usage_month")
    assert month.state == "1.25"
    assert month.attributes["unit_of_measurement"] == "m³"
    assert month.attributes["last_reset"] == "2026-02-01T00:00:00+01:00"
    assert month.attributes["unreported_days"] == 0
    assert state("gas_cost_month").state == "1.88"


async def test_gas_outage_does_not_disable_electricity(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, mock_client: MagicMock
) -> None:
    mock_client.gas_summary.side_effect = BudgetThuisConnectionError("gas unavailable")
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.LOADED
    registry = er.async_get(hass)
    gas_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{TEST_ENTRY_ID}_gas_usage_month"
    )
    electricity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{TEST_ENTRY_ID}_consumption_month"
    )
    assert gas_id is not None
    assert electricity_id is not None
    assert hass.states.get(gas_id).state == "unavailable"
    assert hass.states.get(electricity_id).state not in {"unavailable", "unknown"}
