"""Четыре проверки курсов ЦБ из ДЗ-4 на подставных ответах, без сети.

Сайт ЦБ работает, поэтому сбой изображаем сами: вместо requests.get
в fetch_rate передаётся функция-двойник, которая отвечает как нам нужно
и считает запросы по датам.
"""

from datetime import date, timedelta

import pytest
import requests

from prime import rates as cbr
from prime import weekly

CURRENCY = "JPY"
DAYS, _ = weekly.variant_week(48)  # 24-30 мая 2025
BAD_DAY = DAYS[2]  # выбранный день недели


def cbr_xml(rate_date: date, unit_rate: str = "0,0580") -> bytes:
    """Ответ ЦБ в его настоящем виде: windows-1251, запятая в числах."""
    text = (
        '<?xml version="1.0" encoding="windows-1251"?>'
        f'<ValCurs Date="{rate_date.strftime("%d.%m.%Y")}" name="Foreign Currency Market">'
        '<Valute ID="R01820"><NumCode>392</NumCode><CharCode>JPY</CharCode><Nominal>100</Nominal>'
        f"<Name>Японских иен</Name><Value>5,8000</Value><VunitRate>{unit_rate}</VunitRate></Valute>"
        "</ValCurs>"
    )
    return text.encode("windows-1251")


class FakeResponse:
    def __init__(self, status_code=200, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}


class FakeCbr:
    """Двойник сайта ЦБ: на каждую дату отвечает заданным кодом и считает обращения."""

    def __init__(self, fail_code=None):
        self.fail_code = fail_code  # какой код отдавать для BAD_DAY (None: всё хорошо)
        self.calls = {}  # дата -> число запросов

    def __call__(self, url, params=None, headers=None, timeout=None):
        day = date(*reversed([int(p) for p in params["date_req"].split("/")]))
        self.calls[day] = self.calls.get(day, 0) + 1
        if day == BAD_DAY and self.fail_code:
            return FakeResponse(self.fail_code)
        # В выходные действует курс пятницы: Date в ответе раньше дня запроса.
        rate_date = day - timedelta(days=max(0, day.weekday() - 4))
        return FakeResponse(200, cbr_xml(rate_date))

    def total(self):
        return sum(self.calls.values())


def fetcher(fake):
    return lambda day, currency: cbr.fetch_rate(day, currency, http_get=fake, sleep=lambda seconds: None)


@pytest.fixture
def store(tmp_path):
    s = cbr.RateStore(tmp_path / "rates.sqlite")
    yield s
    s.close()


def test_1_empty_base_and_503(store):
    """Пустая база, за выбранный день ответ 503: после повторов один пропуск, шесть курсов есть."""
    fake = FakeCbr(fail_code=503)
    rates, failures = cbr.load_rates(DAYS, CURRENCY, store, fetch=fetcher(fake))

    assert list(failures) == [BAD_DAY]
    assert "503" in failures[BAD_DAY]
    assert fake.calls[BAD_DAY] == 3  # три попытки, включая первую
    assert all(fake.calls[d] == 1 for d in DAYS if d != BAD_DAY)
    assert len(rates) == 6 and store.count() == 6

    # Рублёвая выручка при этом в отчёте за все семь дней, у BAD_DAY пустая валютная сумма и причина.
    stats = {d: weekly.DayStats(d, 10, 8, 100_000) for d in DAYS}
    rows = weekly.build_rows(DAYS, stats, CURRENCY, rates, failures)
    assert len(rows) == 7 and all(r["revenue_kopecks"] == 100_000 for r in rows)
    bad = next(r for r in rows if r["day"] == BAD_DAY.isoformat())
    assert bad["revenue_fx"] == "" and "503" in bad["note"]


def test_2_normal_answer_requests_only_missing_day(store):
    """Та же база, ЦБ ответил нормально: запрошен только пропущенный день, появилась валютная сумма."""
    cbr.load_rates(DAYS, CURRENCY, store, fetch=fetcher(FakeCbr(fail_code=503)))

    fake = FakeCbr()
    rates, failures = cbr.load_rates(DAYS, CURRENCY, store, fetch=fetcher(fake))

    assert failures == {}
    assert fake.calls == {BAD_DAY: 1}
    assert len(rates) == 7 and store.count() == 7
    rows = weekly.build_rows(DAYS, {d: weekly.DayStats(d, 1, 1, 580_000) for d in DAYS}, CURRENCY, rates, failures)
    assert next(r for r in rows if r["day"] == BAD_DAY.isoformat())["revenue_fx"] == "100000.00"


def test_3_second_run_makes_no_requests(store):
    """Повторный запуск: ноль запросов, записей столько же, отчёт прежний."""
    first_fake = FakeCbr()
    first, _ = cbr.load_rates(DAYS, CURRENCY, store, fetch=fetcher(first_fake))
    before = store.count()

    fake = FakeCbr()
    second, failures = cbr.load_rates(DAYS, CURRENCY, store, fetch=fetcher(fake))

    assert fake.total() == 0 and failures == {}
    assert store.count() == before == 7
    assert second == first


def test_4_403_one_request(store):
    """Новая база, 403 за выбранный день: один запрос за этот день, рубли остаются."""
    fake = FakeCbr(fail_code=403)
    rates, failures = cbr.load_rates(DAYS, CURRENCY, store, fetch=fetcher(fake))

    assert fake.calls[BAD_DAY] == 1  # повтор при 403 не нужен
    assert list(failures) == [BAD_DAY] and "403" in failures[BAD_DAY]
    assert len(rates) == 6


def test_sunday_keeps_both_dates(store):
    """В воскресенье в базе лежат день запроса и дата курса из ответа (суббота или пятница)."""
    sunday = next(d for d in DAYS if d.weekday() == 6)
    cbr.load_rates([sunday], CURRENCY, store, fetch=fetcher(FakeCbr()))
    saved = store.get(sunday, CURRENCY)
    assert saved.request_day == sunday and saved.rate_date < sunday


def test_timeout_is_retried_then_gives_up():
    def always_timeout(*args, **kwargs):
        raise requests.Timeout()

    pauses = []
    with pytest.raises(cbr.RateUnavailable) as error:
        cbr.fetch_rate(DAYS[0], CURRENCY, http_get=always_timeout, sleep=pauses.append)
    assert pauses == [1, 2]  # между тремя попытками две паузы
    assert "3 попыток" in error.value.reason


def test_value_over_nominal_when_unit_rate_missing():
    xml = (
        '<?xml version="1.0" encoding="windows-1251"?><ValCurs Date="23.05.2025" name="x">'
        "<Valute><CharCode>JPY</CharCode><Nominal>100</Nominal><Value>5,8000</Value></Valute></ValCurs>"
    ).encode("windows-1251")
    rate = cbr.parse_rate(xml, date(2025, 5, 24), "JPY")
    assert rate.rub_per_unit == pytest.approx(0.058)
    assert rate.rate_date == date(2025, 5, 23)


def test_week_variant_48():
    days, currency = weekly.variant_week(48)
    assert days[0] == date(2025, 5, 24) and days[-1] == date(2025, 5, 30) and currency == "JPY"
    assert weekly.variant_week(3)[0][0] == date(2025, 4, 9) and weekly.variant_week(3)[1] == "JPY"


def test_compare_stops_on_first_difference():
    base = {d: weekly.DayStats(d, 5, 4, 1000) for d in DAYS}
    other = dict(base)
    other[DAYS[3]] = weekly.DayStats(DAYS[3], 5, 4, 1001)
    with pytest.raises(weekly.Mismatch) as error:
        weekly.compare(DAYS, base, other)
    assert str(DAYS[3]) in str(error.value) and "revenue_kopecks" in str(error.value)
    weekly.compare(DAYS, base, dict(base))  # одинаковые данные ошибки не дают


def test_headers_are_latin1_safe():
    """Заголовки HTTP кодируются в latin-1: русская буква в User-Agent роняет запрос."""
    for name, value in cbr.HEADERS.items():
        name.encode("latin-1")
        value.encode("latin-1")
