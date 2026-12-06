"""Value cleaning shared by every source: text, PRNs, phones, emails, names and
the free-text "mentor blob" cells some sheets use. Pure functions, no I/O."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

JUNK = {"", "nan", "none", "n/a", "#n/a", "na", "-", "--", "null", "#ref!", "#value!", "#name?"}


def txt(v, keep_newlines: bool = False) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v == int(v):
        v = int(v)
    s = str(v).replace("\xa0", " ").replace("\r", "")
    if keep_newlines:
        s = "\n".join(re.sub(r"[ \t]+", " ", ln).strip() for ln in s.split("\n"))
        s = re.sub(r"\n{2,}", "\n", s).strip()
    else:
        s = re.sub(r"\s+", " ", s).strip()
    return "" if s.lower() in JUNK else s


def norm_prn(v, digits: int = 10) -> str:
    s = re.sub(r"\.0+$", "", txt(v))
    return s if re.fullmatch(rf"\d{{{digits}}}", s) else ""


PHONE_RE = re.compile(r"\+?\d[\d \-]{6,15}\d")


def norm_phone(v) -> tuple[str, str]:
    """-> (digits, flag). Keeps odd-length numbers but flags them (e.g. 'len9')."""
    t = re.sub(r"\.0$", "", txt(v))
    if not t:
        return "", ""
    cands = PHONE_RE.findall(t)
    if not cands:
        return "", "no_digits"
    d = re.sub(r"\D", "", cands[0])
    flags = []
    if len(cands) > 1:
        flags.append("multiple")
    if len(d) == 12 and d.startswith("91"):
        d = d[2:]
    elif len(d) == 11 and d.startswith("0"):
        d = d[1:]
    if len(d) != 10:
        flags.append(f"len{len(d)}")
    return d, ",".join(flags)


EMAIL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._%+\-']*@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
STRAY_RE = re.compile(r"^[A-Za-z0-9._]+\s+[A-Za-z0-9._%+\-']+@")


def parse_email_field(v) -> tuple[list[str], str]:
    """-> (emails, flag). Flag is 'malformed' when the cell is unusable."""
    t = txt(v)
    if not t:
        return [], ""
    if STRAY_RE.match(t):  # e.g. "name someone@x.com": corrupted in the source
        return [], "malformed"
    raw = EMAIL_RE.findall(t)
    if not raw:
        return [], "malformed"
    flag = "dot_before_at_fixed" if any(".@" in e for e in raw) else ""
    return [re.sub(r"\.+@", "@", e.lower()) for e in raw], flag


TITLE_RE = re.compile(r"^(?:(?:professor|prof|dr|mr|mrs|ms|miss|shri|smt)\b\s*\.?\s*)+", re.I)


def _case(tok: str) -> str:
    if tok.isupper() or tok.islower():
        return re.sub(r"[A-Za-z]+", lambda m: m.group().capitalize(), tok)
    return tok


def clean_name(s: str, surname_first: bool = False) -> str:
    s = re.sub(r"\([^)]*\)", " ", s or "")  # "(NEW MENTEE)" etc.
    s = s.replace("*", " ").replace(",", " ").replace("(", " ").replace(")", " ")
    s = TITLE_RE.sub("", s.strip())
    s = re.sub(r"\.(?=[A-Za-z])", ". ", s)
    toks = [t for t in s.split() if t.strip("-.") != ""]
    if toks:
        toks[-1] = toks[-1].rstrip(".") or toks[-1]
    toks = [_case(t) for t in toks]
    if surname_first and len(toks) >= 2:
        toks = toks[1:] + toks[:1]
    return " ".join(toks)


# Assignment notes typed into mentor cells: keep only the current mentor's name.
_OLD_NEW_RE = re.compile(r"(?is)\bold\s+mentor\b.*?\bnew(?:ly\s+assigned)?\s+mentor\b\s*[:\-]?")
_PREVIOUS_RE = re.compile(r"(?is)[(\[]?\s*\b(?:previous|old|earlier|former)\s+mentor\b.*$")
_LABEL_RE = re.compile(r"(?i)^\s*(?:(?:newly\s+)?(?:assigned|allocated)\s+|new\s+|current\s+)?mentor\b(?:\s+name\b)?\s*(?:is\b\s*)?[:\-]?\s*")


def strip_mentor_labels(s: str) -> str:
    """'Newly Assigned Mentor: Dr. A B Previous Mentor Dr. C D' -> 'Dr. A B'."""
    s = _OLD_NEW_RE.sub(" ", s or "")
    s = _PREVIOUS_RE.sub(" ", s)
    s = _LABEL_RE.sub("", s.strip())
    return s.strip(" :-,;()[]")


def clean_mentor_names(s: str) -> list[str]:
    parts = re.split(r"\s*/\s*|\s*&\s*|\s+and\s+", strip_mentor_labels(s))
    return [n for n in (clean_name(p) for p in parts) if n]


def name_key(name: str) -> str:
    """Normalised form used to compare mentor spellings: lower-case letters and
    single spaces, titles and punctuation removed."""
    s = TITLE_RE.sub("", (name or "").strip())
    s = re.sub(r"[^a-z ]", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def names_match(a: str, b: str) -> bool:
    ta, tb = set(a.lower().split()), set(b.lower().split())
    return bool(ta and tb) and (ta <= tb or tb <= ta)


# ── "mentor blob": name + phone + email crammed into one cell ───────────────
ALLOC_RE = re.compile(r"\(?\s*ALLOCATED.*$", re.I | re.S)


@dataclass
class MentorInfo:
    names: list[str] = field(default_factory=list)
    email: str = ""
    phone: str = ""
    flags: list[str] = field(default_factory=list)
    ranges: list[tuple[int, int]] = field(default_factory=list)

    def copy(self) -> "MentorInfo":
        return MentorInfo(list(self.names), self.email, self.phone, list(self.flags), list(self.ranges))


def _blob_core(t: str) -> tuple[list[str], str, str, str]:
    emails = EMAIL_RE.findall(t)
    t2 = EMAIL_RE.sub(" ", t)
    t2 = re.sub(r"(?i)mail\s*id\s*[:\-]?", " ", t2)
    pm = PHONE_RE.search(t2)
    phone, pflag = norm_phone(pm.group(0)) if pm else ("", "")
    t3 = PHONE_RE.sub(" ", t2)
    t3 = re.sub(r"(?i)\b(?:m|ph|mob|mobile|contact)\s*[:\-]", " ", t3)
    lines = [ln.strip(" ,;.") for ln in t3.split("\n")]
    first = next((ln for ln in lines if ln.strip()), "")
    return clean_mentor_names(first), (emails[0].lower() if emails else ""), phone, pflag


def parse_blob(raw) -> MentorInfo:
    """Parse a free-text mentor cell. Handles "OLD MENTOR … NEW MENTOR …",
    "newly assigned mentor … (previous mentor …)" and "ALLOCATED SERIAL NUMBERS a-b"."""
    info = MentorInfo()
    t = txt(raw, keep_newlines=True)
    if not t:
        return info
    m = ALLOC_RE.search(t)
    if m:
        info.ranges = [(int(a), int(b)) for a, b in re.findall(r"(\d+)\s*(?:-|to)\s*(\d+)", m.group(0), re.I)]
        t = t[: m.start()]
    m = re.search(r"OLD MENTOR\s*[-:]?(.*?)NEW MENTOR\s*[-:]?(.*)$", t, re.I | re.S)
    if m:
        t = m.group(2)
    else:
        m = re.search(r"newly\s+assigned\s+mentor\s*[:\-]?\s*(.*?)(?:\(\s*previous\s+mentor\s*[:\-]?\s*(.*?)\)?\s*)?$", t, re.I | re.S)
        if m:
            t = m.group(1)
    names, email, phone, pflag = _blob_core(t)
    info.names, info.email, info.phone = names, email, phone
    if pflag:
        info.flags.append(f"mentor_phone:{pflag}")
    return info


def looks_like_blob(values: list) -> bool:
    """True when most non-empty cells of a column hold name+contact text."""
    vals = [txt(v, keep_newlines=True) for v in values]
    vals = [v for v in vals if v]
    if not vals:
        return False
    rich = sum(1 for v in vals if EMAIL_RE.search(v) or PHONE_RE.search(v))
    return rich / len(vals) >= 0.3
