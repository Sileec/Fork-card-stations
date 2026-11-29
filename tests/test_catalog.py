from __future__ import annotations

import csv
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build


class CatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name)
        cls.output = cls.root / "baseline"
        cls.manifest = build.build(build.ROOT, cls.output)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def setUp(self):
        self.case = tempfile.TemporaryDirectory()
        self.addCleanup(self.case.cleanup)
        self.source = Path(self.case.name) / "source"
        self.source.mkdir()
        for folder in ("data", "reference", "adapters", "routing"):
            shutil.copytree(build.ROOT / folder, self.source / folder)
        for filename in ("schema.json", "build.py"):
            shutil.copyfile(build.ROOT / filename, self.source / filename)
        self.target = Path(self.case.name) / "dist"

    def edit(self, pattern, mutate):
        path = next(self.source.glob(pattern))
        with path.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            names, rows = reader.fieldnames, list(reader)
        mutate(rows)
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=names, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        return path

    def test_deterministic_output(self):
        manifest = build.build(self.source, self.target)
        self.assertEqual(manifest, self.manifest)
        for name in manifest["outputs"]:
            self.assertEqual((self.output / name).read_bytes(), (self.target / name).read_bytes())

    def test_station_correction_reaches_database_and_decoder(self):
        self.edit("data/t-union/stations/1000.csv", lambda rows: rows[0].update(name="Reviewed station name"))
        build.build(self.source, self.target)
        with closing(sqlite3.connect(self.target / "tunion_stations.sqlite")) as db:
            self.assertEqual(db.execute("SELECT station_name FROM tunion_stations WHERE station_key='1000010001'").fetchone()[0], "Reviewed station name")
        self.assertEqual(json.loads((self.target / "TUnionLineStations.json").read_text())["1000010001"], "Reviewed station name")

    def test_mode_correction_is_joined_into_all_consumers(self):
        def correct(rows):
            next(r for r in rows if r["code"] == "105")["name_en"] = "Reviewed bus mode"
        self.edit("data/korean/modes.csv", correct)
        build.build(self.source, self.target)
        with (self.target / "korean_stations.tsv").open() as handle:
            rows = [r for r in csv.DictReader(handle, delimiter="\t") if r["transport_mode_code"] == "105"]
        self.assertTrue(rows)
        self.assertTrue(all(r["transport_mode_name_en"] == "Reviewed bus mode" for r in rows))

    def test_linked_terminal_inherits_corrected_station_name(self):
        data, _ = build.load_data(self.source)
        terminal = next(r for r in data["terminals"] if r["station_code"] and not r["name"])
        code = terminal["station_code"]
        def correct(rows):
            next(r for r in rows if r["code"] == code)["name"] = "Corrected linked station"
        self.edit(f"data/t-union/stations/{code[:4]}.csv", correct)
        build.build(self.source, self.target)
        with closing(sqlite3.connect(self.target / "tunion_stations.sqlite")) as db:
            self.assertEqual(db.execute("SELECT station_name FROM tunion_terminal_stations WHERE record_kind=? AND city_id=? AND terminal_code=?",
                (terminal["_kind"], terminal["_group"], terminal["code"])).fetchone(), ("Corrected linked station",))

    def test_station_sources_have_no_mode_or_importer_columns(self):
        for path in (self.source / "data").glob("*/stations/**/*.csv"):
            with path.open() as handle:
                columns = next(csv.reader(handle))
            self.assertFalse(any(c.startswith("transport_mode") or c.endswith("_json") or c in ("city_id", "last_updated_at", "match_status", "source_code") for c in columns), path)

    def test_duplicate_code_across_mode_files_rejected(self):
        original = next((self.source / "data/korean/stations").glob("*.csv"))
        shutil.copyfile(original, original.with_name("duplicate.csv"))
        with self.assertRaisesRegex(build.ValidationError, "duplicate code"):
            build.build(self.source, self.target)

    def test_nested_mode_file_discovered(self):
        original = next((self.source / "data/korean/stations").glob("mode-*.csv"))
        nested = original.parent / "reviewed" / original.name
        nested.parent.mkdir()
        original.rename(nested)
        manifest = build.build(self.source, self.target)
        self.assertIn(nested.relative_to(self.source).as_posix(), manifest["inputs"])
        self.assertEqual(manifest["outputs"]["korean_stations.tsv"], self.manifest["outputs"]["korean_stations.tsv"])

    def test_korean_filename_must_match_the_decimal_mode(self):
        original = self.source / "data/korean/stations/mode-0201.csv"
        original.rename(original.with_name("mode-00C9.csv"))
        with self.assertRaisesRegex(build.ValidationError, r"belongs in mode-0201\.csv"):
            build.load_data(self.source)

    def test_korean_operator_survives_grouping_by_mode(self):
        with (self.output / "korean_stations.tsv").open() as handle:
            operators = {r["operator_name"] for r in csv.DictReader(handle, delimiter="\t")
                         if r["transport_mode_code"] == "201"}
        self.assertEqual(operators, {"서울교통공사", "서울교통공사(9호선 2~3단계)"})

    def test_data_source_accepts_multiple_reviewer_aliases_and_rejects_unknown_ids(self):
        aliases = "reporter-v1-" + "1" * 32 + "|reporter-v1-" + "2" * 32
        self.edit("data/t-union/stations/1000.csv", lambda rows: rows[0].update(data_source=aliases))
        build.load_data(self.source)
        for invalid in ("", "missing-id", "tripreader-public|tripreader-public"):
            with self.subTest(invalid=invalid):
                self.edit("data/t-union/stations/1000.csv", lambda rows: rows[0].update(data_source=invalid))
                with self.assertRaisesRegex(build.ValidationError, "data_source"):
                    build.load_data(self.source)

    def test_lost_leading_zero_rejected(self):
        self.edit("data/korean/stations/mode-*.csv", lambda rows: rows[0].update(code="123"))
        with self.assertRaisesRegex(build.ValidationError, "12 uppercase hexadecimal"):
            build.build(self.source, self.target)

    def test_invalid_coordinates_leave_existing_output_untouched(self):
        self.target.mkdir()
        sentinel = self.target / "jp_stations.sqlite"
        sentinel.write_bytes(b"previous validated database")
        self.edit("data/japanese-ic/stations/all.csv", lambda rows: rows[0].update(latitude="NaN"))
        with self.assertRaisesRegex(build.ValidationError, "finite"):
            build.build(self.source, self.target)
        self.assertEqual(sentinel.read_bytes(), b"previous validated database")

    def test_unrecognized_csv_rejected(self):
        (self.source / "data/misplaced.csv").write_text("code,name\n1,Station\n")
        with self.assertRaisesRegex(build.ValidationError, "do not match"):
            build.build(self.source, self.target)

    def test_orphan_terminal_link_rejected(self):
        self.edit("data/t-union/cityunion/2000.csv", lambda rows: rows[0].update(station_code="2900FFFFFF"))
        with self.assertRaisesRegex(build.ValidationError, "orphan station link"):
            build.build(self.source, self.target)

    def test_shenzhen_station_prefixes_export_without_speculative_tu_links(self):
        with closing(sqlite3.connect(self.output / "tunion_stations.sqlite")) as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*), COUNT(station_key) FROM cityunion_terminal_prefixes WHERE city_id='5180'"
            ).fetchone(), (284, 0))
            self.assertEqual(db.execute(
                "SELECT station_name,line_name FROM cityunion_terminal_prefixes WHERE terminal_prefix='518040013'"
            ).fetchone(), ("岗厦", "10号线"))
            self.assertIsNone(db.execute(
                "SELECT station_key FROM tunion_stations WHERE station_key='584000000000000016'"
            ).fetchone())

    def test_shenzhen_rejects_broad_line_prefixes_and_other_city_prefixes(self):
        path = self.source / "data/t-union/cityunion/5180.csv"
        original = path.read_bytes()
        for prefix in ("51806", "518068", "200068035", "5180ZZ035"):
            path.write_bytes(original)
            self.edit("data/t-union/cityunion/5180.csv", lambda rows: rows[0].update(code=prefix))
            with self.subTest(prefix=prefix), self.assertRaisesRegex(build.ValidationError, "City Union terminal prefix"):
                build.build(self.source, self.target)

    def test_shenzhen_cannot_link_to_a_shanghai_station(self):
        data, _ = build.load_data(self.source)
        shanghai = next(r for r in data["t-union"] if r["code"].startswith("2900"))
        self.edit("data/t-union/cityunion/5180.csv", lambda rows: rows[0].update(
            station_code=shanghai["code"], name=shanghai["name"]))
        with self.assertRaisesRegex(build.ValidationError, "station link disagrees"):
            build.build(self.source, self.target)

    def test_hangzhou_and_lingnan_terminals_export_with_station_links(self):
        with closing(sqlite3.connect(self.output / "tunion_stations.sqlite")) as db:
            for city, stations in (("3100", ("3310", "3350", "3370")), ("0100", ("5810", "5880"))):
                keys = [r[0] for r in db.execute(
                    "SELECT station_key FROM cityunion_terminal_prefixes WHERE city_id=? AND station_key IS NOT NULL", (city,))]
                with self.subTest(city=city):
                    self.assertGreater(len(keys), 1000)
                    self.assertTrue(all(key.startswith(stations) for key in keys))
                    self.assertEqual({key[:4] for key in keys}, set(stations))

    def test_lingnan_rejects_other_terminal_forms(self):
        path = self.source / "data/t-union/lingnan/0100.csv"
        original = path.read_bytes()
        for code in ("01001634", "0200163423AB", "0100163423ab"):
            path.write_bytes(original)
            self.edit("data/t-union/lingnan/0100.csv", lambda rows: rows[0].update(code=code))
            with self.subTest(code=code), self.assertRaisesRegex(build.ValidationError, "Lingnan Pass terminal"):
                build.build(self.source, self.target)

    def test_lingnan_cannot_link_to_another_city(self):
        data, _ = build.load_data(self.source)
        shanghai = next(r for r in data["t-union"] if r["code"].startswith("2900"))
        self.edit("data/t-union/lingnan/0100.csv", lambda rows: rows[0].update(station_code=shanghai["code"], name=""))
        with self.assertRaisesRegex(build.ValidationError, "station link disagrees"):
            build.build(self.source, self.target)

    def test_fabricated_osm_reference_rejected(self):
        self.edit("data/t-union/stations/6020.csv", lambda rows: rows[0].update(osm_ref="line-approx/123"))
        with self.assertRaisesRegex(build.ValidationError, "osm_ref"):
            build.build(self.source, self.target)

    def test_korean_unknown_mode_rejected(self):
        self.edit("data/korean/stations/mode-*.csv", lambda rows: rows[0].update(code=rows[0]["code"][:8]+"FFFF"))
        with self.assertRaisesRegex(build.ValidationError, "missing mode"):
            build.build(self.source, self.target)

    def test_routing_edges_and_geometry_are_exported(self):
        with closing(sqlite3.connect(self.output / "jp_stations.sqlite")) as db:
            self.assertGreater(db.execute("SELECT COUNT(*) FROM station_edges").fetchone()[0], 13000)
            self.assertGreater(db.execute("SELECT COUNT(*) FROM station_edge_paths").fetchone()[0], 12000)

    def test_geometry_must_match_known_edge_endpoints(self):
        from routing.geohash import encode_path
        data, _ = build.load_data(self.source)
        known = {r["station_code"] for r in data["japanese-ic"] if r["latitude"]}
        def corrupt(rows):
            row = next(r for r in rows if r["from_code"] in known and r["vertices"])
            row["vertices"] = encode_path([(0, 0), (.1, .1)])
        self.edit("data/japanese-ic/edges.csv", corrupt)
        with self.assertRaisesRegex(build.ValidationError, "geometry endpoint does not match"):
            build.build(self.source, self.target)


if __name__ == "__main__":
    unittest.main()
