import csv
from pathlib import Path
import sqlite3

ROOT = Path(__file__).resolve().parent


def connect():
    db = sqlite3.connect(":memory:")
    db.executescript((ROOT / "ledger.sql").read_text(encoding="utf-8"))
    return db


def report(db):
    return db.execute((ROOT / "report.sql").read_text(encoding="utf-8")).fetchall()


def main():
    with (ROOT / "expected.csv").open(encoding="utf-8", newline="") as handle:
        expected = [(r["store"], int(r["paid"]), int(r["refunded"]), int(r["net"]))
                    for r in csv.DictReader(handle)]
    actual = report(connect())
    print("store,paid,refunded,net")
    for row in actual:
        print(*row, sep=",")
    if actual != expected:
        print("FAIL | 应有但未匹配的行", [row for row in expected if row not in actual])
        print("FAIL | 实际未匹配的行", [row for row in actual if row not in expected])
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
