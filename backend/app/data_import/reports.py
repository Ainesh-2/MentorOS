"""Report files. errors.csv and mentors_review.csv contain personal data by
necessity (they go back to coordinators / the reviewer), so they are written
only to the output folder, which must stay out of git (data/ is ignored).
summary.txt holds counts only."""
from __future__ import annotations

import csv
import io
from collections import defaultdict
from pathlib import Path

from backend.app.data_import.extract import CSV_COLUMNS, Record
from backend.app.data_import.mentors import REVIEW_COLUMNS
from backend.app.data_import.pipeline import Plan

ERROR_COLUMNS = ["reason"] + CSV_COLUMNS


def errors_csv(plan: Plan) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=ERROR_COLUMNS)
    w.writeheader()
    for e in sorted(plan.errors, key=lambda e: (e.record.branch, e.record.cohort, e.record.source_file, e.record.source_sheet, e.record.source_row)):
        w.writerow({"reason": e.reason, **e.record.as_csv_row()})
    return buf.getvalue()


def review_csv(plan: Plan) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=REVIEW_COLUMNS)
    w.writeheader()
    for r in plan.review:
        w.writerow(r.as_csv_row())
    return buf.getvalue()


def summary_text(plan: Plan, sheets: list[dict], *, unmatched: list[str], missing: list[str], dry_run: bool, alumni: str,
                 load_stats: dict | None = None) -> str:
    s = plan.stats
    lines = [f"MentorOS data import - {'DRY RUN (no database changes)' if dry_run else 'LOADED'}", ""]
    lines.append("Sheets read:")
    for sh in sheets:
        lines.append(f"  {sh['display']:<34} {sh['rows']:>5} rows  {sh['valid_prn']:>5} valid PRN  "
                     f"{sh['with_mentor']:>5} with mentor  {sh['with_official_email']:>5} official email")
    if missing:
        lines.append(f"Source specs with no matching file/sheet: {', '.join(missing)}")
    if unmatched:
        lines.append("Sheets with no source spec (not imported; run --draft-spec on the file):")
        lines += [f"  {u}" for u in unmatched]
    reasons = defaultdict(int)
    for e in plan.errors:
        reasons[e.reason.split("(")[0]] += 1
    lines += ["", "Students:",
              f"  rows read                         {s['rows_read']}",
              f"  students to load                  {s['students']}",
              f"    with official email (login)     {s['students_with_official_email']}",
              f"    merged from several sources     {s['students_merged_from_several_sources']}",
              f"  identical duplicate rows merged   {s['duplicate_rows_merged']}",
              f"  graduated cohorts ({alumni:<6})       {s['students_skipped_graduated'] if alumni == 'skip' else 'imported as graduated'}"]
    for k, v in sorted(plan.alumni_skipped.items()):
        lines.append(f"      {k:<26} {v} rows skipped")
    lines += ["", "Mentors and allocations:",
              f"  mentors                           {s['mentors']}",
              f"  allocations                       {s['allocations']}",
              f"    matched by email                {s['mentor_by_email']}",
              f"    matched by exact name           {s['mentor_by_exact_name'] + s['mentor_by_known_mentor']}",
              f"    matched by approved alias       {s['mentor_by_approved_alias']}",
              f"    flagged for review              {s['allocations_needing_review']}",
              f"  unresolved (in errors.csv)        {s['allocations_unresolved']}",
              f"  students with no mentor in source {s['students_without_mentor_in_source']}",
              f"  sources disagree on mentor        {s['sources_disagree_on_mentor']} (higher-priority source used)",
              f"  mentor spellings needing approval {sum(1 for r in plan.review if r.status in ('needs_approval', 'ambiguous_name'))}"]
    lines += ["", f"Rows in errors.csv: {len(plan.errors)}"] + [f"  {k:<46} {v}" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])]
    if load_stats:
        lines += ["", "Database:"] + [f"  {k:<34} {v}" for k, v in load_stats.items()]
    return "\n".join(lines) + "\n"


def uniform_csvs(records: list[Record]) -> dict[str, str]:
    """One standard-layout CSV per source sheet (the old build_uniform_csvs output)."""
    by: dict[str, list[Record]] = defaultdict(list)
    for r in records:
        by[r.source_id].append(r)
    out = {}
    for sid, rs in by.items():
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=CSV_COLUMNS)
        w.writeheader()
        w.writerows(r.as_csv_row() for r in rs)
        out[f"{sid}.csv"] = buf.getvalue()
    return out


def write_reports(out_dir: Path, files: dict[str, str]) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, content in files.items():
        p = out_dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8", newline="")
        written.append(p)
    return written
