"""Недельный отчёт по платежам: расчёт в PostgreSQL и ClickHouse, сверка, курсы ЦБ."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

FIRST_VARIANT_DAY = date(2025, 4, 7)
CURRENCIES = ("USD", "CNY", "JPY")


@dataclass(frozen=True)
class DayStats:
    day: date
    attempts: int
    successful: int
    revenue_kopecks: int


class Mismatch(Exception):
    """Две базы разошлись по одной из дат."""


def variant_week(variant: int) -> tuple[list[date], str]:
    """Семь дней недели варианта и валюта (так же, как в запросе из задания)."""
    first = FIRST_VARIANT_DAY + timedelta(days=variant - 1)
    days = [first + timedelta(days=i) for i in range(7)]
    return days, CURRENCIES[(variant - 1) % 3]


def week_bounds(days: list[date]) -> tuple[datetime, datetime]:
    """Полночь первого дня по UTC включительно и полночь после последнего исключительно."""
    start = datetime(days[0].year, days[0].month, days[0].day, tzinfo=timezone.utc)
    return start, start + timedelta(days=len(days))


SQL_POSTGRES = """
    select (paid_at at time zone 'UTC')::date as day,
           count(*) as attempts,
           count(*) filter (where status = 'success') as successful,
           coalesce(round(sum(amount) filter (where status = 'success') * 100), 0)::bigint
               as revenue_kopecks
    from prime.payments
    where paid_at >= :start and paid_at < :end
    group by 1
    order by 1
"""

SQL_CLICKHOUSE = """
    select toDate(paid_at, 'UTC') as day,
           count() as attempts,
           countIf(status = 'success') as successful,
           toInt64(round(sumIf(amount, status = 'success') * 100)) as revenue_kopecks
    from prime.payments
    where paid_at >= toDateTime64({start:String}, 3, 'UTC')
      and paid_at < toDateTime64({end:String}, 3, 'UTC')
    group by day
    order by day
"""


def _fill(days: list[date], rows) -> dict[date, DayStats]:
    """Раскладываем строки базы по дням. День без платежей получает нули."""
    found = {row[0]: DayStats(row[0], int(row[1]), int(row[2]), int(row[3])) for row in rows}
    return {day: found.get(day, DayStats(day, 0, 0, 0)) for day in days}


def query_postgres(engine, days: list[date]) -> dict[date, DayStats]:
    from sqlalchemy import text

    start, end = week_bounds(days)
    with engine.connect() as connection:
        rows = connection.execute(text(SQL_POSTGRES), {"start": start, "end": end}).fetchall()
    return _fill(days, rows)


def query_clickhouse(client, days: list[date]) -> dict[date, DayStats]:
    start, end = week_bounds(days)
    parameters = {"start": start.strftime("%Y-%m-%d %H:%M:%S"), "end": end.strftime("%Y-%m-%d %H:%M:%S")}
    rows = client.query(SQL_CLICKHOUSE, parameters=parameters).result_rows
    return _fill(days, rows)


def compare(days: list[date], postgres: dict[date, DayStats], clickhouse: dict[date, DayStats]) -> None:
    """Сверить три показателя по каждой дате. При расхождении остановиться."""
    for day in days:
        for field in ("attempts", "successful", "revenue_kopecks"):
            left, right = getattr(postgres[day], field), getattr(clickhouse[day], field)
            if left != right:
                raise Mismatch(f"{day}: {field}: PostgreSQL {left}, ClickHouse {right}")


def build_rows(days: list[date], stats: dict[date, DayStats], currency: str, rates, failures) -> list[dict]:
    """Строки отчёта. Рублёвые показатели есть всегда, валютная сумма только при наличии курса."""
    rows = []
    for day in days:
        stat = stats[day]
        row = {
            "day": day.isoformat(),
            "attempts": stat.attempts,
            "successful": stat.successful,
            "revenue_kopecks": stat.revenue_kopecks,
            "currency": currency,
            "rate_date": "",
            "rub_per_unit": "",
            "revenue_fx": "",
            "note": "",
        }
        rate = rates.get(day)
        if rate is not None:
            row["rate_date"] = rate.rate_date.isoformat()
            row["rub_per_unit"] = f"{rate.rub_per_unit:.6f}".rstrip("0").rstrip(".")
            row["revenue_fx"] = f"{stat.revenue_kopecks / 100 / rate.rub_per_unit:.2f}"
            if rate.rate_date != day:
                row["note"] = "курс действует с более ранней даты"
        else:
            row["note"] = f"курс не получен: {failures.get(day, 'неизвестно')}"
        rows.append(row)
    return rows


COLUMNS = ["day", "attempts", "successful", "revenue_kopecks", "currency", "rate_date", "rub_per_unit", "revenue_fx", "note"]


def format_table(rows: list[dict]) -> str:
    widths = {c: max(len(c), *(len(str(r[c])) for r in rows)) for c in COLUMNS}
    line = "  ".join(c.ljust(widths[c]) for c in COLUMNS)
    body = ["  ".join(str(r[c]).ljust(widths[c]) for c in COLUMNS) for r in rows]
    return "\n".join([line, *body])
