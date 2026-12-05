"""Курсы Банка России: загрузка с повторами и локальный кэш в SQLite.

Один день и одна валюта — одна запись. Ключ записи: день запроса
и валюта. Рядом хранится дата, с которой курс действует (атрибут Date
в ответе ЦБ): в воскресенье это обычно суббота.
"""

from __future__ import annotations

import logging
import sqlite3
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import requests

log = logging.getLogger(__name__)

URL = "https://www.cbr.ru/scripts/XML_daily.asp"
HEADERS = {"User-Agent": "prime-monitor/0.1 (HSE course project)"}  # заголовки HTTP только латиницей
TIMEOUT = (3, 10)  # секунд на соединение и на ответ
ATTEMPTS = 3  # на одну дату, включая первую попытку
MAX_PAUSE = 60  # потолок для Retry-After, секунд


class RateUnavailable(Exception):
    """Курс получить не удалось. В reason — причина для журнала и отчёта."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Rate:
    request_day: date  # день, о котором спрашивали
    currency: str
    rate_date: date  # с какой даты курс действует (Date из ответа ЦБ)
    rub_per_unit: float  # рублей за одну единицу валюты


def parse_rate(content: bytes, request_day: date, currency: str) -> Rate:
    """Достать курс одной валюты из XML ЦБ.

    Парсеру отдаём байты, а не текст: кодировку windows-1251 он прочитает
    из первой строки ответа.
    """
    try:
        root = ET.fromstring(content)
        rate_date = datetime.strptime(root.get("Date", ""), "%d.%m.%Y").date()
    except (ET.ParseError, ValueError) as error:
        raise RateUnavailable(f"ответ не разобран: {type(error).__name__}") from error

    for valute in root.iter("Valute"):
        if valute.findtext("CharCode") != currency:
            continue
        try:
            unit_rate = valute.findtext("VunitRate")
            if unit_rate:
                value = float(unit_rate.replace(",", "."))  # у ЦБ запятая
            else:  # то же число из Value / Nominal
                value = float(valute.findtext("Value").replace(",", ".")) / int(valute.findtext("Nominal"))
        except (AttributeError, ValueError, ZeroDivisionError) as error:
            raise RateUnavailable("курс в ответе не читается") from error
        if value <= 0:
            raise RateUnavailable("курс в ответе не положительный")
        return Rate(request_day, currency, rate_date, value)

    raise RateUnavailable(f"в ответе нет валюты {currency}")


def fetch_rate(day: date, currency: str, *, http_get=requests.get, sleep=time.sleep) -> Rate:
    """Скачать курс на день. Повторы: до ATTEMPTS попыток, пауза растёт 1, 2 с.

    Повторяем: тайм-аут, обрыв связи, 429 и 5xx. Не повторяем: 403 и другие 4xx,
    сервер отказал, и тот же запрос получит тот же отказ.
    """
    params = {"date_req": day.strftime("%d/%m/%Y")}
    reason = "нет ответа"
    for attempt in range(1, ATTEMPTS + 1):
        wait = 2 ** (attempt - 1)
        try:
            response = http_get(URL, params=params, headers=HEADERS, timeout=TIMEOUT)
        except requests.RequestException as error:
            reason = f"сеть: {type(error).__name__}"
            log.warning("ЦБ %s, попытка %d из %d: %s", day, attempt, ATTEMPTS, reason)
        else:
            code = response.status_code
            if code == 200:
                return parse_rate(response.content, day, currency)
            reason = f"код {code}"
            if code != 429 and code < 500:
                log.warning("ЦБ %s, попытка %d: %s, повтор не поможет", day, attempt, reason)
                raise RateUnavailable(reason)
            retry_after = response.headers.get("Retry-After", "")
            if retry_after.isdigit():
                wait = min(int(retry_after), MAX_PAUSE)
            log.warning("ЦБ %s, попытка %d из %d: %s", day, attempt, ATTEMPTS, reason)
        if attempt < ATTEMPTS:
            sleep(wait)
    raise RateUnavailable(f"{reason} после {ATTEMPTS} попыток")


class RateStore:
    """Локальная база курсов (SQLite). Запись — день запроса + валюта."""

    def __init__(self, path: str | Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.execute(
            """
            create table if not exists rates (
                request_day  text not null,
                currency     text not null,
                rate_date    text not null,
                rub_per_unit real not null,
                primary key (request_day, currency)
            )
            """
        )
        self.conn.commit()

    def get(self, day: date, currency: str) -> Rate | None:
        row = self.conn.execute(
            "select rate_date, rub_per_unit from rates where request_day = ? and currency = ?",
            (day.isoformat(), currency),
        ).fetchone()
        if row is None:
            return None
        return Rate(day, currency, date.fromisoformat(row[0]), row[1])

    def save(self, rate: Rate) -> None:
        # Повторная запись того же дня обновляет строку, а не добавляет вторую.
        self.conn.execute(
            """
            insert into rates (request_day, currency, rate_date, rub_per_unit)
            values (?, ?, ?, ?)
            on conflict (request_day, currency) do update
                set rate_date = excluded.rate_date, rub_per_unit = excluded.rub_per_unit
            """,
            (rate.request_day.isoformat(), rate.currency, rate.rate_date.isoformat(), rate.rub_per_unit),
        )
        self.conn.commit()

    def count(self) -> int:
        return self.conn.execute("select count(*) from rates").fetchone()[0]

    def close(self) -> None:
        self.conn.close()


def load_rates(days, currency: str, store: RateStore, *, fetch=fetch_rate):
    """Курсы на дни недели. В сеть идём только за теми днями, которых нет в базе.

    Возвращает (rates, failures): курсы по дням и причины сбоев по дням.
    Неудачный день в базу не пишем, поэтому следующий запуск спросит только его.
    """
    rates: dict[date, Rate] = {}
    failures: dict[date, str] = {}
    for day in days:
        cached = store.get(day, currency)
        if cached is not None:
            rates[day] = cached
            continue
        try:
            rate = fetch(day, currency)
        except RateUnavailable as error:
            failures[day] = error.reason
            log.error("курс %s за %s не получен: %s", currency, day, error.reason)
            continue
        store.save(rate)
        rates[day] = rate
    return rates, failures
