import json
from pathlib import Path
import secrets

from engine import accepted


def main():
    root = Path(__file__).resolve().parent
    events = [json.loads(line) for line in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    expected = json.loads((root / "expected.json").read_text(encoding="utf-8"))
    actual = accepted(events)
    print("TRACE=" + secrets.token_hex(4).upper())
    print(f"events={len(events)} expected={len(expected)} actual={len(actual)}")
    print("accepted:", actual)
    print("missing:", [event for event in expected if event not in actual])
    print("unexpected:", [event for event in actual if event not in expected])
    print("PASS" if actual == expected else "FAIL")
    return int(actual != expected)


if __name__ == "__main__":
    raise SystemExit(main())
