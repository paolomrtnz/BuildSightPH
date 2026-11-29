"""Import the approved BuildSight snapshot into its existing MySQL schema."""
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path

import pymysql

DIGEST = "f7301fec1c431e7b83b7ed6b09fde4032b41264d89e7e70d7f9d6942a6f4dbc7"
SCHEMA = "2026_3dsa_6_buildsightph"
COUNTS = {
    "canonical_contracts": 248220, "cmrpi_material_groups": 8,
    "cmrpi_monthly_indices": 1416, "cmrpi_series_metadata": 1,
    "contract_observations": 209198, "contractors": 6788, "contracts": 248220,
    "dpwh_psgc_region_map": 17, "funding_sources": 60, "implementing_offices": 220,
    "infrastructure_programs": 2, "parquet_contract_details": 248220,
    "project_categories": 180, "regions": 18, "v_canonical_contract_contractors": 174766,
    "v_contracts_for_reporting": 248220,
}
INDEXES = {
    "canonical_contracts": [("region_id", "contract_key")],
    "contracts": [("contract_id",)],
    "parquet_contract_details": [("category_id", "contract_key")],
    "v_canonical_contract_contractors": [("contract_key", "contractor_key"), ("contractor_key", "contract_key")],
    "v_contracts_for_reporting": [("contract_key",), ("region_id", "contract_key")],
}
IDENT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")

def identifier(name):
    if not IDENT.fullmatch(name):
        raise ValueError(f"Invalid identifier: {name}")
    return chr(96) + name + chr(96)

def column_type(name, sqlite_type, pk):
    if sqlite_type == "INTEGER":
        return "BIGINT"
    if sqlite_type == "REAL":
        return "DECIMAL(24,8)"
    if sqlite_type == "TEXT":
        return "VARCHAR(128)" if pk or name == "contract_id" else "TEXT"
    raise ValueError(f"Unexpected type {sqlite_type} for {name}")

def table_definition(source, table):
    columns = source.execute(f"PRAGMA table_info({identifier(table)})").fetchall()
    pk_columns = [row[1] for row in sorted(columns, key=lambda row: row[5]) if row[5]]
    fields = [
        f"{identifier(name)} {column_type(name, dtype, pk)}" + (" NOT NULL" if pk else "")
        for _, name, dtype, _, _, pk in columns
    ]
    if pk_columns:
        fields.append("PRIMARY KEY (" + ",".join(map(identifier, pk_columns)) + ")")
    for i, index in enumerate(INDEXES.get(table, ())):
        fields.append(f"KEY ix_buildsight_{i} (" + ",".join(map(identifier, index)) + ")")
    return columns, f"CREATE TABLE IF NOT EXISTS {identifier(table)} (" + ",".join(fields) + ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_as_ci"

def main():
    path = Path(sys.argv[1]).resolve()
    with path.open("rb") as file:
        assert hashlib.file_digest(file, "sha256").hexdigest() == DIGEST
    source = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    source.execute("PRAGMA trusted_schema=OFF")
    config = json.loads(Path("/etc/buildsightph/loader.json").read_text())
    assert config["database"] == SCHEMA and config["user"] == "ust_buildsightph_loader"
    mysql = pymysql.connect(**config, ssl_ca="/etc/buildsightph/rds-ca.pem",
        ssl_verify_cert=True, ssl_verify_identity=True, charset="utf8mb4",
        connect_timeout=8, read_timeout=60, write_timeout=60)
    with mysql, mysql.cursor() as cursor:
        cursor.execute("SELECT DATABASE(),CURRENT_USER(),GET_LOCK('buildsight-ph-import',0)")
        assert cursor.fetchone() == (SCHEMA, "ust_buildsightph_loader@172.31.26.6", 1)
        cursor.execute("SHOW TABLES")
        tables = {row[0] for row in cursor.fetchall()}
        marker = "buildsight_import_status"
        if tables and (marker not in tables or not tables <= {*COUNTS, marker}):
            raise RuntimeError("Target schema holds unknown tables. Import stopped.")
        cursor.execute("CREATE TABLE IF NOT EXISTS buildsight_import_status (source_sha CHAR(64) NOT NULL, table_name VARCHAR(64) NOT NULL PRIMARY KEY, row_count BIGINT NOT NULL) ENGINE=InnoDB")
        cursor.execute("SELECT source_sha,table_name,row_count FROM buildsight_import_status")
        completed = {}
        for digest, table, count in cursor.fetchall():
            if digest != DIGEST or table not in COUNTS or table not in tables or count != COUNTS[table]:
                raise RuntimeError("Import status does not match approved data")
            completed[table] = count

        for table, expected in COUNTS.items():
            mysql_table = identifier(table)
            columns, create = table_definition(source, table)
            cursor.execute(create)
            cursor.execute(f"SHOW COLUMNS FROM {mysql_table}")
            if [row[0] for row in cursor.fetchall()] != [row[1] for row in columns]:
                raise RuntimeError(f"Column mismatch in {table}")
            cursor.execute(f"SELECT COUNT(*) FROM {mysql_table}")
            existing = cursor.fetchone()[0]
            if table in completed:
                if existing != expected:
                    raise RuntimeError(f"Row count changed for {table}")
                print("Already imported", table, existing, flush=True)
                continue
            if existing:
                raise RuntimeError(f"Untracked rows in {table}")
            select = source.execute(f"SELECT * FROM {mysql_table}")
            bind = ",".join("%s" for _ in columns)
            insert = f"INSERT INTO {mysql_table} VALUES ({bind})"
            imported = 0
            while batch := select.fetchmany(1000):
                inserted = cursor.executemany(insert, batch)
                if inserted != len(batch):
                    raise RuntimeError(f"Batch did not completely import for {table}")
                imported += inserted
            if imported != expected:
                raise RuntimeError(f"Import row count mismatch for {table}: {imported}")
            cursor.execute("INSERT INTO buildsight_import_status VALUES (%s,%s,%s)",(DIGEST,table,expected))
            mysql.commit()
            print("Imported", table, imported, flush=True)

        cursor.execute("SELECT ROUND(SUM(preferred_contract_cost_php),2), COUNT(*) FROM canonical_contracts")
        value, count = cursor.fetchone()
        assert str(value) == "6379173272392.51" and count == 248220, (str(value),count)
        print("Verified BuildSightPH dataset", count, str(value), flush=True)

if __name__ == "__main__":
    main()

