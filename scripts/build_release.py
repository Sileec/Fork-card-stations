"""Build the portable station database published in GitHub Releases."""

import argparse
import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

from build import ROOT, load_data


STATION_FAMILIES = ("japanese-ic", "t-union", "korean", "u-money")
TERMINAL_FAMILIES = ("terminals", "cityunion", "lingnan")
REGISTRIES = {
    "modes": "korean_modes",
    "cities": "tunion_cities",
    "card-names": "tunion_card_names",
    "bus-companies": "japanese_bus_companies",
    "u-money-lines": "umoney_lines",
}
STATION_COLUMNS = (
    "code", "station_code", "name", "name_en", "name_ja", "name_hanja",
    "name_zh_hans", "name_zh_hant", "line_code", "line", "latitude",
    "longitude", "osm_ref", "operator_name", "data_source",
)
REAL_COLUMNS = {"latitude", "longitude", "distance_km"}


def export_table(db, name, columns, primary_key, rows):
    declarations = []
    for column in columns:
        sql_type = "REAL" if column in REAL_COLUMNS else "INTEGER" if column == "sequence" else "TEXT"
        declarations.append(f'"{column}" {sql_type}')
    keys = ", ".join(f'"{column}"' for column in primary_key)
    declarations.append(f"PRIMARY KEY ({keys})")
    db.execute(f'CREATE TABLE "{name}" ({", ".join(declarations)}) WITHOUT ROWID')
    placeholders = ", ".join("?" for _ in columns)
    db.executemany(
        f'INSERT INTO "{name}" VALUES ({placeholders})',
        (tuple(row.get(column) or None for column in columns) for row in rows),
    )


def terminal_row(table, row):
    scheme = {
        "terminals": "t-union-" + row.get("_kind", ""),
        "cityunion": "city-union",
        "lingnan": "lingnan-pass",
    }[table]
    return {**row, "scheme": scheme, "city_code": row["_group"]}


def write_database(root, path, revision):
    data, _ = load_data(root)
    schema = json.loads((root / "schema.json").read_text(encoding="utf-8"))
    columns = {table["name"]: table["columns"] for table in schema["tables"]}
    sources = json.loads((root / "reference/data-sources.json").read_text(encoding="utf-8"))["sources"]
    with closing(sqlite3.connect(path)) as db:
        with db:
            db.execute("PRAGMA user_version = 1")
            export_table(db, "metadata", ("key", "value"), ("key",), (
                {"key": "source_revision", "value": revision},
                {"key": "source_repository", "value": "https://github.com/iebb/card-stations"},
                {"key": "data_sources_url", "value": f"https://github.com/iebb/card-stations/blob/{revision}/DATA_SOURCES.md"},
                {"key": "licenses_url", "value": f"https://github.com/iebb/card-stations/tree/{revision}/licenses"},
            ))
            export_table(db, "sources", ("id", "details"), ("id",), (
                {"id": source_id, "details": json.dumps(details, ensure_ascii=False, sort_keys=True, separators=(",", ":"))}
                for source_id, details in sorted(sources.items())
            ))
            export_table(db, "stations", ("family", *STATION_COLUMNS), ("family", "code"), (
                {**row, "family": family} for family in STATION_FAMILIES for row in data[family]
            ))
            export_table(db, "terminals", ("scheme", "city_code", *columns["terminals"]), ("scheme", "city_code", "code"), (
                terminal_row(table, row) for table in TERMINAL_FAMILIES for row in data[table]
            ))
            for table, name in REGISTRIES.items():
                export_table(db, name, columns[table], ("code",), data[table])
            export_table(db, "edges", (
                "family", "line_code", "from_code", "to_code", "distance_km", "vertices", "data_source",
            ), ("family", "line_code", "from_code", "to_code"), (
                {**row, "family": row["_family"]} for row in data["edges"]
            ))
            export_table(db, "line_stops", ("family", "line_code", "sequence", "code", "data_source"),
                         ("family", "line_code", "sequence", "code"), (
                             {**row, "family": row["_family"]} for row in data["line-stops"]
                         ))
        db.execute("VACUUM")
        if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise sqlite3.DatabaseError("station release integrity check failed")


def build_release(root, output, revision):
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".station-release-", dir=output.parent) as directory:
        database = Path(directory) / "card-stations.sqlite"
        compressed = Path(directory) / "card-stations.sqlite.gz"
        write_database(root, database, revision)
        with database.open("rb") as source, compressed.open("wb") as target:
            with gzip.GzipFile(filename="", fileobj=target, mode="wb", mtime=0) as stream:
                shutil.copyfileobj(source, stream)
        os.replace(compressed, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist/card-stations.sqlite.gz")
    args = parser.parse_args()
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    build_release(ROOT, args.output, revision)


if __name__ == "__main__":
    main()
