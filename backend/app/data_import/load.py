"""Plan → database, in the caller's transaction (the caller commits or rolls
back). Every write is an INSERT … ON CONFLICT so re-running the same import
changes nothing, and a blank value never overwrites a stored one.

Order: departments → mentor accounts and profiles → approved aliases →
student accounts → students → allocations → current mentor + capacity."""
from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Optional

from sqlalchemy import case, func, select, update
from sqlalchemy.orm import Session

from backend.app.data_import.pipeline import ErrorRow, Plan
from backend.app.data_import.specs import ImportConfig
from backend.app.models import Allocation, DataBatch, Department, ImportJob, Mentor, MentorAlias, Student, User

CHUNK = 500


@dataclass
class LoadResult:
    stats: dict = field(default_factory=dict)
    errors: list[ErrorRow] = field(default_factory=list)
    batch_id: Optional[int] = None
    job_id: Optional[int] = None


def _insert(db: Session, model):
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:  # pragma: no cover
        raise RuntimeError(f"Unsupported database dialect '{dialect}'")
    return insert(model)


def _chunks(items: list, n: int = CHUNK) -> Iterable[list]:
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _execute_many(db: Session, stmt, rows: list[dict]) -> None:
    for part in _chunks(rows):
        if part:
            db.execute(stmt, part)


def _users_by_email(db: Session, emails: set[str]) -> dict[str, User]:
    out: dict[str, User] = {}
    for part in _chunks(sorted(emails)):
        for u in db.scalars(select(User).where(func.lower(User.email).in_(part))):
            out[u.email.lower()] = u
    return out


def _none(v: str) -> Optional[str]:
    return v or None


def load_plan(db: Session, plan: Plan, cfg: ImportConfig, *, actor_id: Optional[int] = None, label: Optional[str] = None,
              new_aliases: dict[str, str] | None = None, filename: Optional[str] = None, source: str = "cli") -> LoadResult:
    now = datetime.now(timezone.utc)
    res = LoadResult()
    st: Counter = Counter()

    label = label or f"import-{now:%Y%m%d-%H%M%S}"
    if db.scalar(select(DataBatch.id).where(DataBatch.label == label)):
        label = f"{label}-{uuid.uuid4().hex[:6]}"
    batch = DataBatch(label=label[:80], kind="institutional",
                      description=f"Mentor allocation import ({source})")
    db.add(batch)
    db.flush()
    res.batch_id = batch.id

    # departments
    codes = {s.branch for s in plan.students.values()} | {m.department for m in plan.mentors.values() if m.department}
    depts = {d.code.upper(): d for d in db.scalars(select(Department))}
    for code in sorted(codes & set(depts)):
        d = depts[code]
        if d.is_synthetic:  # a demo department with the same code: real data now lives here, so it becomes institutional
            d.is_synthetic, d.batch_id = False, batch.id
            d.name = cfg.departments.get(code, d.name)
            st["departments_adopted_from_demo"] += 1
    for code in sorted(codes - set(depts)):
        d = Department(code=code, name=cfg.departments.get(code, code), batch_id=batch.id)
        db.add(d)
        depts[code] = d
        st["departments_created"] += 1
    db.flush()
    dept_id = {c: d.id for c, d in depts.items()}

    # mentor accounts
    mentor_emails = set(plan.mentors)
    users = _users_by_email(db, mentor_emails)
    blocked: set[str] = set()
    new_users = []
    for e, m in plan.mentors.items():
        u = users.get(e)
        if u is not None and u.role == "student":
            blocked.add(e)
            continue
        new_users.append({"email": u.email if u else e, "full_name": m.full_name, "role": "mentor",
                          "department_id": dept_id.get(m.department), "phone": _none(m.phone), "batch_id": batch.id})
        if u is None:
            st["mentor_accounts_created"] += 1
    if new_users:
        ins = _insert(db, User)
        _execute_many(db, ins.on_conflict_do_update(index_elements=["email"], set_={
            "phone": func.coalesce(User.phone, ins.excluded.phone),
            "department_id": func.coalesce(User.department_id, ins.excluded.department_id),
        }), new_users)
    users = _users_by_email(db, mentor_emails - blocked)
    existing_profiles = {m.user_id: m for m in db.scalars(select(Mentor).where(Mentor.user_id.in_([u.id for u in users.values()])))}
    load_by_email = Counter(s.mentor_email for s in plan.students.values() if s.mentor_email and s.status == "active")
    profiles = []
    for e, u in users.items():
        if u.id in existing_profiles:
            continue
        m = plan.mentors[e]
        dep = dept_id.get(m.department) or u.department_id
        if dep is None:
            blocked.add(e)
            continue
        profiles.append({"user_id": u.id, "department_id": dep, "max_mentees": min(60, max(20, load_by_email[e])), "batch_id": batch.id})
    if profiles:
        _execute_many(db, _insert(db, Mentor).on_conflict_do_nothing(index_elements=["user_id"]), profiles)
        st["mentor_profiles_created"] += len(profiles)
    email_of = {u.id: e for e, u in users.items()}
    mentor_id: dict[str, int] = {}
    for part in _chunks(list(email_of)):
        for mid, uid in db.execute(select(Mentor.id, Mentor.user_id).where(Mentor.user_id.in_(part))):
            mentor_id[email_of[uid]] = mid

    # approved aliases
    alias_rows = [{"alias": k, "mentor_id": mentor_id[e], "approved_by": actor_id, "approved_at": now}
                  for k, e in (new_aliases or {}).items() if e in mentor_id]
    if alias_rows:
        ins = _insert(db, MentorAlias)
        _execute_many(db, ins.on_conflict_do_update(index_elements=["alias"], set_={
            "mentor_id": ins.excluded.mentor_id, "approved_by": ins.excluded.approved_by, "approved_at": ins.excluded.approved_at,
        }), alias_rows)
        st["aliases_saved"] = len(alias_rows)

    # student accounts (only for an official email used by exactly one student)
    official = Counter(s.email_official for s in plan.students.values() if s.email_official)
    student_users = _users_by_email(db, set(official))
    linked = {uid: usn for uid, usn in db.execute(select(Student.user_id, Student.usn).where(Student.user_id.is_not(None)))}
    want_user: dict[str, str] = {}  # prn -> email
    new_users = []
    for s in plan.students.values():
        e = s.email_official
        if not e:
            continue
        rec = s.record or s.allocation_record
        if official[e] > 1:
            res.errors.append(ErrorRow("official_email_shared_by_several_students (no login created)", rec))
            continue
        u = student_users.get(e)
        if u is not None and (u.role != "student" or linked.get(u.id, s.prn) != s.prn):
            res.errors.append(ErrorRow("official_email_belongs_to_another_account (no login created)", rec))
            continue
        want_user[s.prn] = e
        if u is None:
            new_users.append({"email": e, "full_name": s.full_name, "role": "student", "department_id": dept_id[s.branch],
                              "phone": _none(s.phone), "batch_id": batch.id})
    if new_users:
        _execute_many(db, _insert(db, User).on_conflict_do_nothing(index_elements=["email"]), new_users)
        st["student_accounts_created"] = len(new_users)
    student_users = _users_by_email(db, set(want_user.values()))

    # students
    prns = sorted(plan.students)
    existing = set()
    for part in _chunks(prns):
        existing |= set(db.scalars(select(Student.usn).where(Student.usn.in_(part))))
    rows = []
    for prn in prns:
        s = plan.students[prn]
        u = student_users.get(want_user.get(prn, ""))
        rows.append({
            "usn": prn, "full_name": s.full_name, "department_id": dept_id[s.branch], "semester": s.semester,
            "section": _none(s.division[:16]), "roll_no": _none(s.roll_no[:32]), "cohort_year": s.cohort,
            "admission_year": int(s.cohort[:4]), "phone": _none(s.phone), "email_personal": _none(s.email_personal),
            "email_official": _none(s.email_official), "guardian_phone": _none(s.parent_phone),
            "guardian_email": _none(s.parent_email), "status": s.status, "user_id": u.id if u else None, "batch_id": batch.id,
        })
    if rows:
        ins = _insert(db, Student)
        keep = lambda col: func.coalesce(ins.excluded[col], Student.__table__.c[col])  # noqa: E731  never overwrite with blank
        _execute_many(db, ins.on_conflict_do_update(index_elements=["usn"], set_={
            "full_name": ins.excluded.full_name,
            "department_id": ins.excluded.department_id,
            "semester": ins.excluded.semester,
            "cohort_year": ins.excluded.cohort_year,
            "admission_year": keep("admission_year"),
            **{c: keep(c) for c in ("section", "roll_no", "phone", "email_personal", "email_official", "guardian_phone", "guardian_email")},
            "user_id": func.coalesce(Student.__table__.c.user_id, ins.excluded.user_id),
            "status": case((ins.excluded.status == "graduated", "graduated"), else_=Student.__table__.c.status),
            "batch_id": ins.excluded.batch_id,
        }), rows)
    st["students_created"] = len(set(prns) - existing)
    st["students_updated"] = len(set(prns) & existing)
    sid: dict[str, int] = {}
    for part in _chunks(prns):
        sid.update(dict(db.execute(select(Student.usn, Student.id).where(Student.usn.in_(part))).all()))

    # allocations
    alloc_rows = []
    for prn in prns:
        s = plan.students[prn]
        if not s.mentor_email:
            continue
        if s.mentor_email not in mentor_id:
            res.errors.append(ErrorRow("mentor_email_belongs_to_a_student_account (allocation skipped)" if s.mentor_email in blocked
                                       else "mentor_account_not_created (allocation skipped)", s.allocation_record))
            continue
        src = s.allocation_record
        alloc_rows.append({
            "student_id": sid[prn], "mentor_id": mentor_id[s.mentor_email], "academic_year": s.cohort, "method": "import",
            "needs_review": s.needs_review, "allocated_by": actor_id, "started_at": now, "batch_id": batch.id,
            "reason": (f"Imported from {src.source_file} / {src.source_sheet}" if src else "Imported")[:300],
        })
    if alloc_rows:
        ins = _insert(db, Allocation)
        _execute_many(db, ins.on_conflict_do_update(index_elements=["student_id", "academic_year"], set_={
            "mentor_id": ins.excluded.mentor_id, "needs_review": ins.excluded.needs_review, "method": ins.excluded.method,
            "reason": ins.excluded.reason, "batch_id": ins.excluded.batch_id,
        }), alloc_rows)
    st["allocations_upserted"] = len(alloc_rows)

    # current mentor: the imported allocation is current unless the student was
    # re-assigned in the app (an open allocation with no academic_year).
    by_student: dict[int, list[Allocation]] = defaultdict(list)
    ids = [r["student_id"] for r in alloc_rows]
    for part in _chunks(ids):
        for a in db.scalars(select(Allocation).where(Allocation.student_id.in_(part))):
            by_student[a.student_id].append(a)
    student_updates, alloc_updates = [], []
    graduated = {sid[p] for p, s in plan.students.items() if s.status == "graduated"}
    for r in alloc_rows:
        sid_, allocs = r["student_id"], by_student[r["student_id"]]
        imp = next(a for a in allocs if a.academic_year == r["academic_year"])
        app_open = [a for a in allocs if a.academic_year is None and a.ended_at is None]
        if sid_ in graduated:
            if imp.ended_at is None:
                alloc_updates.append({"id": imp.id, "ended_at": now})
            student_updates.append({"id": sid_, "mentor_id": None})
            continue
        if app_open:
            st["kept_app_reassignments"] += 1
            if imp.ended_at is None:
                alloc_updates.append({"id": imp.id, "ended_at": min(a.started_at for a in app_open)})
            continue
        if imp.ended_at is not None:
            alloc_updates.append({"id": imp.id, "ended_at": None})
        for a in allocs:
            if a is not imp and a.ended_at is None:
                alloc_updates.append({"id": a.id, "ended_at": now})
        student_updates.append({"id": sid_, "mentor_id": r["mentor_id"]})
    if alloc_updates:
        db.execute(update(Allocation), alloc_updates)
    if student_updates:
        db.execute(update(Student), student_updates)

    # capacity: never below the real load (the column allows at most 60)
    touched = sorted(set(mentor_id.values()))
    loads = dict(db.execute(select(Student.mentor_id, func.count(Student.id)).where(Student.mentor_id.in_(touched), Student.status == "active")
                            .group_by(Student.mentor_id)).all()) if touched else {}
    cap_updates = []
    for m in db.scalars(select(Mentor).where(Mentor.id.in_(touched))) if touched else []:
        need = loads.get(m.id, 0)
        if need > m.max_mentees:
            cap_updates.append({"id": m.id, "max_mentees": min(60, need)})
            if need > 60:
                st["mentors_over_60_mentees"] += 1
    if cap_updates:
        db.execute(update(Mentor), cap_updates)
        st["mentor_capacities_raised"] = len(cap_updates)

    all_errors = plan.errors + res.errors
    job = ImportJob(kind="mentor_allocation", filename=(filename or "")[:255] or None, source=source,
                    row_count=plan.stats["rows_read"], success_count=len(prns),
                    error_log=[{"row": e.record.source_row if e.record else 0, "column": e.record.source_sheet if e.record else "",
                                "reason": e.reason.split("(")[0]} for e in all_errors[:500]],  # no names/PRNs in the log
                    status="completed" if not all_errors else "partial", created_by=actor_id)
    db.add(job)
    db.flush()
    res.job_id = job.id
    res.stats = dict(st)
    return res


def known_mentors(db: Session) -> dict[str, str]:
    """{lower email: full name} for every existing mentor profile."""
    return {e.lower(): n for e, n in db.execute(select(User.email, User.full_name).join(Mentor, Mentor.user_id == User.id))}


def stored_aliases(db: Session) -> dict[str, str]:
    """{alias key: lower mentor email} from mentor_aliases."""
    return {a: e.lower() for a, e in db.execute(
        select(MentorAlias.alias, User.email).join(Mentor, Mentor.id == MentorAlias.mentor_id).join(User, User.id == Mentor.user_id))}


def existing_departments(db: Session) -> set[str]:
    return {c.upper() for c in db.scalars(select(Department.code))}
