"""Removing the synthetic demo dataset.

Every demo row is tagged `is_synthetic=True`. Removing them never touches
institutional rows: a demo department that institutional students, mentors or
subjects have been attached to (for example by an import of a branch whose code
the demo also used) is kept and re-tagged as institutional instead of deleted.
"""
from __future__ import annotations

from sqlalchemy import delete, exists, or_, update
from sqlalchemy.orm import Session

from backend.app.models import DataBatch, Department, Mentor, Student, Subject, User

CONFIRM_PHRASE = "PURGE SYNTHETIC DATA"


def purge_synthetic(db: Session) -> dict[str, int]:
    """Delete every synthetic row. Does not commit."""
    in_use = or_(
        exists().where(Student.department_id == Department.id, Student.is_synthetic.is_(False)),
        exists().where(Mentor.department_id == Department.id, Mentor.is_synthetic.is_(False)),
        exists().where(Subject.department_id == Department.id, Subject.is_synthetic.is_(False)),
    )
    kept = db.execute(update(Department).where(Department.is_synthetic.is_(True), in_use)
                      .values(is_synthetic=False, batch_id=None).execution_options(synchronize_session=False)).rowcount
    counts = {"departments_kept": kept or 0}
    for model in (Student, Mentor, User, Subject, Department):
        counts[model.__tablename__] = db.execute(
            delete(model).where(model.is_synthetic.is_(True)).execution_options(synchronize_session=False)).rowcount or 0
    db.execute(delete(DataBatch).where(DataBatch.kind == "synthetic"))
    return counts
