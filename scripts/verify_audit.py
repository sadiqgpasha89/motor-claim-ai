"""Audit ledger verifier. Exit code 0 = intact, 1 = tampering/gap detected, 2 = usage error.

Usage: python -m scripts.verify_audit --tenant TENANT_ID [--checkpoint exported_checkpoint.json ...]
Run it on a schedule and alert on a non-zero exit code.
"""
from __future__ import annotations

import argparse
import json
import sys

from services.claims.audit import verify_audit_chain
from services.claims.db import SessionLocal


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--checkpoint", action="append", default=[], help="Signed checkpoint JSON exported to immutable storage")
    args = ap.parse_args(argv)
    cps = []
    for path in args.checkpoint:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
            cps.extend(data if isinstance(data, list) else [data])
    db = SessionLocal()
    try:
        result = verify_audit_chain(db, args.tenant, checkpoints=cps)
    finally:
        db.close()
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
