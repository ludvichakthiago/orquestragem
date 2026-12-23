"""Offline contract validation. JSON on stdout; no runtime or database writes."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
from contracts import ContractError, validate

MAX_BYTES = 1024 * 1024


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("Task", "Attempt", "Artifact", "Evidence", "Approval", "Event"))
    args = parser.parse_args()
    raw = sys.stdin.buffer.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        result = {"ok": False, "error": "payload_too_large",
                  "limit_bytes": MAX_BYTES, "observed_bytes_at_least": len(raw)}
    else:
        try:
            data = json.loads(raw, object_pairs_hook=unique_object,
                              parse_constant=lambda value: (_ for _ in ()).throw(ValueError("nonfinite JSON")))
            validate(args.kind, data)
            result = {"ok": True, "kind": args.kind, "schema_version": 1,
                      "scope": "structural_only"}
        except (ContractError, ValueError, UnicodeError, RecursionError):
            result = {"ok": False, "error": "invalid_contract",
                      "message": "Contrato inválido; confira campos, tipos e referências."}
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
