"""Names of passes and mountains, from a file beside this one: no position leaves this machine.

places.tsv.gz is an extract of GeoNames (https://www.geonames.org, CC BY 4.0): passes and
saddles, and mountains from 1000 m up, of Europe and its neighbours. To make it again:
    curl -LO https://download.geonames.org/export/dump/allCountries.zip
    python src/places.py allCountries.zip"""
import gzip
import sys
import zipfile
from pathlib import Path

FILE = Path(__file__).with_name("places.tsv.gz")
KINDS = {"PASS": "pass", "SDL": "pass", "GAP": "pass", "MT": "summit", "PK": "summit"}
SOUTH, NORTH, WEST, EAST = 27, 72, -25, 50
LOWEST = 1000               # metres, of a mountain


def near(points: list[dict], degrees: float = 0.05, file: Path = FILE) -> list[tuple]:
    """(lat, lon, "pass" or "summit", name) of what is around any of the points ("lat", "lon")."""
    if not points or not file.exists():
        return []
    found = []
    with gzip.open(file, "rt", encoding="utf-8") as f:
        for line in f:
            lat, lon, kind, name = line.rstrip("\n").split("\t")
            lat, lon = float(lat), float(lon)
            if any(abs(lat - p["lat"]) < degrees and abs(lon - p["lon"]) < degrees for p in points):
                found.append((lat, lon, "pass" if kind == "P" else "summit", name))
    return found


def make(dump: Path, file: Path = FILE) -> int:
    rows = []
    with zipfile.ZipFile(dump).open("allCountries.txt") as f:
        for line in f:
            c = line.decode().rstrip("\n").split("\t")
            kind, lat, lon = KINDS.get(c[7]), float(c[4]), float(c[5])
            if kind and SOUTH < lat < NORTH and WEST < lon < EAST and (kind == "pass" or int(c[16] or -1) >= LOWEST):
                rows.append(f"{lat:.3f}\t{lon:.3f}\t{kind[0].upper()}\t{c[1]}\n")
    with open(file, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as f:
        f.write("".join(sorted(rows)).encode())
    return len(rows)


if __name__ == "__main__":
    print(make(Path(sys.argv[1])), "places,", FILE.stat().st_size // 1024, "kB")
