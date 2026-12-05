# Data import: students, mentors and allocations

One pipeline loads student profiles, mentor accounts and mentor allocations from
spreadsheets (`.xlsx`, `.xls`, `.csv`). It is used by the CLI for bulk loads and by
the **Data & reports → Mentor allocation sheets** page for routine uploads.

Code: `backend/app/data_import/`. Configuration: `backend/app/data_import/sources/*.toml`.

## How it works

1. **Read**: each sheet becomes a grid, with merged cells copied into every cell they cover.
2. **Locate columns**: a `[[source]]` block in the config names the file, sheet, branch,
   intake cohort and column letters. A sheet with no block can have its columns
   **detected from the header text** (keywords in `[detect]`), including two-row headers,
   names split over several columns, mentor "blob" cells, and headers that don't match
   their contents (an "email" column with no emails is not treated as one).
3. **Standard records**: every sheet becomes the same record layout; anything odd is noted.
4. **Validate and quarantine** (rows go to `errors.csv` with a `reason`):
   missing/invalid PRN, PRN in two branches or cohorts, the same PRN twice in a sheet
   with different details (identical duplicates are merged), no name in any source.
5. **Graduated cohorts**: cohort year + `program_years` decide it (lateral entrants join
   in year two). `--alumni skip` (default) leaves them out; `import` loads them as
   `graduated`, without parent contacts, with their allocation closed.
6. **Merge**: the same student in several sources is merged by `[merge]` priorities per
   field group (`allocation`, `identity`, `contact`). The mentor comes from one source as a
   whole. A blank value never overwrites a filled one.
7. **Mentors**: by email on the row first, then an approved alias, then the exact cleaned
   name when that spelling was seen with exactly one email. Spelling variants are never
   matched automatically: they are *suggested* in `mentors_review.csv` for a person to
   approve, because the mentor email decides who gets mentor access on first sign-in.
   Notes typed into mentor cells ("Newly Assigned Mentor: …", "Previous Mentor …",
   "OLD MENTOR … NEW MENTOR …") are removed, so only the current mentor's name is kept.
   A new mentor account is named after the spelling that agrees with its email: a sheet
   typo gives way to the email's spelling, and a fuller name with a middle name is kept.
8. **Load**: one transaction, `INSERT … ON CONFLICT`, in dependency order. Re-running the
   same files changes nothing. Existing accounts keep their role and name. A student
   re-assigned in the app keeps that mentor when the import is re-run.

Departments: a branch code with no department creates one. If the demo data has a
department with the same code, the import takes it over and tags it institutional, so
removing the demo data later (Data & reports → *Remove demo data*) keeps it.

Accounts: a mentor gets a `users` row (role `mentor`) from their email. A student gets one
only with an official email (`official_email_domain`); others are loaded without an account
and link later.

## CLI

```bash
# dry run: reads files, writes reports to data/import_out/, no database connection
python -m backend.scripts.import_data data/ --dry-run

# load (the target must always be named explicitly; you are asked to confirm the host)
python -m backend.scripts.import_data data/ --database-url "<dev database URL>"
```

Options: `--alumni skip|import`, `--approvals FILE` (default `data/mentors_approved.csv`),
`--config FILE` (repeatable), `--out DIR`, `--today YYYY-MM-DD` (semester calculation),
`--write-uniform` (one standard CSV per sheet), `--draft-spec` (write config drafts for
sheets no source describes, then stop).

Run order: dry run → review → dev Supabase → production (never without sign-off). Run the
migration first (`alembic upgrade head`, direct connection or session pooler).

### Approving mentor spellings

1. Open `data/import_out/mentors_review.csv`. Rows with status `needs_approval` or
   `ambiguous_name` are unmatched spellings; `suggested_email` is a proposal, not a match.
2. Set `approve` to `yes` (and `approved_email` if the suggestion is wrong or missing).
3. Save the approved rows as `data/mentors_approved.csv` and dry-run again.
4. On a real run, approvals are stored in `mentor_aliases` and reused automatically.

In the app, the same happens in the upload preview: accept a suggestion or type an email,
preview again, then import.

## Adding a new sheet or file

* **Same layout as a configured one**: nothing to do if the file name and sheet match.
* **New layout**: run `--draft-spec`, fill in `branch` and `cohort`, check the column
  letters, and add the block to a config TOML. Or upload it in the app: choose the branch
  and cohort and the columns are detected; check the detection notes in the preview.

## Personal data

`errors.csv` and `mentors_review.csv` contain student and mentor details because they go
back to coordinators. They are written under `data/`, which git ignores. Logs, the summary
and `import_jobs.error_log` hold counts, sheet names and row numbers only. Tests use
synthetic data.
