"""Generalised import of student profiles, mentors and mentor allocations
from spreadsheets (xlsx / xls / csv).

    readers   → sheets as grids (merged cells expanded)
    specs     → TOML config: where each sheet's columns are, or detect them
    extract   → one standard Record per student row
    pipeline  → validate, quarantine, merge sources, semester/status, mentors
    load      → idempotent upserts in one transaction
    reports   → errors.csv, mentors_review.csv, summary.txt

Used by `python -m backend.scripts.import_data` and the admin upload API."""
