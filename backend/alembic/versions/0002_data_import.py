"""data import: students without accounts, import allocations, mentor aliases

Revision ID: 0002_data_import
Revises: 0001_core
Create Date: 2026-12-05

* students: user_id becomes nullable (students without an official email have
  no sign-in account yet); name and contact details move onto the row.
* allocations: academic_year + needs_review, unique (student_id, academic_year)
  so imports can upsert. App-made allocations keep academic_year NULL.
* mentor_aliases: approved name spellings used to resolve mentors.
* Row-level security on the tables this touches (Postgres only).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002_data_import"
down_revision: Union[str, None] = "0001_core"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

RLS_TABLES = ("users", "students", "mentors", "allocations", "mentor_aliases")


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    with op.batch_alter_table("students") as b:
        b.add_column(sa.Column("full_name", sa.String(length=160), nullable=True))
        b.add_column(sa.Column("roll_no", sa.String(length=32), nullable=True))
        b.add_column(sa.Column("cohort_year", sa.String(length=9), nullable=True))
        b.add_column(sa.Column("phone", sa.String(length=32), nullable=True))
        b.add_column(sa.Column("email_personal", sa.String(length=255), nullable=True))
        b.add_column(sa.Column("email_official", sa.String(length=255), nullable=True))
        b.alter_column("section", existing_type=sa.String(length=4), type_=sa.String(length=16), existing_nullable=True)
        b.alter_column("user_id", existing_type=sa.Integer(), nullable=True)

    # Backfill name, phone and sign-in email for existing students from their accounts.
    op.execute(
        "UPDATE students SET full_name = (SELECT u.full_name FROM users u WHERE u.id = students.user_id), "
        "phone = (SELECT u.phone FROM users u WHERE u.id = students.user_id), "
        "email_official = (SELECT lower(u.email) FROM users u WHERE u.id = students.user_id)"
    )
    with op.batch_alter_table("students") as b:
        b.alter_column("full_name", existing_type=sa.String(length=160), nullable=False)

    with op.batch_alter_table("allocations") as b:
        b.add_column(sa.Column("academic_year", sa.String(length=9), nullable=True))
        b.add_column(sa.Column("needs_review", sa.Boolean(), server_default=sa.false(), nullable=False))
        b.create_unique_constraint("uq_allocations_student_academic_year", ["student_id", "academic_year"])

    op.create_table(
        "mentor_aliases",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("alias", sa.String(length=160), nullable=False),
        sa.Column("mentor_id", sa.Integer(), nullable=False),
        sa.Column("approved_by", sa.Integer(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["mentor_id"], ["mentors.id"], name=op.f("fk_mentor_aliases_mentor_id_mentors"), ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["approved_by"], ["users.id"], name=op.f("fk_mentor_aliases_approved_by_users"), ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mentor_aliases")),
        sa.UniqueConstraint("alias", name=op.f("uq_mentor_aliases_alias")),
    )
    op.create_index(op.f("ix_mentor_aliases_mentor_id"), "mentor_aliases", ["mentor_id"], unique=False)

    if is_pg:
        # Deny-by-default for the Supabase REST roles; the API connects as the
        # table owner, which RLS does not restrict.
        for t in RLS_TABLES:
            op.execute(f'ALTER TABLE public."{t}" ENABLE ROW LEVEL SECURITY')


def downgrade() -> None:
    bind = op.get_bind()
    orphans = bind.execute(sa.text("SELECT count(*) FROM students WHERE user_id IS NULL")).scalar()
    if orphans:
        raise RuntimeError(
            f"{orphans} students have no user account; 0001 requires one. "
            "Remove or provision them before downgrading."
        )

    op.drop_index(op.f("ix_mentor_aliases_mentor_id"), table_name="mentor_aliases")
    op.drop_table("mentor_aliases")

    with op.batch_alter_table("allocations") as b:
        b.drop_constraint("uq_allocations_student_academic_year", type_="unique")
        b.drop_column("needs_review")
        b.drop_column("academic_year")

    with op.batch_alter_table("students") as b:
        b.alter_column("user_id", existing_type=sa.Integer(), nullable=False)
        b.alter_column("section", existing_type=sa.String(length=16), type_=sa.String(length=4), existing_nullable=True)
        b.drop_column("email_official")
        b.drop_column("email_personal")
        b.drop_column("phone")
        b.drop_column("cohort_year")
        b.drop_column("roll_no")
        b.drop_column("full_name")
    # RLS is left enabled on the remaining tables: it is harmless and the ops
    # endpoint enables it on every table anyway.
