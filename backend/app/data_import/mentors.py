"""Mentor resolution.

Order of evidence for each student row:
  1. the mentor email on the row (lower-cased) - authoritative;
  2. an approved alias (mentor_aliases table or an approved review file);
  3. the exact cleaned name, when that spelling was seen with exactly one email
     elsewhere in the data (or belongs to an existing mentor account).
Anything else is unresolved: the student is imported without an allocation
and the row is reported. Spelling variants are only ever *suggested*; a human
approves them via the review file, because the email decides who gets mentor
access on first Google sign-in.
"""
from __future__ import annotations

import difflib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Optional

from backend.app.data_import.normalize import name_key, names_match


@dataclass
class MentorRef:
    """What one student row says about its mentor."""
    names: list[str]
    email: str
    phone: str
    branch: str
    multiple: bool = False


@dataclass
class Resolution:
    email: Optional[str]
    method: str  # email | approved_alias | exact_name | known_mentor | ambiguous | unresolved | none


@dataclass
class MentorPlan:
    email: str
    full_name: str
    phone: str
    department: str
    spellings: Counter = field(default_factory=Counter)
    students: int = 0
    existing: bool = False


REVIEW_COLUMNS = [
    "spelling", "name_key", "students", "branches", "status", "mentor_email", "mentor_name",
    "suggested_email", "suggested_name", "similarity", "notes", "approve", "approved_email",
]


@dataclass
class ReviewRow:
    spelling: str
    key: str
    students: int
    branches: str
    status: str
    mentor_email: str = ""
    mentor_name: str = ""
    suggested_email: str = ""
    suggested_name: str = ""
    similarity: str = ""
    notes: str = ""

    def as_csv_row(self) -> dict:
        return {"spelling": self.spelling, "name_key": self.key, "students": self.students, "branches": self.branches,
                "status": self.status, "mentor_email": self.mentor_email, "mentor_name": self.mentor_name,
                "suggested_email": self.suggested_email, "suggested_name": self.suggested_name, "similarity": self.similarity,
                "notes": self.notes, "approve": "", "approved_email": ""}


def email_name(email: str) -> str:
    """'shraddha.shah@x.edu' -> 'Shraddha Shah'; '' when the address is not
    shaped like a name (initials, digits, a single token)."""
    toks = [t for t in re.split(r"[._\-+]+|\d+", email.split("@")[0]) if t]
    if len(toks) >= 2 and all(t.isalpha() and len(t) >= 2 for t in toks):
        return " ".join(t.capitalize() for t in toks)
    return ""


def canonical_name(email: str, spellings: Counter) -> str:
    """The display name for a mentor matched by email. The email is the
    identity, so a spelling that agrees with it wins; a near-identical spelling
    (a typo in the sheet) gives way to the email's spelling; a fuller name the
    email abbreviates (middle name) is kept."""
    derived = email_name(email)
    if not spellings:
        return derived or email.split("@")[0]
    common = spellings.most_common(1)[0][0]
    if not derived:
        return common
    dk = name_key(derived)
    best = max(spellings, key=lambda n: (difflib.SequenceMatcher(None, name_key(n), dk).ratio(), spellings[n]))
    bk = name_key(best)
    if bk == dk or (names_match(bk, dk) and len(bk.split()) > len(dk.split())):
        return best
    if len(bk.split()) == len(dk.split()) and difflib.SequenceMatcher(None, bk, dk).ratio() >= 0.8:
        return derived
    return common


def read_approvals(rows: list[dict]) -> dict[str, str]:
    """Approved rows of a review file → {name_key: email}."""
    out: dict[str, str] = {}
    for r in rows:
        if (r.get("approve") or "").strip().lower() not in ("yes", "y", "true", "1", "x"):
            continue
        key = (r.get("name_key") or "").strip() or name_key(r.get("spelling", ""))
        email = (r.get("approved_email") or r.get("suggested_email") or r.get("mentor_email") or "").strip().lower()
        if key and "@" in email:
            out[key] = email
    return out


class MentorResolver:
    def __init__(self, refs: list[MentorRef], *, known: dict[str, str] | None = None,
                 aliases: dict[str, str] | None = None, official_domain: str = ""):
        """known: existing mentor accounts {email: full name}; aliases: {name_key: email}."""
        self.refs = refs
        self.known = {e.lower(): n for e, n in (known or {}).items()}
        self.aliases = {k: v.lower() for k, v in (aliases or {}).items()}
        self.domain = official_domain.lower()
        # evidence: spellings seen together with an email (single-mentor rows only)
        self.email_names: dict[str, Counter] = defaultdict(Counter)
        self.email_phones: dict[str, Counter] = defaultdict(Counter)
        self.email_branches: dict[str, Counter] = defaultdict(Counter)
        self.name_emails: dict[str, set[str]] = defaultdict(set)
        for r in refs:
            if r.email and r.names and not r.multiple:
                self.email_names[r.email][r.names[0]] += 1
                self.name_emails[name_key(r.names[0])].add(r.email)
        for e, n in self.known.items():
            self.name_emails[name_key(n)].add(e)

    def resolve(self, r: MentorRef) -> Resolution:
        primary = r.names[0] if r.names else ""
        key = name_key(primary)
        if r.email and not r.multiple:
            return Resolution(r.email, "email")
        if key and key in self.aliases:
            return Resolution(self.aliases[key], "approved_alias")
        if key:
            hits = self.name_emails.get(key, set())
            if len(hits) == 1:
                e = next(iter(hits))
                return Resolution(e, "known_mentor" if e in self.known and e not in self.email_names else "exact_name")
            if len(hits) > 1:
                return Resolution(None, "ambiguous")
        if r.email and r.multiple:
            # "A / B" with one email: use it only if it is known to belong to A
            names = self.email_names.get(r.email)
            if names and any(names_match(primary, n) for n in names):
                return Resolution(r.email, "email")
        if not key and not r.email:
            return Resolution(None, "none")
        return Resolution(None, "unresolved")

    # ── outputs ────────────────────────────────────────────────────────────
    def run(self) -> tuple[list[Resolution], dict[str, MentorPlan], list[ReviewRow]]:
        results = [self.resolve(r) for r in self.refs]
        plans: dict[str, MentorPlan] = {}
        spell_stats: dict[str, dict] = {}
        for r, res in zip(self.refs, results):
            for i, n in enumerate(r.names):
                st = spell_stats.setdefault(n, {"count": 0, "branches": Counter(), "res": Counter()})
                st["count"] += 1
                st["branches"][r.branch] += 1
                if i == 0:
                    st["res"][(res.email or "", res.method)] += 1
            if res.email:
                p = plans.setdefault(res.email, MentorPlan(res.email, "", "", "", existing=res.email in self.known))
                p.students += 1
                if r.names:
                    p.spellings[r.names[0]] += 1
                if r.phone and (r.email == res.email):
                    self.email_phones[res.email][r.phone] += 1
                self.email_branches[res.email][r.branch] += 1
        for e, p in plans.items():
            seen = self.email_names.get(e) or p.spellings
            p.full_name = self.known.get(e) or canonical_name(e, seen)
            p.phone = self.email_phones[e].most_common(1)[0][0] if self.email_phones[e] else ""
            p.department = self.email_branches[e].most_common(1)[0][0] if self.email_branches[e] else ""
        review = self._review(spell_stats, plans)
        return results, plans, review

    def _review(self, spell_stats: dict, plans: dict[str, MentorPlan]) -> list[ReviewRow]:
        canon = {e: p.full_name for e, p in plans.items()} | self.known
        canon_keys = {e: name_key(n) for e, n in canon.items()}
        rows = []
        for spelling, st in sorted(spell_stats.items(), key=lambda kv: (name_key(kv[0]), kv[0])):
            key = name_key(spelling)
            (email, method), _ = st["res"].most_common(1)[0] if st["res"] else (("", "secondary_name"), 0)
            row = ReviewRow(spelling, key, st["count"], ", ".join(sorted(st["branches"])), "")
            notes = []
            if email:
                row.status = {"email": "resolved_by_email", "approved_alias": "approved_alias", "exact_name": "resolved_by_name",
                              "known_mentor": "existing_mentor"}.get(method, method)
                row.mentor_email, row.mentor_name = email, canon.get(email, "")
                if self.domain and not email.endswith("@" + self.domain):
                    notes.append("email is not on the institutional domain: this person cannot sign in if domains are restricted")
                others = [n for n in self.email_names.get(email, {}) if not names_match(n, spelling) and name_key(n) != key]
                if others:
                    notes.append("same email also written as: " + " | ".join(sorted(others)[:3]))
                if len(st["res"]) > 1:
                    notes.append("this spelling resolves differently on some rows")
            else:
                row.status = {"ambiguous": "ambiguous_name", "secondary_name": "second_mentor_on_row"}.get(method, "needs_approval")
                if method == "ambiguous":
                    notes.append("same spelling seen with several emails: " + " | ".join(sorted(self.name_emails.get(key, set()))))
                best, score = None, 0.0
                for e, ck in canon_keys.items():
                    s = difflib.SequenceMatcher(None, key, ck).ratio()
                    if names_match(key, ck):
                        s = max(s, 0.9)
                    if s > score:
                        best, score = e, s
                if best and score >= 0.75:
                    row.suggested_email, row.suggested_name, row.similarity = best, canon[best], f"{score:.2f}"
            row.notes = "; ".join(notes)
            rows.append(row)
        return rows
