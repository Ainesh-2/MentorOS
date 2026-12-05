"""Spreadsheet readers. Every reader returns a sheet as a list of rows
(lists of cell values) with merged cells copied into every cell they cover.

* .xlsx is read with the standard library (it is zipped XML), so the API needs
  no extra dependency on Vercel.
* .xls (legacy Excel) needs the optional `xlrd` package.
* .csv is read as one sheet named "csv".
"""
from __future__ import annotations

import csv
import io
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Union

Source = Union[str, Path, bytes]

_M = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


class ReadError(ValueError):
    pass


def _ext(name: str) -> str:
    return Path(name).suffix.lower()


def _col(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group():
        n = n * 26 + ord(ch) - 64
    return n - 1


def _row(ref: str) -> int:
    return int(re.search(r"\d+", ref).group()) - 1


def _bytes(src: Source) -> bytes:
    return src if isinstance(src, bytes) else Path(src).read_bytes()


# ── xlsx ────────────────────────────────────────────────────────────────────
class _Xlsx:
    def __init__(self, data: bytes):
        try:
            self.z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as exc:
            raise ReadError("Not a valid .xlsx file") from exc
        self.shared: list[str] = []
        if "xl/sharedStrings.xml" in self.z.namelist():
            for si in ET.fromstring(self.z.read("xl/sharedStrings.xml")).findall(f"{_M}si"):
                parts = [t.text or "" for t in si.findall(f"{_M}t")]
                parts += [t.text or "" for r in si.findall(f"{_M}r") for t in r.findall(f"{_M}t")]
                self.shared.append("".join(parts))
        wb = ET.fromstring(self.z.read("xl/workbook.xml"))
        rels = ET.fromstring(self.z.read("xl/_rels/workbook.xml.rels"))
        rmap = {r.get("Id"): r.get("Target") for r in rels}
        self.sheets: dict[str, str] = {}
        for s in wb.find(f"{_M}sheets"):
            target = rmap[s.get(_REL)].lstrip("/")
            self.sheets[s.get("name")] = target if target.startswith("xl/") else "xl/" + target

    def grid(self, sheet: str) -> list[list]:
        if sheet not in self.sheets:
            raise ReadError(f"Sheet '{sheet}' not found")
        sx = ET.fromstring(self.z.read(self.sheets[sheet]))
        cells: dict[tuple[int, int], object] = {}
        maxr = maxc = -1
        for c in sx.iter(f"{_M}c"):
            t, v = c.get("t"), c.find(f"{_M}v")
            if t == "s" and v is not None:
                val: object = self.shared[int(v.text)]
            elif t == "inlineStr":
                val = "".join(x.text or "" for x in c.iter(f"{_M}t"))
            elif t == "e" or v is None:
                continue
            elif t in ("str", "b"):
                val = v.text
            else:
                try:
                    f = float(v.text)
                    val = int(f) if f.is_integer() and abs(f) < 1e15 else f
                except (TypeError, ValueError):
                    val = v.text
            r, k = _row(c.get("r")), _col(c.get("r"))
            cells[(r, k)] = val
            maxr, maxc = max(maxr, r), max(maxc, k)
        grid = [[cells.get((r, k)) for k in range(maxc + 1)] for r in range(maxr + 1)]
        for mc in sx.iter(f"{_M}mergeCell"):
            a, _, b = mc.get("ref").partition(":")
            if not b:
                continue
            r0, c0, r1, c1 = _row(a), _col(a), _row(b), _col(b)
            if r0 > maxr or c0 > maxc:
                continue
            v = grid[r0][c0]
            for r in range(r0, min(r1, maxr) + 1):
                for k in range(c0, min(c1, maxc) + 1):
                    grid[r][k] = v
        return grid


# ── xls ─────────────────────────────────────────────────────────────────────
class _Xls:
    def __init__(self, data: bytes):
        try:
            import xlrd  # type: ignore
        except ImportError as exc:
            raise ReadError("Legacy .xls files need the 'xlrd' package; or save the file as .xlsx and upload that.") from exc
        self.xlrd = xlrd
        self.wb = xlrd.open_workbook(file_contents=data, formatting_info=True)
        self.sheets = {n: n for n in self.wb.sheet_names()}

    def grid(self, sheet: str) -> list[list]:
        xlrd = self.xlrd
        if sheet not in self.sheets:
            raise ReadError(f"Sheet '{sheet}' not found")
        ws = self.wb.sheet_by_name(sheet)
        bad = (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR)
        rows = [[None if ws.cell_type(r, c) in bad else ws.cell_value(r, c) for c in range(ws.ncols)] for r in range(ws.nrows)]
        for rlo, rhi, clo, chi in ws.merged_cells:
            v = rows[rlo][clo]
            for r in range(rlo, min(rhi, len(rows))):
                for c in range(clo, chi):
                    if c < len(rows[r]):
                        rows[r][c] = v
        return rows


# ── csv ─────────────────────────────────────────────────────────────────────
class _Csv:
    def __init__(self, data: bytes):
        if data.startswith(b"\xef\xbb\xbf"):
            data = data[3:]
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("cp1252")
        self.rows = [list(r) for r in csv.reader(io.StringIO(text))]
        self.sheets = {"csv": "csv"}

    def grid(self, sheet: str) -> list[list]:
        return [[c if c != "" else None for c in r] for r in self.rows]


class Workbook:
    """A workbook from a path or raw bytes (`name` decides the format)."""

    def __init__(self, src: Source, name: str | None = None):
        self.name = name or (Path(src).name if not isinstance(src, bytes) else "upload")
        data = _bytes(src)
        ext = _ext(self.name)
        if ext == ".xlsx" or ext == ".xlsm":
            self._impl = _Xlsx(data)
        elif ext == ".xls":
            self._impl = _Xls(data)
        elif ext == ".csv":
            self._impl = _Csv(data)
        else:
            raise ReadError(f"Unsupported file type '{ext}' (use .xlsx, .xls or .csv)")
        self._cache: dict[str, list[list]] = {}

    @property
    def sheet_names(self) -> list[str]:
        return list(self._impl.sheets)

    def grid(self, sheet: str) -> list[list]:
        if sheet not in self._cache:
            self._cache[sheet] = self._impl.grid(sheet)
        return self._cache[sheet]

    def find_sheet(self, wanted: str) -> str | None:
        """Exact name first, then a whitespace/case-insensitive match."""
        if wanted in self._impl.sheets:
            return wanted
        norm = lambda s: re.sub(r"\s+", "", s).lower()  # noqa: E731
        return next((s for s in self._impl.sheets if norm(s) == norm(wanted)), None)


SUPPORTED = (".xlsx", ".xlsm", ".xls", ".csv")
