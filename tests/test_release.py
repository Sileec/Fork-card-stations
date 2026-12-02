import gzip
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from build import ROOT, load_data
from scripts.build_release import STATION_FAMILIES, TERMINAL_FAMILIES, build_release


class ReleaseTests(unittest.TestCase):
    def test_portable_release_preserves_lookup_data(self):
        data, _ = load_data(ROOT)
        revision = "a" * 40
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            first, second = path / "first.gz", path / "second.gz"
            build_release(ROOT, first, revision)
            build_release(ROOT, second, revision)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            database = path / "stations.sqlite"
            database.write_bytes(gzip.decompress(first.read_bytes()))

            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (1,))
                self.assertEqual(dict(db.execute("SELECT family, count(*) FROM stations GROUP BY family")),
                                 {family: len(data[family]) for family in STATION_FAMILIES})
                self.assertEqual(db.execute("SELECT count(*) FROM terminals").fetchone(),
                                 (sum(len(data[family]) for family in TERMINAL_FAMILIES),))
                self.assertEqual(db.execute("SELECT count(*) FROM edges").fetchone(), (len(data["edges"]),))
                self.assertEqual(db.execute("SELECT count(*) FROM line_stops").fetchone(), (len(data["line-stops"]),))
                self.assertEqual(db.execute("SELECT value FROM metadata WHERE key='source_revision'").fetchone(),
                                 (revision,))
                station = next(row for row in data["japanese-ic"] if row["code"].startswith("0"))
                self.assertEqual(db.execute(
                    "SELECT code, name, data_source FROM stations WHERE family='japanese-ic' AND code=?",
                    (station["code"],),
                ).fetchone(), (station["code"], station["name"], station["data_source"]))
                terminal = next(row for row in data["terminals"] if row["station_code"] and not row["name"])
                self.assertEqual(db.execute(
                    "SELECT t.name, s.name FROM terminals AS t JOIN stations AS s "
                    "ON s.family='t-union' AND s.code=t.station_code WHERE t.scheme=? AND t.city_code=? AND t.code=?",
                    ("t-union-" + terminal["_kind"], terminal["_group"], terminal["code"]),
                ).fetchone(), (None, next(row["name"] for row in data["t-union"]
                                          if row["code"] == terminal["station_code"])))
