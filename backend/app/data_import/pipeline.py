"""Records → an import plan. Pure: no database access, so it is shared by
`--dry-run`, the real CLI run and the admin upload preview.

Steps: validate/quarantine → drop or mark graduated cohorts → merge each
student's rows across sources by the [merge] rules → work out semester and
status → resolve mentors."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from backend.app.data_import.extract import Record
from backend.app.data_import.mentors import MentorPlan, MentorRef, MentorResolver, ReviewRow, Resolution
from backend.app.data_import.normalize import name_key
from backend.app.data_import.specs import ImportConfig

COHORT_RE = re.compile(r"^(\d{4})-(\d{2})$")
REVIEW_FLAGS = ("serial_range_conflict", "multiple_mentors")


@dataclass
class ErrorRow:
    reason: str
    record: Record


@dataclass
class StudentPlan:
    prn: str
    full_name: str
    branch: str
    cohort: str
    entry: str
    semester: int
    status: str  # active | graduated
    division: str = ""
    roll_no: str = ""
    phone: str = ""
    email_personal: str = ""
    email_official: str = ""
    parent_phone: str = ""
    parent_email: str = ""
    mentor_email: Optional[str] = None
    mentor_method: str = "none"
    needs_review: bool = False
    extra_mentors: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    allocation_record: Optional[Record] = None
    record: Optional[Record] = None  # highest-priority source row, for reports


@dataclass
class Plan:
    students: dict[str, StudentPlan]
    mentors: dict[str, MentorPlan]
    errors: list[ErrorRow]
    review: list[ReviewRow]
    aliases: dict[str, str]  # approved aliases in force for this run {name_key: email}
    stats: Counter
    alumni_skipped: Counter  # per source display


def academic_position(cohort: str, entry: str, today: date, years: dict[str, int]) -> tuple[int, str]:
    """(semester, status) for an intake cohort on a given day. The academic year
    starts in July; July-December is the odd semester."""
    start = int(COHORT_RE.match(cohort).group(1))
    cur = today.year if today.month >= 7 else today.year - 1
    elapsed = cur - start
    if elapsed >= years.get(entry, years.get("regular", 4)):
        return 8, "graduated"
    year_idx = max(0, elapsed + (1 if entry == "lateral" else 0))
    sem = year_idx * 2 + (1 if today.month >= 7 else 2)
    return max(1, min(sem, 8)), "active"


def _priority(cfg: ImportConfig, group: str, order: dict[str, int]):
    ranks = cfg.merge.get(group, [])

    def key(r: Record):
        return (ranks.index(r.tag) if r.tag in ranks else len(ranks), order[r.source_id], r.source_row)
    return key


def _first(records: list[Record], attr: str) -> str:
    return next((getattr(r, attr) for r in records if getattr(r, attr)), "")


def _signature(r: Record) -> tuple:
    return (r.student_name.lower(), r.mentor_name.lower(), r.mentor_email, r.division, r.roll_no, r.student_phone,
            r.student_email_personal, r.student_email_official, r.parent_phone, r.parent_email)


def build_plan(records: list[Record], cfg: ImportConfig, *, today: Optional[date] = None, alumni: str = "skip",
               known_departments: set[str] | None = None, known_mentors: dict[str, str] | None = None,
               aliases: dict[str, str] | None = None) -> Plan:
    today = today or date.today()
    if alumni not in ("skip", "import"):
        raise ValueError("alumni must be 'skip' or 'import'")
    departments = {d.upper() for d in (known_departments or set())} | {d.upper() for d in cfg.departments}
    stats: Counter = Counter()
    errors: list[ErrorRow] = []
    alumni_skipped: Counter = Counter()
    order = {}
    for r in records:
        order.setdefault(r.source_id, len(order))
    stats["rows_read"] = len(records)

    def skipped_graduate(r: Record) -> bool:
        if alumni != "skip" or not COHORT_RE.match(r.cohort or ""):
            return False
        if r.alumni_override is not None:
            return r.alumni_override
        return academic_position(r.cohort, r.entry, today, cfg.program_years)[1] == "graduated"

    # 1. row-level checks (rows of skipped graduated cohorts are not reported)
    by_prn: dict[str, list[Record]] = defaultdict(list)
    for r in records:
        reason = None
        if not r.prn:
            reason = "missing_or_invalid_prn"
        elif not COHORT_RE.match(r.cohort or ""):
            reason = "missing_or_invalid_cohort"
        elif r.branch not in departments:
            reason = f"unknown_branch:{r.branch or 'blank'}"
        if reason is None:
            by_prn[r.prn].append(r)
        elif skipped_graduate(r):
            alumni_skipped[f"{r.branch} {r.cohort}"] += 1
        else:
            errors.append(ErrorRow(reason, r))

    # 2. PRN-level checks
    groups: dict[str, list[Record]] = {}
    for prn, rows in by_prn.items():
        homes = sorted({(r.branch, r.cohort) for r in rows})
        if all(skipped_graduate(r) for r in rows) and (len(homes) > 1 or len(rows) > len({r.source_id for r in rows})):
            for r in rows:  # a problem confined to skipped graduated cohorts is not worth reporting
                alumni_skipped[f"{r.branch} {r.cohort}"] += 1
            stats["students_skipped_graduated"] += 1
            continue
        if not any(r.student_name for r in rows):
            if not all(skipped_graduate(r) for r in rows):
                errors += [ErrorRow("missing_student_name", r) for r in rows]
            continue
        if len(homes) > 1:
            reason = "prn_in_multiple_branches_or_years(" + " | ".join(f"{b} {c}" for b, c in homes) + ")"
            errors += [ErrorRow(reason, r) for r in rows]
            continue
        conflict = False
        kept: list[Record] = []
        per_sheet: dict[str, list[Record]] = defaultdict(list)
        for r in rows:
            per_sheet[r.source_id].append(r)
        for sid, rs in per_sheet.items():
            if len(rs) > 1:
                if len({_signature(x) for x in rs}) == 1:
                    stats["duplicate_rows_merged"] += len(rs) - 1
                    kept.append(rs[0])
                else:
                    conflict = True
            else:
                kept.append(rs[0])
        if conflict:
            errors += [ErrorRow("duplicate_prn_in_sheet_with_different_details", r) for r in rows]
            continue
        groups[prn] = kept

    # 3. graduated cohorts
    students: dict[str, StudentPlan] = {}
    for prn, rows in groups.items():
        entry = "lateral" if any(r.entry == "lateral" for r in rows) else "regular"
        cohort = rows[0].cohort
        semester, status = academic_position(cohort, entry, today, cfg.program_years)
        override = next((r.alumni_override for r in rows if r.alumni_override is not None), None)
        if override is not None:
            status = "graduated" if override else "active"
        if status == "graduated" and alumni == "skip":
            for r in rows:
                alumni_skipped[f"{r.branch} {r.cohort}"] += 1
            stats["students_skipped_graduated"] += 1
            continue

        # 4. merge across sources
        ident = sorted(rows, key=_priority(cfg, "identity", order))
        contact = sorted(rows, key=_priority(cfg, "contact", order))
        alloc = sorted(rows, key=_priority(cfg, "allocation", order))
        sp = StudentPlan(
            prn=prn, full_name=_first(ident, "student_name"), branch=rows[0].branch, cohort=cohort, entry=entry,
            semester=semester, status=status,
            division=_first(ident, "division"), roll_no=_first(ident, "roll_no"),
            phone=_first(contact, "student_phone"), email_personal=_first(contact, "student_email_personal"),
            email_official=_first(contact, "student_email_official"),
            parent_phone="" if status == "graduated" else _first(contact, "parent_phone"),
            parent_email="" if status == "graduated" else _first(contact, "parent_email"),
            sources=[r.source_id for r in rows], record=ident[0],
        )
        src = next((r for r in alloc if r.mentor_names or r.mentor_email), None)
        if src is not None:
            sp.allocation_record = src
            sp.extra_mentors = src.mentor_names[1:]
            sp.needs_review = any(src.has_note(f) for f in REVIEW_FLAGS)
            others = {(name_key(r.mentor_names[0]) if r.mentor_names else "", r.mentor_email)
                      for r in alloc if r is not src and (r.mentor_names or r.mentor_email)}
            mine = (name_key(src.mentor_names[0]) if src.mentor_names else "", src.mentor_email)
            if any((o[1] and mine[1] and o[1] != mine[1]) or (not (o[1] and mine[1]) and o[0] and mine[0] and o[0] != mine[0]) for o in others):
                sp.notes.append("sources_disagree_on_mentor")
                stats["sources_disagree_on_mentor"] += 1
        sp.notes += list(dict.fromkeys(n for r in rows for n in r.notes))
        if len(rows) > 1:
            stats["students_merged_from_several_sources"] += 1
        students[prn] = sp

    # 5. mentors
    with_ref = [s for s in students.values() if s.allocation_record is not None]
    refs = [MentorRef(s.allocation_record.mentor_names, s.allocation_record.mentor_email, s.allocation_record.mentor_phone,
                      s.branch, multiple=len(s.allocation_record.mentor_names) > 1) for s in with_ref]
    resolver = MentorResolver(refs, known=known_mentors, aliases=aliases, official_domain=cfg.official_domain)
    results, mentors, review = resolver.run()
    for s, res in zip(with_ref, results):
        s.mentor_method = res.method
        if res.email:
            s.mentor_email = res.email
            stats[f"mentor_by_{res.method}"] += 1
        else:
            reason = "mentor_name_matches_several_emails" if res.method == "ambiguous" else "mentor_unresolved"
            errors.append(ErrorRow(reason, s.allocation_record))
            stats["allocations_unresolved"] += 1
    stats["students_without_mentor_in_source"] = sum(1 for s in students.values() if s.allocation_record is None)
    stats["students"] = len(students)
    stats["students_with_official_email"] = sum(1 for s in students.values() if s.email_official)
    stats["allocations"] = sum(1 for s in students.values() if s.mentor_email)
    stats["allocations_needing_review"] = sum(1 for s in students.values() if s.mentor_email and s.needs_review)
    stats["mentors"] = len(mentors)
    stats["error_rows"] = len(errors)
    return Plan(students, mentors, errors, review, dict(aliases or {}), stats, alumni_skipped)
