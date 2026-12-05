"""Import students, mentors and mentor allocations from spreadsheets.

    # 1. dry run: reads the files, writes reports, touches no database
    python -m backend.scripts.import_data data/ --dry-run

    # 2. review data/import_out/mentors_review.csv, copy approved rows to
    #    data/mentors_approved.csv (approve=yes), and dry-run again until clean

    # 3. load into a database (always name the target explicitly)
    python -m backend.scripts.import_data data/ --database-url "$DEV_DB_URL"

Reports (errors.csv, mentors_review.csv) contain personal data: they are
written under data/ by default, which git ignores. Logs print counts only.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app.data_import import reports  # noqa: E402
from backend.app.data_import.mentors import read_approvals  # noqa: E402
from backend.app.data_import.service import open_paths, prepare  # noqa: E402
from backend.app.data_import.specs import detect_layout, draft_toml, file_key, load_config  # noqa: E402

DEFAULT_OUT = ROOT / "data" / "import_out"
DEFAULT_APPROVALS = ROOT / "data" / "mentors_approved.csv"


def _args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="*", type=Path, default=[ROOT / "data"], help="files or folders (default: data/)")
    ap.add_argument("--config", action="append", type=Path, help="source config TOML (repeatable; default: bundled sources/*.toml)")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="report folder (default: data/import_out)")
    ap.add_argument("--dry-run", action="store_true", help="write reports only; no database connection")
    ap.add_argument("--alumni", choices=("skip", "import"), default="skip", help="graduated cohorts: skip (default) or import as graduated")
    ap.add_argument("--approvals", type=Path, help="approved mentor review CSV (default: data/mentors_approved.csv if present)")
    ap.add_argument("--database-url", help="target database (or IMPORT_DATABASE_URL); required unless --dry-run")
    ap.add_argument("--yes", action="store_true", help="do not ask for confirmation before writing")
    ap.add_argument("--label", help="data batch label (default: import-<timestamp>)")
    ap.add_argument("--today", type=date.fromisoformat, help="date used to work out semesters (default: today)")
    ap.add_argument("--write-uniform", action="store_true", help="also write one standard-layout CSV per sheet")
    ap.add_argument("--draft-spec", action="store_true", help="write draft source specs for sheets that no config describes, then stop")
    return ap.parse_args(argv)


def _redact(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.hostname or ''}{':' + str(p.port) if p.port else ''}{p.path}"


def main(argv=None) -> int:
    a = _args(argv)
    cfg = load_config(a.config)
    books, problems = open_paths(a.inputs)
    for pr in problems:
        print("WARNING: could not read", pr)
    if not books:
        print("No .xlsx/.xls/.csv files found in", ", ".join(map(str, a.inputs)))
        return 2
    out = a.out.resolve()
    if ROOT / "data" not in out.parents and out != ROOT / "data":
        print(f"WARNING: reports contain personal data and {out} is outside data/; make sure it is not committed.")

    if a.draft_spec:
        covered = {(name, wb.find_sheet(s.sheet)) for s in cfg.sources for name, wb in books.items()
                   if (not s.file or s.file in file_key(name)) and wb.find_sheet(s.sheet)}
        drafts = {}
        for name, wb in books.items():
            for sheet in wb.sheet_names:
                if (name, sheet) in covered:
                    continue
                det = detect_layout(wb.grid(sheet), cfg.detect, cfg.prn_digits)
                key = f"drafts/{file_key(name)[:30]}__{file_key(sheet) or 'sheet'}.toml"
                drafts[key] = draft_toml(name, sheet, det) if det else f"# {name} :: {sheet}: no header row with a PRN or name column found\n"
        for p in reports.write_reports(out, drafts):
            print("draft:", p)
        print(f"{len(drafts)} draft spec(s). Complete branch/cohort, then add them to a config TOML.")
        return 0

    approvals_path = a.approvals or (DEFAULT_APPROVALS if DEFAULT_APPROVALS.exists() else None)
    approvals = {}
    if approvals_path:
        with open(approvals_path, newline="", encoding="utf-8-sig") as fh:
            approvals = read_approvals(list(csv.DictReader(fh)))
        print(f"approved mentor aliases: {len(approvals)} from {approvals_path.name}")

    db = None
    url = a.database_url or os.environ.get("IMPORT_DATABASE_URL")
    if not a.dry_run:
        if not url:
            print("Refusing to write: pass --database-url (or IMPORT_DATABASE_URL), or use --dry-run.")
            return 2
        from backend.app.core.config import normalize_database_url
        from backend.app.core.database import build_engine
        from sqlalchemy.orm import sessionmaker
        url = normalize_database_url(url)
        print(f"target database: {_redact(url)}")
        if not a.yes and input("Type the host name to confirm writing to it: ").strip() != (urlsplit(url).hostname or ""):
            print("Not confirmed; nothing written.")
            return 1
        db = sessionmaker(bind=build_engine(url), autoflush=False, expire_on_commit=False)()

    try:
        prep = prepare(books, cfg, db=db, alumni=a.alumni, approvals=approvals, today=a.today)
        load_stats, extra_errors = None, []
        if db is not None:
            from backend.app.data_import.load import load_plan
            result = load_plan(db, prep.plan, cfg, label=a.label, new_aliases=prep.new_aliases,
                               filename=", ".join(sorted(books))[:255], source="cli")
            db.commit()
            load_stats, extra_errors = {**result.stats, "batch_id": result.batch_id, "import_job_id": result.job_id}, result.errors
        prep.plan.errors += extra_errors
        files = {
            "errors.csv": reports.errors_csv(prep.plan),
            "mentors_review.csv": reports.review_csv(prep.plan),
            "summary.txt": reports.summary_text(prep.plan, prep.extract.sheets, unmatched=prep.extract.unmatched,
                                                missing=prep.extract.missing, dry_run=db is None, alumni=a.alumni,
                                                load_stats=load_stats),
        }
        if a.write_uniform:
            files.update({f"uniform/{k}": v for k, v in reports.uniform_csvs(prep.extract.records).items()})
        if problems:
            files["summary.txt"] += "\nFiles that could not be read (their sheets were not imported):\n" + "".join(f"  {pr}\n" for pr in problems)
        reports.write_reports(out, files)
        print(files["summary.txt"])
        print(f"Reports written to {out}")
        return 0
    except Exception:
        if db is not None:
            db.rollback()
            print("Import failed; the transaction was rolled back and nothing was written.")
        raise
    finally:
        if db is not None:
            db.close()


if __name__ == "__main__":
    sys.exit(main())
