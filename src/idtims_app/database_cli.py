"""Headless database reduction: ``python -m idtims_app.database_cli --help``."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from IDTIMS_UPbRPy.settings import ReductionSettings
from idtims_app.database import Outbox, reduce_and_publish
from idtims_app.database_auth import connection


def outbox_directory():
    return Path(os.environ.get("IDTIMS_OUTBOX_DIR", str(Path.home() / ".local/share/idtims-reduction/outbox")))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Reduce and publish current upbdb TIMS ratios without Qt")
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument("--sample", dest="sample_id")
    selector.add_argument("--batch", dest="batch_id")
    selector.add_argument("--retry-outbox", action="store_true")
    parser.add_argument("--accept-database-spike", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--make-current", action="store_true")
    parser.add_argument("--confirm-no-oxide", action="store_true")
    parser.add_argument("--settings", type=Path)
    parser.add_argument("--fraction-inputs",
                        help='JSON text or file: {"defaults": {column: value}, "fraction UUID or name": {column: value}}')
    parser.add_argument("--outbox", type=Path, default=outbox_directory())
    args = parser.parse_args(argv)
    try:
        client = connection()
        outbox = Outbox(args.outbox)
        if args.retry_outbox:
            if args.dry_run:
                parser.error("--dry-run cannot be combined with --retry-outbox")
            result = {"publication": outbox.replay(client)}
        else:
            settings = ReductionSettings.from_dict(json.loads(args.settings.read_text())) if args.settings else None
            result = reduce_and_publish(client, sample_id=args.sample_id, batch_id=args.batch_id,
                accept_database_spike=args.accept_database_spike, dry_run=args.dry_run,
                make_current=args.make_current, settings=settings,
                confirm_no_oxide=args.confirm_no_oxide, outbox=outbox,
                fraction_inputs=(json.loads(args.fraction_inputs) if args.fraction_inputs.lstrip().startswith("{")
                                 else json.loads(Path(args.fraction_inputs).read_text())) if args.fraction_inputs else None)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
        failed = (bool(result.get("skipped") or result.get("not_reduced") or result.get("missing_inputs"))
                  or any(p["state"] != "done" for p in result.get("publication", [])))
        return 1 if failed else 0
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
