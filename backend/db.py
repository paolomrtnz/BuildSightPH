import json
import re
from decimal import Decimal
from pathlib import Path

import pymysql

BIND = re.compile(r":([a-zA-Z_][a-zA-Z_0-9]*)|\?")


class Row:
    def __init__(self, columns, values):
        self.columns = columns
        self.values = tuple(float(value) if isinstance(value, Decimal) else value for value in values)

    def __getitem__(self, key):
        if isinstance(key, str):
            key = self.columns.index(key)
        return self.values[key]

    def __iter__(self):
        return iter(self.values)

    def keys(self):
        return self.columns


class MySQLConnection:
    def __init__(self, config_path: str):
        settings = json.loads(Path(config_path).read_text(encoding="utf-8"))
        self.connection = pymysql.connect(
            **settings,
            charset="utf8mb4",
            ssl_ca="/etc/buildsightph/rds-ca.pem",
            ssl_verify_cert=True,
            ssl_verify_identity=True,
            connect_timeout=5,
            read_timeout=30,
            autocommit=True,
        )

    def execute(self, sql, params=()):
        keys = [key for key in BIND.findall(sql) if key]
        args = tuple(params[key] for key in keys) if keys else tuple(params)
        query = BIND.sub("%s", sql)
        with self.connection.cursor() as cursor:
            cursor.execute(query, args or None)
            columns = tuple(column[0] for column in cursor.description)
            return Rows([Row(columns, values) for values in cursor.fetchall()])

    def close(self):
        self.connection.close()


class Rows(list):
    def fetchall(self):
        return self

    def fetchone(self):
        return self[0] if self else None
