"""Import configuration: institution settings, merge rules, header-detection
keywords and per-sheet source specs, loaded from TOML (see sources/*.toml).

A source spec says where a sheet lives (file-name fragment + sheet name), what
it is about (branch, cohort, entry type) and where its columns are. Columns can
be given as Excel letters, or left out entirely: the layout is then detected
from the header text using the `[detect]` keywords."""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from backend.app.data_import.normalize import looks_like_blob, norm_prn, txt

SOURCES_DIR = Path(__file__).with_name("sources")

SINGLE = ("prn", "division", "roll_no", "student_phone", "parent_phone", "mentor_blob", "serial", "branch", "cohort")
MULTI = ("student_name", "student_email", "parent_email", "mentor_name", "mentor_name_parts", "mentor_email", "mentor_phone")
COLUMN_FIELDS = SINGLE + MULTI


def col_index(ref: str) -> int:
    ref = ref.strip().upper()
    if not re.fullmatch(r"[A-Z]{1,3}", ref):
        raise ValueError(f"Column reference '{ref}' must be an Excel column letter such as 'E'")
    n = 0
    for ch in ref:
        n = n * 26 + ord(ch) - 64
    return n - 1


def col_letter(idx: int) -> str:
    s, n = "", idx + 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


@dataclass
class SourceSpec:
    id: str
    sheet: str
    file: str = ""  # lower-case letters+digits fragment of the file name; "" matches any file
    branch: Optional[str] = None
    cohort: Optional[str] = None  # intake cohort, e.g. "2023-24"
    tag: str = ""  # source label used by merge rules, e.g. "ALLfile"
    entry: str = "regular"  # regular | lateral
    label: str = ""
    first_row: Optional[int] = None  # 0-based index of the first data row
    columns: dict[str, list[int]] = field(default_factory=dict)
    surname_first: bool = False
    positional_blob: bool = False
    note: str = ""
    alumni: Optional[bool] = None  # override the cohort-based graduated rule
    enrich: Optional[dict] = None
    detected: bool = False

    def col(self, name: str) -> Optional[int]:
        v = self.columns.get(name)
        return v[0] if v else None

    def cols(self, name: str) -> list[int]:
        return self.columns.get(name, [])

    @property
    def display(self) -> str:
        bits = [self.branch or "?", self.cohort or "?"] + ([self.label] if self.label else []) + ([self.tag] if self.tag else [])
        return " ".join(bits)


@dataclass
class ImportConfig:
    official_domain: str = "mitwpu.edu.in"
    prn_digits: int = 10
    program_years: dict[str, int] = field(default_factory=lambda: {"regular": 4, "lateral": 3})
    departments: dict[str, str] = field(default_factory=dict)
    merge: dict[str, list[str]] = field(default_factory=dict)
    detect: dict[str, list[str]] = field(default_factory=dict)
    sources: list[SourceSpec] = field(default_factory=list)


DEFAULT_DETECT = {
    "prn": ["prn", "enrol", "enrollment", "registration no", "reg no", "student id", "student code"],
    "roll_no": ["roll"],
    "division": ["div", "division", "section"],
    "serial": ["sr", "sr no", "s no", "sl no", "serial", "serial no"],
    "name": ["name"],
    "name_first": ["first name"],
    "name_middle": ["middle name"],
    "name_last": ["last name", "surname"],
    "parent": ["parent", "father", "mother", "guardian"],
    "mentor": ["mentor", "faculty", "guide"],
    "email": ["email", "e mail", "mail id", "mail"],
    "phone": ["mobile", "phone", "contact", "cell", "whatsapp"],
}


def _parse_columns(raw: dict) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for k, v in raw.items():
        if k not in COLUMN_FIELDS:
            raise ValueError(f"Unknown column field '{k}' (known: {', '.join(COLUMN_FIELDS)})")
        refs = v if isinstance(v, list) else [v]
        out[k] = [col_index(r) for r in refs]
    return out


def _source(d: dict) -> SourceSpec:
    d = dict(d)
    cols = _parse_columns(d.pop("columns", {}))
    first = d.pop("first_row", None)
    spec = SourceSpec(**{k: v for k, v in d.items()}, columns=cols, first_row=(first - 1) if first else None)
    if spec.entry not in ("regular", "lateral"):
        raise ValueError(f"Source {spec.id}: entry must be 'regular' or 'lateral'")
    return spec


def load_config(paths: list[Path] | None = None) -> ImportConfig:
    """Load and merge TOML files (settings: later files win; sources: concatenated)."""
    paths = paths or sorted(SOURCES_DIR.glob("*.toml"))
    cfg = ImportConfig(detect={k: list(v) for k, v in DEFAULT_DETECT.items()})
    for p in paths:
        data = tomllib.loads(Path(p).read_text(encoding="utf-8"))
        inst = data.get("institution", {})
        cfg.official_domain = inst.get("official_email_domain", cfg.official_domain).lower()
        cfg.prn_digits = int(inst.get("prn_digits", cfg.prn_digits))
        cfg.program_years.update(inst.get("program_years", {}))
        cfg.departments.update(data.get("departments", {}))
        cfg.merge.update(data.get("merge", {}))
        for k, v in data.get("detect", {}).items():
            cfg.detect[k] = list(dict.fromkeys(cfg.detect.get(k, []) + list(v)))
        cfg.sources += [_source(s) for s in data.get("source", [])]
    ids = [s.id for s in cfg.sources]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ValueError(f"Duplicate source ids: {sorted(dupes)}")
    return cfg


def file_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", Path(name).stem.lower())


# ── header detection ────────────────────────────────────────────────────────
def _h(v) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", txt(v).lower())).strip()


def _has(h: str, words: list[str]) -> bool:
    return any(re.search(rf"(?<![a-z]){re.escape(w)}", h) for w in words)


def classify(h: str, kw: dict[str, list[str]]) -> Optional[str]:
    """Map one header text to a column field, or None."""
    if not h:
        return None
    role = "mentor" if _has(h, kw["mentor"]) else "parent" if _has(h, kw["parent"]) else "student"
    is_mail, is_phone = _has(h, kw["email"]), _has(h, kw["phone"])
    if role == "mentor":
        return "mentor_email" if is_mail else "mentor_phone" if is_phone else "mentor_name"
    if role == "parent":
        return "parent_email" if is_mail else "parent_phone" if is_phone else None
    if is_mail:
        return "student_email"
    if is_phone:
        return "student_phone"
    if _has(h, kw["prn"]):
        return "prn"
    if _has(h, kw["roll_no"]):
        return "roll_no"
    if h in kw["serial"] or _has(h, [w for w in kw["serial"] if " " in w]):
        return "serial"
    if _has(h, kw["division"]):
        return "division"
    if _has(h, kw["name_first"]):
        return "name_first"
    if _has(h, kw["name_middle"]):
        return "name_middle"
    if _has(h, kw["name_last"]):
        return "name_last"
    if _has(h, kw["name"]):
        return "student_name"
    return None


@dataclass
class Detection:
    header_rows: list[int]
    first_row: int
    columns: dict[str, list[int]]
    headers: dict[int, str]
    unmatched: list[int]
    warnings: list[str]


def detect_layout(grid: list[list], kw: dict[str, list[str]], prn_digits: int = 10, scan: int = 25) -> Optional[Detection]:
    """Find the header row(s) and map columns to fields from header text."""
    def score(r: int) -> tuple[int, set]:
        kinds = {classify(_h(v), kw) for v in grid[r]} - {None}
        return len(kinds), kinds

    best, best_r = (0, set()), None
    for r in range(min(scan, len(grid))):
        s = score(r)
        if s[0] > best[0] and ({"prn", "student_name", "name_first"} & s[1]):
            best, best_r = s, r
    if best_r is None or best[0] < 2:
        return None
    rows = [best_r]
    nxt = best_r + 1
    if nxt < len(grid) and score(nxt)[0] >= 2 and not any(norm_prn(v, prn_digits) for v in grid[nxt]):
        rows.append(nxt)  # two-row header (e.g. "Mentor Details" over "Name | Email | Phone")
    width = max(len(grid[r]) for r in rows)
    headers: dict[int, str] = {}
    for k in range(width):
        parts = [_h(grid[r][k]) for r in rows if k < len(grid[r]) and _h(grid[r][k])]
        if parts:
            headers[k] = " ".join(dict.fromkeys(parts))
    cols: dict[str, list[int]] = {}
    unmatched = []
    for k, h in headers.items():
        f = classify(h, kw)
        if f is None:
            unmatched.append(k)
            continue
        cols.setdefault(f, []).append(k)
    warnings = []
    # name parts → ordered student_name list (first, middle, last)
    parts = cols.pop("name_first", []) + cols.pop("name_middle", []) + cols.pop("name_last", [])
    if parts:
        cols["student_name"] = parts
    for single in ("prn", "roll_no", "division", "serial", "student_phone", "parent_phone"):
        if len(cols.get(single, [])) > 1:
            warnings.append(f"several columns look like {single}: {[col_letter(c) for c in cols[single]]}; using the first")
            cols[single] = cols[single][:1]
    first = rows[-1] + 1
    prn_c = cols.get("prn", [None])[0]
    name_c = cols.get("student_name", [None])[0]
    while first < len(grid):
        row = grid[first]
        g = lambda c: row[c] if c is not None and c < len(row) else None  # noqa: E731
        if norm_prn(g(prn_c), prn_digits) or (txt(g(name_c)) and not _h(g(name_c)) in headers.values()):
            break
        first += 1
    # Check contents, not just headers: merged header cells often sit over the
    # wrong columns. An "email" column whose values are not emails is not one;
    # under a mentor heading it usually holds the mentor's full name.
    def sample(c: int) -> list[str]:
        return [v for v in (txt(r[c]) if c < len(r) else "" for r in grid[first:first + 200]) if v]

    for f in ("student_email", "parent_email", "mentor_email"):
        keep = []
        for c in cols.get(f, []):
            vals = sample(c)
            if vals and sum("@" in v for v in vals) / len(vals) < 0.3:
                warnings.append(f"column {col_letter(c)} is headed '{headers.get(c, '')}' but holds no emails")
                if f == "mentor_email":
                    cols.setdefault("mentor_name", []).insert(0, c)
            else:
                keep.append(c)
        if keep:
            cols[f] = keep
        else:
            cols.pop(f, None)
    # One heading merged across adjacent cells = one name split into parts
    # (first / middle / last), not alternative columns.
    names = cols.get("mentor_name", [])
    runs = [c for c in names if headers.get(c) and any(n in names and headers.get(n) == headers[c] for n in (c - 1, c + 1))]
    if len(runs) > 1:
        cols["mentor_name_parts"] = sorted(runs)
        rest = [c for c in names if c not in runs]
        if rest:
            cols["mentor_name"] = rest
        else:
            cols.pop("mentor_name")
    # a lone "mentor" column holding name + phone + email text is a blob
    if len(cols.get("mentor_name", [])) == 1 and not cols.get("mentor_email"):
        c = cols["mentor_name"][0]
        if looks_like_blob([r[c] if c < len(r) else None for r in grid[first:first + 200]]):
            cols["mentor_blob"] = cols.pop("mentor_name")
    for f in ("prn", "student_name", "mentor_name", "mentor_blob", "mentor_email"):
        for c in cols.get(f, []):
            if not sample(c):
                warnings.append(f"column {col_letter(c)} ('{headers.get(c, '')}', used as {f}) is empty; the data may be under another heading")
    if "prn" not in cols:
        warnings.append("no PRN column found")
    if "student_name" not in cols:
        warnings.append("no student name column found")
    if not ({"mentor_name", "mentor_blob", "mentor_email"} & cols.keys()):
        warnings.append("no mentor column found")
    return Detection(rows, first, cols, headers, unmatched, warnings)


def draft_toml(file_name: str, sheet: str, det: Detection) -> str:
    """A source block for a human to complete (branch, cohort) and save."""
    lines = [
        "[[source]]",
        f'id = "{file_key(file_name)[:24]}-{_h(sheet).replace(" ", "-")[:16] or "sheet"}"',
        f'file = "{file_key(file_name)}"',
        f'sheet = "{sheet}"',
        'branch = ""          # TODO e.g. "CSE"',
        'cohort = ""          # TODO intake cohort, e.g. "2025-26"',
        'tag = ""             # optional label used by [merge] rules',
        'entry = "regular"    # or "lateral" (diploma direct second year)',
        f"first_row = {det.first_row + 1}",
        "",
        "[source.columns]",
    ]
    for f in COLUMN_FIELDS:
        if f in det.columns:
            letters = [col_letter(c) for c in det.columns[f]]
            val = f'"{letters[0]}"' if f in SINGLE else "[" + ", ".join(f'"{x}"' for x in letters) + "]"
            hdr = " | ".join(det.headers.get(c, "") for c in det.columns[f])
            lines.append(f"{f} = {val}    # {hdr}")
    for c in det.unmatched:
        lines.append(f"# unmapped {col_letter(c)}: {det.headers[c]}")
    for w in det.warnings:
        lines.append(f"# WARNING: {w}")
    return "\n".join(lines) + "\n"
