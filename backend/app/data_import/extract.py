"""Sheet → standard records. One `Record` per student row, whatever the layout
of the source; anything odd is written to `notes`, nothing is dropped silently."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Optional

from backend.app.data_import.normalize import (
    MentorInfo,
    clean_mentor_names,
    clean_name,
    names_match,
    norm_phone,
    norm_prn,
    parse_blob,
    parse_email_field,
    txt,
)
from backend.app.data_import.readers import Workbook
from backend.app.data_import.specs import ImportConfig, SourceSpec, col_index, file_key

CSV_COLUMNS = [
    "prn", "student_name", "branch", "academic_year", "division", "roll_no",
    "student_phone", "student_email_personal", "student_email_official",
    "parent_phone", "parent_email", "mentor_name", "mentor_email", "mentor_phone",
    "source_file", "source_sheet", "source_row", "notes",
]


@dataclass
class Record:
    prn: str
    student_name: str
    branch: str
    cohort: str
    division: str = ""
    roll_no: str = ""
    student_phone: str = ""
    student_email_personal: str = ""
    student_email_official: str = ""
    parent_phone: str = ""
    parent_email: str = ""
    mentor_names: list[str] = field(default_factory=list)
    mentor_email: str = ""
    mentor_phone: str = ""
    source_id: str = ""
    tag: str = ""
    entry: str = "regular"
    alumni_override: Optional[bool] = None
    source_file: str = ""
    source_sheet: str = ""
    source_row: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def mentor_name(self) -> str:
        return " / ".join(self.mentor_names)

    def note(self, n: str) -> None:
        if n and n not in self.notes:
            self.notes.append(n)

    def has_note(self, prefix: str) -> bool:
        return any(n.startswith(prefix) for n in self.notes)

    def as_csv_row(self) -> dict:
        return {
            "prn": self.prn, "student_name": self.student_name, "branch": self.branch, "academic_year": self.cohort,
            "division": self.division, "roll_no": self.roll_no, "student_phone": self.student_phone,
            "student_email_personal": self.student_email_personal, "student_email_official": self.student_email_official,
            "parent_phone": self.parent_phone, "parent_email": self.parent_email, "mentor_name": self.mentor_name,
            "mentor_email": self.mentor_email, "mentor_phone": self.mentor_phone, "source_file": self.source_file,
            "source_sheet": self.source_sheet, "source_row": self.source_row, "notes": "; ".join(self.notes),
        }


def _mentor_from_columns(spec: SourceSpec, g) -> MentorInfo:
    info = MentorInfo()
    for c in spec.cols("mentor_name"):
        names = clean_mentor_names(txt(g(c)))
        if names:
            info.names = names
            break
    if not info.names and spec.cols("mentor_name_parts"):
        info.names = clean_mentor_names(" ".join(txt(g(c)) for c in spec.cols("mentor_name_parts")))
    for c in spec.cols("mentor_email"):
        found, flag = parse_email_field(g(c))
        if flag:
            info.flags.append(f"mentor_email:{flag}")
        if found:
            info.email = found[0]
            break
    for c in spec.cols("mentor_phone"):
        d, flag = norm_phone(g(c))
        if d:
            info.phone = d
            if flag:
                info.flags.append(f"mentor_phone:{flag}")
            break
    return info


def _positional(spec: SourceSpec, grid: list[list]):
    """Mentor text sits on the LAST row of each block: every student takes the
    nearest mentor block at/below their row. 'ALLOCATED SERIAL NUMBERS a-b' in
    the text is used only to cross-check, and disagreements are flagged."""
    col = spec.col("mentor_blob")
    first = spec.first_row or 0
    blob_rows = [i for i in range(first, len(grid)) if col < len(grid[i]) and txt(grid[i][col])]
    infos = {i: parse_blob(grid[i][col]) for i in blob_rows}
    coverage: dict[int, list[str]] = defaultdict(list)
    for i in blob_rows:
        nm = " / ".join(infos[i].names)
        for a, b in infos[i].ranges:
            for s in range(a, b + 1):
                coverage[s].append(nm)
    return blob_rows, infos, coverage


def extract_sheet(spec: SourceSpec, grid: list[list], source_file: str, cfg: ImportConfig) -> list[Record]:
    out: list[Record] = []
    first = spec.first_row or 0
    prev: Optional[MentorInfo] = None
    pos = _positional(spec, grid) if spec.positional_blob and spec.col("mentor_blob") is not None else None
    domain = "@" + cfg.official_domain
    for i in range(first, len(grid)):
        r = grid[i]

        def g(c):
            return r[c] if (c is not None and c < len(r)) else None

        prn_raw = txt(g(spec.col("prn")))
        prn = norm_prn(g(spec.col("prn")), cfg.prn_digits)
        name = clean_name(" ".join(txt(g(c)) for c in spec.cols("student_name")), spec.surname_first)
        if not prn and not name:
            continue
        if name.lower() in ("total", "grand total"):
            continue
        if not prn and len(name.split()) > 6:  # a comment/footer line, not a student
            continue
        rec = Record(
            prn=prn, student_name=name,
            branch=(spec.branch or txt(g(spec.col("branch")))).upper(),
            cohort=spec.cohort or txt(g(spec.col("cohort"))),
            source_id=spec.id, tag=spec.tag, entry=spec.entry, alumni_override=spec.alumni,
            source_file=source_file, source_sheet=spec.sheet.strip(), source_row=i + 1,
        )
        if spec.note:
            rec.note(spec.note)
        if not prn:
            rec.note(f"invalid_or_missing_prn:{prn_raw[:20]}" if prn_raw else "missing_prn")
        elif re.fullmatch(r"\d{4}-\d{2}", rec.cohort) and 2000 + int(prn[4:6]) != int(rec.cohort[:4]):
            rec.note(f"prn_year_mismatch(prn_says_20{prn[4:6]})")

        rec.division = txt(g(spec.col("division")))
        rec.roll_no = txt(g(spec.col("roll_no")))
        rec.student_phone, f1 = norm_phone(g(spec.col("student_phone")))
        rec.parent_phone, f2 = norm_phone(g(spec.col("parent_phone")))
        if f1:
            rec.note(f"student_phone:{f1}")
        if f2:
            rec.note(f"parent_phone:{f2}")
        for c in spec.cols("student_email"):
            found, flag = parse_email_field(g(c))
            if flag == "malformed":
                rec.note("student_email:malformed")
            for e in found:
                if e.endswith(domain):
                    rec.student_email_official = rec.student_email_official or e
                else:
                    rec.student_email_personal = rec.student_email_personal or e
        for c in spec.cols("parent_email"):
            found, flag = parse_email_field(g(c))
            if flag == "malformed":
                rec.note("parent_email:malformed")
            if found and not rec.parent_email:
                rec.parent_email = found[0]

        if pos is not None:
            blob_rows, infos, coverage = pos
            nxt = next((b for b in blob_rows if b >= i), None)
            info = infos[nxt].copy() if nxt is not None else MentorInfo()
            if nxt is None:
                rec.note("no_mentor_block")
            elif spec.col("serial") is not None:
                try:
                    serial = int(float(g(spec.col("serial"))))
                except (TypeError, ValueError):
                    serial = None
                if serial is not None:
                    cov = sorted(set(coverage.get(serial, [])))
                    mine = " / ".join(info.names)
                    if len(cov) != 1 or not names_match(mine, cov[0]):
                        rec.note("serial_range_conflict(text_says:" + (" | ".join(cov) or "nothing") + ")")
        elif spec.col("mentor_blob") is not None:
            info = parse_blob(g(spec.col("mentor_blob")))
        else:
            info = _mentor_from_columns(spec, g)
            # some sheets fill mentor phone/email only on the first row of a block
            if prev and info.names and info.names == prev.names:
                info.email = info.email or prev.email
                info.phone = info.phone or prev.phone
            prev = info
        rec.mentor_names, rec.mentor_email, rec.mentor_phone = info.names, info.email, info.phone
        if len(info.names) > 1:
            rec.note("multiple_mentors")
        for f in info.flags:
            rec.note(f)
        if info.email and not info.names:
            rec.note("mentor_email_without_name")
        out.append(rec)

    counts = Counter(x.prn for x in out if x.prn)
    for x in out:
        if x.prn and counts[x.prn] > 1:
            x.note("duplicate_prn_in_sheet")
    return out


def _enrich_mentor_contact(records: list[Record], grid: list[list], name_col: int, contact_col: int) -> None:
    """Fill mentor phone (and note a cabin/room) from a second sheet that lists
    students by name with "phone & location" contact text."""
    key = lambda s: re.sub(r"\s+", " ", txt(s)).lower()  # noqa: E731
    lookup = {}
    for r in grid[1:]:
        n = key(r[name_col] if len(r) > name_col else None)
        contact = r[contact_col] if len(r) > contact_col else None
        if n and contact:
            lookup[n] = txt(contact)
    for x in records:
        c = lookup.get(key(x.student_name))
        if not c:
            continue
        phone, _ = norm_phone(c.split("&")[0])
        if phone and not x.mentor_phone:
            x.mentor_phone = phone
        if "&" in c:
            loc = c.split("&", 1)[1].strip().replace(" ", "")
            if loc:
                x.note(f"mentor_location={loc}")


ENRICHERS = {"mentor_contact_by_student_name": _enrich_mentor_contact}


@dataclass
class ExtractResult:
    records: list[Record]
    sheets: list[dict]  # per-sheet counts for the report
    unmatched: list[str]  # "file :: sheet" with no source spec
    missing: list[str]  # specs whose file/sheet was not provided


def match_workbook(spec: SourceSpec, books: dict[str, Workbook]) -> Optional[tuple[str, Workbook]]:
    for name, wb in books.items():
        if spec.file and spec.file not in file_key(name):
            continue
        if wb.find_sheet(spec.sheet) is not None:
            return name, wb
    return None


def extract_all(books: dict[str, Workbook], cfg: ImportConfig, sources: list[SourceSpec] | None = None) -> ExtractResult:
    """Run every source spec that matches one of the given workbooks."""
    sources = cfg.sources if sources is None else sources
    records: list[Record] = []
    sheets, missing, used = [], [], set()
    for spec in sources:
        hit = match_workbook(spec, books)
        if hit is None:
            missing.append(spec.id)
            continue
        name, wb = hit
        sheet = wb.find_sheet(spec.sheet)
        used.add((name, sheet))
        recs = extract_sheet(spec, wb.grid(sheet), name, cfg)
        if spec.enrich:
            e = spec.enrich
            fn = ENRICHERS.get(e.get("type", ""))
            if fn is None:
                raise ValueError(f"Source {spec.id}: unknown enrich type '{e.get('type')}'")
            src = next(((n, w) for n, w in books.items() if e["file"] in file_key(n) and w.find_sheet(e["sheet"])), None)
            if src is not None:
                used.add((src[0], src[1].find_sheet(e["sheet"])))
                fn(recs, src[1].grid(src[1].find_sheet(e["sheet"])), col_index(e["name_col"]), col_index(e["contact_col"]))
        records += recs
        sheets.append({"source": spec.id, "display": spec.display, "file": name, "sheet": sheet, "rows": len(recs),
                       "valid_prn": sum(1 for r in recs if r.prn), "with_mentor": sum(1 for r in recs if r.mentor_names or r.mentor_email),
                       "with_official_email": sum(1 for r in recs if r.student_email_official)})
    unmatched = [f"{n} :: {s}" for n, wb in books.items() for s in wb.sheet_names if (n, s) not in used]
    return ExtractResult(records, sheets, unmatched, missing)
