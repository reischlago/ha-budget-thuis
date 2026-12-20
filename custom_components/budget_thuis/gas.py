"""Gas consumption from the Budget Thuis usage endpoint."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import math
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from aiobudgetthuis import BudgetThuisClient, BudgetThuisConnectionError

_TZ = ZoneInfo("Europe/Amsterdam")


@dataclass(frozen=True, slots=True)
class GasDay:
    """A completed day with a supplier gas reading."""

    date: date
    usage: float
    cost: float | None
    estimated: bool | None


@dataclass(frozen=True, slots=True)
class GasSummary:
    """Latest completed day and reported month-to-date gas readings."""

    latest: GasDay
    month_usage: float | None
    month_cost: float | None
    month_days: int
    missing_days: int
    estimated_days: int


def _number(value: Any) -> float | None:
    """Parse an optional API amount without turning absent data into zero."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BudgetThuisConnectionError("gas usage: invalid amount")
    result = float(value)
    if not math.isfinite(result):
        raise BudgetThuisConnectionError("gas usage: invalid amount")
    return result


def _gas_summary(data: dict[str, Any], today: date) -> GasSummary | None:
    """Summarize reported days, excluding padded and incomplete current days."""
    try:
        periods = data["overviewPeriods"]
        if not isinstance(periods, list):
            raise BudgetThuisConnectionError("gas usage: malformed periods")
        readings: dict[date, GasDay] = {}
        for period in periods:
            rows = period["usageCostsPerPeriod"]
            if not isinstance(rows, list):
                raise BudgetThuisConnectionError("gas usage: malformed rows")
            for row in rows:
                gas = row.get("usageGasConsumption")
                if gas is None:
                    continue
                day = datetime.fromisoformat(row["periodFrom"]).date()
                if day >= today:
                    continue
                usage = _number(gas.get("rawUsage"))
                if usage is None:
                    continue
                cost_data = row.get("costsGasConsumption")
                cost = (
                    _number(cost_data["totalRawCosts"].get("amountGross"))
                    if cost_data is not None
                    else None
                )
                estimated = gas.get("isInterpolated")
                if estimated is not None and not isinstance(estimated, bool):
                    raise BudgetThuisConnectionError("gas usage: invalid estimate flag")
                if day in readings:
                    raise BudgetThuisConnectionError("gas usage: duplicate day")
                readings[day] = GasDay(day, usage, cost, estimated)
    except (AttributeError, KeyError, TypeError, ValueError) as err:
        raise BudgetThuisConnectionError("gas usage: malformed payload") from err

    if not readings:
        return None
    latest = readings[max(readings)]
    month_days = [
        reading
        for day, reading in readings.items()
        if day.year == today.year and day.month == today.month
    ]
    return GasSummary(
        latest=latest,
        month_usage=round(sum(day.usage for day in month_days), 3)
        if month_days
        else None,
        month_cost=round(sum(day.cost for day in month_days if day.cost is not None), 2)
        if month_days and all(day.cost is not None for day in month_days)
        else None,
        month_days=len(month_days),
        missing_days=today.day - 1 - len(month_days),
        estimated_days=sum(day.estimated is True for day in month_days),
    )


class GasBudgetThuisClient(BudgetThuisClient):
    """Extend the pinned client to retain gas fields it currently discards."""

    async def gas_summary(
        self, access_token: str, contract_id: str, period_from: datetime, now: datetime
    ) -> GasSummary | None:
        """Fetch gas readings using the client's authenticated request handling."""
        local_now = now.astimezone(_TZ)
        data = await self._get_json(
            access_token,
            f"/energy/v1/contract/{quote(contract_id, safe='')}/usagecosts/details",
            "gas usage",
            {
                "PeriodDuration": "Day",
                "PeriodFrom": period_from.astimezone(_TZ).strftime(
                    "%Y-%m-%dT%H:%M:%S.000"
                ),
                "PeriodTo": local_now.strftime("%Y-%m-%dT%H:%M:%S.000"),
            },
        )
        return _gas_summary(data, local_now.date())
