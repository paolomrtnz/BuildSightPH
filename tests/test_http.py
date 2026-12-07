"""Production HTTP smoke tests using a temporary, synthetic SQLite fixture."""
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]


class ProductionHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory(prefix="BuildSight fixture ")
        cls.addClassCleanup(directory.cleanup)
        cls.database = Path(directory.name) / "snapshot #test.sqlite"
        with sqlite3.connect(cls.database) as db:
            db.executescript("""
                CREATE TABLE canonical_contracts (
                    contract_key INTEGER PRIMARY KEY, region_id INTEGER, preferred_contract_cost_php REAL,
                    parquet_status TEXT, preferred_progress_pct REAL, csv_status TEXT,
                    contract_description TEXT
                );
                INSERT INTO canonical_contracts VALUES
                    (1, 1, 100, 'On-Going', 25, NULL, 'Bridge repairs'),
                    (2, 1, 300, 'On-Going', 75, NULL, 'Bridge extension'),
                    (3, 2, 500, 'Completed', 100, NULL, 'Roadworks'),
                    (4, 2, 100, 'On-Going', NULL, NULL, 'Unknown details');
                CREATE TABLE contracts (contract_key INTEGER PRIMARY KEY, contract_id TEXT);
                INSERT INTO contracts VALUES (1, 'A'), (2, 'B'), (3, 'C'), (4, 'D');
                CREATE TABLE parquet_contract_details (
                    contract_key INTEGER PRIMARY KEY, category_id INTEGER, infrastructure_year INTEGER
                );
                INSERT INTO parquet_contract_details VALUES (1, 10, 2020), (2, 10, 2022), (3, 20, NULL);
                CREATE TABLE project_categories (category_id INTEGER PRIMARY KEY, category_name TEXT);
                INSERT INTO project_categories VALUES (10, 'Bridge'), (20, 'Road');
                CREATE TABLE regions (region_id INTEGER PRIMARY KEY, region_name TEXT);
                INSERT INTO regions VALUES (1, 'Test region'), (2, 'Central Office');
                CREATE TABLE dpwh_psgc_region_map (region_id INTEGER PRIMARY KEY, psgc_code TEXT);
                INSERT INTO dpwh_psgc_region_map VALUES (1, '0100000000');
                CREATE TABLE cmrpi_material_groups (material_group_id INTEGER PRIMARY KEY, name TEXT);
                INSERT INTO cmrpi_material_groups VALUES (1, 'ALL ITEMS');
                CREATE TABLE cmrpi_monthly_indices (
                    material_group_id INTEGER, observation_month TEXT, index_value REAL
                );
                INSERT INTO cmrpi_monthly_indices VALUES (1, '2025-09-01', 100), (1, '2026-09-01', 104);
            """)
        db.close()
        cls.base = cls.start_server(directory.name, cls.database)

    @classmethod
    def start_server(cls, directory, database):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        log = tempfile.TemporaryFile(dir=directory)
        cls.addClassCleanup(log.close)
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
            env={**os.environ, "BUILDSIGHT_DB_PATH": str(database)},
        )
        cls.addClassCleanup(cls.stop_server, server)
        for _ in range(60):
            if server.poll() is not None:
                break
            try:
                with urlopen(base + "/healthz", timeout=1):
                    return base
            except URLError:
                time.sleep(0.1)
        log.seek(0)
        raise RuntimeError(log.read().decode(errors="replace"))

    @staticmethod
    def stop_server(server):
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()

    def test_overview_uses_configured_snapshot(self):
        with urlopen(self.base + "/api/overview", timeout=3) as response:
            overview = json.load(response)
        self.assertEqual(overview["total_contracts"], 4)
        self.assertEqual(overview["total_reported_contract_value_php"], 1000)
        self.assertEqual(overview["average_reported_ongoing_progress_pct"], 50)
        self.assertEqual(overview["low_progress_ongoing_rate_pct"], 50)
        with urlopen(self.base + "/api/overview?region_id=1", timeout=3) as response:
            region = json.load(response)
        self.assertEqual(region["total_contracts"], 2)
        self.assertEqual(region["total_reported_contract_value_php"], 400)
        with self.assertRaises(HTTPError) as error:
            urlopen(self.base + "/api/overview?region_id=2", timeout=3)
        self.assertEqual(error.exception.code, 404)

    def project_results(self, query):
        with urlopen(self.base + "/api/projects" + query, timeout=3) as response:
            projects = json.load(response)
        return projects["total"], [row["contract_id"] for row in projects["items"]]

    def test_project_year_filters_include_bounds_and_exclude_unknowns(self):
        for query, expected in [
            ("", (4, ["A", "B", "C", "D"])),
            ("?from_year=2020&to_year=2022", (2, ["A", "B"])),
            ("?from_year=2022&to_year=2022", (1, ["B"])),
            ("?from_year=2021", (1, ["B"])),
            ("?to_year=2021", (1, ["A"])),
            ("?from_year=2023", (0, [])),
        ]:
            with self.subTest(query=query):
                self.assertEqual(self.project_results(query), expected)

    def test_project_year_with_existing_filters_and_pagination(self):
        query = ("?from_year=2020&to_year=2022&q=bridge&region_id=1&category_id=10"
                 "&status=On-Going&min_value=100&max_value=300&min_progress=25&max_progress=75"
                 "&sort=value&direction=desc&page_size=1")
        self.assertEqual(self.project_results(query), (2, ["B"]))
        self.assertEqual(self.project_results(query + "&page=2"), (2, ["A"]))

    def test_invalid_project_year_filters(self):
        for query in ["from_year=2023&to_year=2020", "from_year=999", "to_year=2020.5", "to_year=10000"]:
            with self.subTest(query=query), self.assertRaises(HTTPError) as error:
                urlopen(self.base + "/api/projects?" + query, timeout=3)
            self.assertEqual(error.exception.code, 422)
            error.exception.close()

    def test_yoy_uses_prior_year_outside_filter(self):
        with urlopen(self.base + "/api/material-prices?start=2026-09&end=2026-09", timeout=3) as response:
            observations = json.load(response)["observations"]
        self.assertEqual(observations, [{"month": "2026-09-01", "index_value": 104, "yoy_pct": 4}])

    def test_six_pages_and_static_assets(self):
        pages = ("/", "/projects", "/regions", "/contractors", "/material-prices", "/about",
                 "/projects/example", "/contractors/1")
        for page in pages:
            with self.subTest(page=page), urlopen(self.base + page, timeout=3) as response:
                html = response.read().decode()
                self.assertIn('<div id="root">', html)
        assets = re.findall(r'(?:src|href)="(/assets/[^"]+)"', html)
        self.assertTrue(assets, "Build frontend assets before running this test.")
        for asset in assets:
            with urlopen(self.base + asset, timeout=3) as response:
                self.assertTrue(response.read())
        with urlopen(self.base + "/maps/philippines-regions.json", timeout=3) as response:
            self.assertEqual(json.load(response)["type"], "FeatureCollection")

    def test_favicon_link_is_served_as_png(self):
        with urlopen(self.base + "/", timeout=3) as response:
            self.assertIn(b'<link rel="icon" type="image/png" href="/favicon.png"', response.read())
        with urlopen(self.base + "/favicon.png", timeout=3) as response:
            self.assertEqual(response.headers.get_content_type(), "image/png")
            self.assertEqual(response.read(), (ROOT / "frontend/public/favicon.png").read_bytes())

    def test_team_portraits_are_served_as_webp(self):
        for first_name in ("eira", "hannah", "shaun", "paolo", "lucas"):
            with self.subTest(first_name=first_name), urlopen(
                f"{self.base}/team/{first_name}.webp", timeout=3
            ) as response:
                self.assertEqual(response.headers.get_content_type(), "image/webp")
                self.assertEqual(response.read(), (ROOT / f"frontend/public/team/{first_name}.webp").read_bytes())

    def test_missing_snapshot_does_not_get_created(self):
        missing = self.database.parent / "missing.sqlite"
        base = self.start_server(self.database.parent, missing)
        with self.assertRaises(HTTPError) as error:
            urlopen(base + "/api/overview", timeout=3)
        self.assertEqual(error.exception.code, 503)
        self.assertFalse(missing.exists())
