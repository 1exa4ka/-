"""Команды ДЗ-4.

    uv run python -m prime.hw4 report --variant 48     # недельный отчёт
    uv run python -m prime.hw4 bench  --variant 48     # PostgreSQL против ClickHouse
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from prime import rates as cbr
from prime import weekly

log = logging.getLogger("prime.hw4")


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # urllib3 на уровне DEBUG пишет адреса запросов, лишнее в журнале нам ни к чему.
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def peak_mib() -> float:
    """Пик резидентной памяти текущего процесса за всё время его работы, МиБ."""
    if sys.platform == "win32":
        import psutil

        return psutil.Process().memory_info().peak_wset / 2**20

    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 2**10)


def resolve_variant(value: int | None) -> int:
    """Номер варианта: из параметра, иначе из учебной базы под вашим логином."""
    if value is not None:
        return value
    from sqlalchemy import text

    from prime.stores import postgres_engine

    with postgres_engine().connect() as connection:
        row = connection.execute(text("select variant from prime.hw3_variants where login = current_user")).one()
    return int(row[0])


def log_failure(where: str, error: Exception) -> None:
    """Время и ошибка без пароля: только класс исключения и начало текста."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    log.error("сбой %s в %s: %s: %s", where, now, type(error).__name__, str(error)[:200])


# ---------------------------------------------------------------- report

def cmd_report(args) -> int:
    from prime.stores import clickhouse_client, postgres_engine

    variant = resolve_variant(args.variant)
    days, currency = weekly.variant_week(variant)
    log.info("вариант %d: %s .. %s, валюта %s", variant, days[0], days[-1], currency)

    try:
        postgres = weekly.query_postgres(postgres_engine(), days)
        if args.only != "postgres":
            clickhouse = weekly.query_clickhouse(clickhouse_client(), days)
    except Exception as error:  # noqa: BLE001 - нужен журнал сбоя, а не трассировка с адресами
        log_failure("запроса к базе", error)
        return 1

    if args.only == "both":
        try:
            weekly.compare(days, postgres, clickhouse)
        except weekly.Mismatch as error:
            log.error("базы разошлись, сравнение остановлено: %s", error)
            return 2
        log.info("PostgreSQL и ClickHouse совпали по всем семи дням")

    store = cbr.RateStore(args.rates_db)
    try:
        rates, failures = cbr.load_rates(days, currency, store)
        log.info("курсов в базе: %d", store.count())
    finally:
        store.close()

    rows = weekly.build_rows(days, postgres, currency, rates, failures)
    print(weekly.format_table(rows))

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"week_variant{variant}.csv"
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=weekly.COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    log.info("отчёт записан: %s", path)
    return 0


# ----------------------------------------------------------------- bench

def cmd_bench_one(args) -> int:
    """Один процесс — одна база. Печатает одну строку JSON с замерами."""
    from prime.stores import clickhouse_client, postgres_engine

    days, _ = weekly.variant_week(resolve_variant(args.variant))
    start, end = weekly.week_bounds(days)

    if args.db == "postgres":
        from sqlalchemy import text

        connection = postgres_engine().connect()
        query = text(weekly.SQL_POSTGRES)
        params = {"start": start, "end": end}

        def run():
            return connection.execute(query, params).fetchall()
    else:
        client = clickhouse_client()
        parameters = {"start": start.strftime("%Y-%m-%d %H:%M:%S"), "end": end.strftime("%Y-%m-%d %H:%M:%S")}

        def run():
            return client.query(weekly.SQL_CLICKHOUSE, parameters=parameters).result_rows

    run()  # прогрев: соединение уже открыто, первый запрос не считаем
    times = []
    for _ in range(args.repeats):
        began = time.perf_counter()
        rows = run()  # от отправки SQL до получения всех строк в Python
        times.append((time.perf_counter() - began) * 1000)

    print(json.dumps({
        "db": args.db,
        "rows": len(rows),
        "times_ms": [round(t, 1) for t in times],
        "median_ms": round(statistics.median(times), 1),
        "peak_mib": round(peak_mib(), 1),
    }))
    return 0


def cmd_bench(args) -> int:
    """Запускает каждую базу в отдельном процессе Python и собирает таблицу."""
    results = []
    for db in ("postgres", "clickhouse"):
        command = [sys.executable, "-m", "prime.hw4", "bench-one", "--db", db, "--repeats", str(args.repeats)]
        if args.variant is not None:
            command += ["--variant", str(args.variant)]
        done = subprocess.run(command, capture_output=True, text=True)
        if done.returncode != 0:
            log.error("замер %s не удался, код %d", db, done.returncode)
            sys.stderr.write(done.stderr[-1500:])
            return 1
        results.append(json.loads(done.stdout.strip().splitlines()[-1]))

    names = {"postgres": "PostgreSQL", "clickhouse": "ClickHouse"}
    lines = [
        "| Хранилище | Время каждого повтора, мс | Медиана, мс | Пик памяти клиента, МиБ |",
        "|---|---|---|---:|",
    ]
    for r in results:
        times = ", ".join(str(t) for t in r["times_ms"])
        lines.append(f"| {names[r['db']]} | {times} | {r['median_ms']} | {r['peak_mib']} |")
    table = "\n".join(lines)
    print(table)

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "bench.md").write_text(table + "\n", encoding="utf-8")
    log.info("таблица записана: %s", out / "bench.md")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="prime.hw4")
    sub = parser.add_subparsers(dest="command", required=True)

    report = sub.add_parser("report", help="недельный отчёт: платежи и курсы ЦБ")
    report.add_argument("--variant", type=int, help="номер варианта (по умолчанию из базы)")
    report.add_argument("--rates-db", default="data/rates.sqlite")
    report.add_argument("--out-dir", default="reports")
    report.add_argument("--only", choices=["both", "postgres"], default="both",
                        help="postgres: без ClickHouse и сверки, если ClickHouse недоступен")
    report.set_defaults(func=cmd_report)

    bench = sub.add_parser("bench", help="сравнение PostgreSQL и ClickHouse по времени и памяти")
    bench.add_argument("--variant", type=int)
    bench.add_argument("--repeats", type=int, default=5)
    bench.add_argument("--out-dir", default="reports")
    bench.set_defaults(func=cmd_bench)

    one = sub.add_parser("bench-one", help="служебная: замер одной базы в этом процессе")
    one.add_argument("--db", choices=["postgres", "clickhouse"], required=True)
    one.add_argument("--variant", type=int)
    one.add_argument("--repeats", type=int, default=5)
    one.set_defaults(func=cmd_bench_one)

    args = parser.parse_args(argv)
    setup_logging()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
