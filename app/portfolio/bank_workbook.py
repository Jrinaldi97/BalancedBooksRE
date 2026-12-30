"""Bounded value-only XLSX reader for bank exports.

Adapted from SlowBooks Pro 2.34.2 (ada5e0d9). The bank workflow has
stricter limits and needs the true physical row number for source identity.
"""

from io import BytesIO
from itertools import zip_longest
from xml.parsers import expat
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from openpyxl.reader.excel import ExcelReader
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.utils.exceptions import InvalidFileException

from app.portfolio.service import Problem, fail

MAX_EXPANDED_BYTES = 100 * 1024 * 1024
MAX_WHOLE_PART_BYTES = 16 * 1024 * 1024
MAX_MEMBERS = 2_000
MAX_SHARED_STRINGS = 500_000
MAX_SHEET_ROWS = 1_048_576
MAX_METADATA_ELEMENTS = 250_000
MAX_RECORD_ELEMENTS = 100_000
MAX_RECORD_BYTES = 8 * 1024 * 1024
MAX_CELLS = 2_500_000
MAX_TEXT_CHARS = 25 * 1024 * 1024


class _LimitExceeded(Exception):
    """Pass through ExcelReader, which wraps ValueError during startup."""


class _CheckedPart:
    """Check each chunk before giving XML to the workbook reader."""

    def __init__(self, stream, bank_rows):
        self.stream = stream
        self.bank_rows = bank_rows
        self.parser = expat.ParserCreate()
        self.parser.StartElementHandler = self._start
        self.parser.EndElementHandler = self._end
        self.parser.StartDoctypeDeclHandler = self._doctype
        self.record = None
        self.record_start = self.elements = self.received = 0
        self.metadata = self.strings = self.depth = 0
        self.rows = self.row = self.column = 0

    @staticmethod
    def _doctype(*args):
        raise OSError("Unsupported workbook XML")

    def _mark(self):
        end = self.parser.CurrentByteIndex
        if end - self.record_start > MAX_RECORD_BYTES:
            raise _LimitExceeded
        self.record_start = end

    def _start(self, name, attrs):
        self.depth += 1
        if self.depth > 256:
            raise _LimitExceeded
        tag = name.rpartition(":")[2]
        if not self.record:
            self._mark()
        if tag in ("row", "si"):
            if self.record:
                raise OSError("Nested workbook records")
            self.record = tag
            self.elements = 0
            if tag == "si":
                self.strings += 1
                if self.strings > MAX_SHARED_STRINGS:
                    raise _LimitExceeded
            else:
                # A sheet with no stated size can be read in full even at
                # discovery time, before the user-selected sheet is opened.
                self.rows += 1
                if self.rows > MAX_SHEET_ROWS:
                    raise _LimitExceeded
            if tag == "row" and self.bank_rows:
                row = int(attrs.get("r", self.row + 1))
                if row <= self.row:
                    fail("invalid_row", "XLSX rows must be in increasing order")
                if row > 20001:
                    fail(
                        "row_limit",
                        "Split exports into files of at most 20,000 data rows",
                    )
                self.row, self.column = row, 0
        elif self.record:
            self.elements += 1
            if self.elements > MAX_RECORD_ELEMENTS:
                raise _LimitExceeded
            if self.bank_rows and tag == "c":
                # A read-only sheet silently drops a repeated or misplaced
                # cell. Protect the row IDs and amounts before that can occur.
                row, column = (
                    coordinate_to_tuple(attrs["r"])
                    if "r" in attrs
                    else (self.row, self.column + 1)
                )
                if row != self.row or not self.column < column <= 16384:
                    fail(
                        "invalid_row",
                        "XLSX cell positions must be ordered within their row",
                    )
                self.column = column
            if self.bank_rows and tag == "f":
                if self.bank_rows == "import":
                    fail(
                        "formula_cell", "XLSX contains formulas. Export values instead"
                    )
                # Only the anchor cell necessarily carries a formula marker.
                # Cached results elsewhere in the range look like literals.
                if attrs.get("t") in ("array", "dataTable"):
                    fail(
                        "formula_cell",
                        "Array and data table formula ranges cannot verify literal values. Check the statement instead",
                    )
        else:
            self.metadata += 1
            if self.metadata > MAX_METADATA_ELEMENTS:
                raise _LimitExceeded

    def _end(self, name):
        self.depth -= 1
        if name.rpartition(":")[2] == self.record:
            self.record = None
        if not self.record:
            self._mark()

    def read(self, size=-1):
        whole = size is None or size < 0
        data = self.stream.read(MAX_WHOLE_PART_BYTES + 1 if whole else size)
        if whole and len(data) > MAX_WHOLE_PART_BYTES:
            raise _LimitExceeded
        self.received += len(data)
        self.parser.Parse(data, whole or not data)
        if self.received - self.record_start > MAX_RECORD_BYTES:
            raise _LimitExceeded
        return data

    def close(self):
        self.stream.close()
        # Release callbacks immediately on each closed XML part.
        self.parser = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class _CheckedArchive(ZipFile):
    bank_rows = False

    def open(self, name, mode="r", pwd=None, *, force_zip64=False):
        stream = super().open(name, mode, pwd, force_zip64=force_zip64)
        return _CheckedPart(stream, self.bank_rows)


def _read_sheet(sheet):
    # The stated used range can be absent, too small, or include thousands
    # of unused formatted rows. Use only the positions actually present.
    sheet.reset_dimensions()
    headers, rows = [], []
    cells = text_chars = 0
    for number, values in enumerate(sheet.iter_rows(values_only=True), 1):
        cells += max(len(headers), len(values))
        if cells > MAX_CELLS:
            fail(
                "file_size",
                "Too many XLSX cells. Remove unused columns or split the export",
            )
        for value in values:
            if isinstance(value, str):
                if value.startswith("="):
                    fail(
                        "formula_cell", "XLSX contains formulas. Export values instead"
                    )
                # A shared string can appear many times in the parsed rows.
                text_chars += len(value)
                if text_chars > MAX_TEXT_CHARS:
                    fail("file_size", "Too much XLSX text. Split the export")
        if number == 1:
            headers = [str(value or "") for value in values]
        else:
            if any(v not in (None, "") for v in values[len(headers) :]):
                fail("invalid_row", f"XLSX row {number} has more values than headers")
            # A missing trailing field is a blank cell, including the unused
            # side of a debit/credit pair. Retain gaps for physical row IDs.
            rows.append(dict(zip_longest(headers, values[: len(headers)])))
    if not headers:
        fail("empty_file", "Spreadsheet has no header row")
    return sheet.title, headers, rows


def xlsx_rows(content, sheet=None):
    return read_selected(content, sheet, _read_sheet)


def read_selected(content, sheet, consumer, *, inspect=False):
    """Keep source inspection and value-only import under the same file bounds."""
    if not content.startswith(b"PK\x03\x04"):
        fail("file_type", "The .xlsx filename must contain an XLSX ZIP workbook")
    try:
        with _CheckedArchive(BytesIO(content)) as archive:
            parts = archive.infolist()
            if (
                len(parts) > MAX_MEMBERS
                or sum(p.file_size for p in parts) > MAX_EXPANDED_BYTES
            ):
                raise _LimitExceeded
            if len({p.filename for p in parts}) != len(parts):
                fail("invalid_workbook", "Workbook contains duplicate parts")
            if any(p.flag_bits & 1 for p in parts):
                fail("encrypted_workbook", "Export unencrypted workbook values")
            reader = ExcelReader(
                BytesIO(content), read_only=True, data_only=False, keep_links=False
            )
            reader.archive.close()
            reader.archive = archive
            reader.read()
            book = reader.wb
            if sheet is None and len(book.sheetnames) != 1:
                fail(
                    "sheet_required",
                    "Select an explicit sheet from a multi-sheet export",
                )
            selected = book[sheet] if sheet is not None else book.active
            archive.bank_rows = "inspect" if inspect else "import"
            return consumer(selected)
    except Problem:
        raise
    except _LimitExceeded:
        fail(
            "file_size",
            "Split XLSX exports above 100 MB uncompressed or with oversized records, strings or formatting",
        )
    except (
        BadZipFile,
        InvalidFileException,
        expat.ExpatError,
        ZlibError,
        OSError,
        SyntaxError,
        KeyError,
        ValueError,
        TypeError,
        IndexError,
        AttributeError,
        OverflowError,
        EOFError,
        NotImplementedError,
    ):
        fail(
            "invalid_workbook",
            "The XLSX workbook is corrupt, unsupported or has no selected sheet",
        )
