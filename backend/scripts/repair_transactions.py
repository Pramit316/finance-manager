"""CLI tool for safely inspecting and repairing broken Nabil transactions and cross-source duplicates.

Default mode is --dry-run (read-only simulation; makes zero database changes).

Examples:
  # Dry-run report only
  python scripts/repair_transactions.py

  # Dry-run with original Nabil PDF statement(s) to recover 0.00 amounts
  python scripts/repair_transactions.py --statement-file path/to/nabil.pdf

  # Apply changes after reviewing dry-run (creates automatic JSON backup first)
  python scripts/repair_transactions.py --statement-file path/to/nabil.pdf --apply
"""

import argparse
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.database import SessionLocal
from app.services.repair_service import export_backup, restore_backup, run_data_repair


def main() -> int:
    parser = argparse.ArgumentParser(description="FinTrack safe transaction repair tool")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Commit repairs to the database (default is dry-run with zero modifications)",
    )
    parser.add_argument(
        "--restore-backup",
        default=None,
        help="Restore database state from a previously created repair backup JSON file",
    )
    parser.add_argument(
        "--statement-file",
        action="append",
        default=[],
        help="Path to an original Nabil PDF statement for authoritative amount recovery (repeatable)",
    )
    parser.add_argument(
        "--infer-from-balances",
        action="store_true",
        help="Allow inferring missing amounts when full statement row continuity is verified",
    )
    parser.add_argument(
        "--account-id",
        default=None,
        help="Optional UUID to scope repair to a single account",
    )
    parser.add_argument(
        "--backup-file",
        default=None,
        help="Backup JSON path created automatically before --apply",
    )
    args = parser.parse_args()

    account_uuid = uuid.UUID(args.account_id) if args.account_id else None
    db = SessionLocal()
    try:
        if args.restore_backup:
            res = restore_backup(db, Path(args.restore_backup))
            print("Backup restored:", json.dumps(res, indent=2))
            return 0

        if args.apply:
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_path = (
                Path(args.backup_file)
                if args.backup_file
                else Path(__file__).resolve().parent / "backups" / f"repair_backup_{timestamp}.json"
            )
            backup_info = export_backup(db, backup_path)
            print("Backup created:", json.dumps(backup_info, indent=2))

        report = run_data_repair(
            db,
            apply=args.apply,
            statement_files=args.statement_file,
            infer_from_balances=args.infer_from_balances,
            account_id=account_uuid,
        )
        print(json.dumps(report.to_dict(), indent=2))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
