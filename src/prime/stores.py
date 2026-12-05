"""Подключения к PostgreSQL и ClickHouse. Пароли берём только из .env."""

from __future__ import annotations

import os

from dotenv import find_dotenv, load_dotenv

from prime.config import get_engine

CH_NAMES = ("CH_HOST", "CH_PORT", "CH_DATABASE", "CH_USER", "CH_PASSWORD")


def postgres_engine():
    """Движок SQLAlchemy к PostgreSQL (строка PRIME_DSN из .env)."""
    return get_engine()


def clickhouse_client():
    """Клиент ClickHouse. Порт в get_client передаём числом, TLS включён по CH_SECURE."""
    import clickhouse_connect

    load_dotenv(find_dotenv(usecwd=True))
    missing = [name for name in CH_NAMES if not os.environ.get(name)]
    if missing:
        # Печатаем только имена, значений здесь нет.
        raise RuntimeError(f"В .env не хватает настроек ClickHouse: {', '.join(missing)}")

    return clickhouse_connect.get_client(
        host=os.environ["CH_HOST"],
        port=int(os.environ["CH_PORT"]),
        username=os.environ["CH_USER"],
        password=os.environ["CH_PASSWORD"],
        database=os.environ["CH_DATABASE"],
        secure=os.environ.get("CH_SECURE", "1") == "1",
    )
