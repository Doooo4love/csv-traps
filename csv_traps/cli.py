"""Scan CSV/TSV files for values that parse fine but get silently
mangled by spreadsheets or downstream parsers.

The CSV format itself is almost never the problem. The problem is
what happens next: Excel strips the leading zero off a zip code,
turns the gene MARCH1 into the date 1-Mar, rounds a 16-digit card
number to 15 significant digits, and cheerfully executes a cell
that starts with "=". None of that raises an error anywhere. This
module looks for the values that invite it.
"""

import argparse
import csv
import io
import json
import os
import re
import sys
from typing import List, NamedTuple, Optional

# Integers with a larger absolute value than this cannot all be
# represented exactly as IEEE-754 doubles, which is what Excel and
# JavaScript use for numbers.
MAX_EXACT_INTEGER = 2 ** 53

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv"}
CSV_SUFFIXES = (".csv", ".tsv")
DELIMITER_CANDIDATES = (",", ";", "\t", "|")
DELIMITER_NAMES = {",": "comma", ";": "semicolon", "\t": "tab",
                   "|": "pipe"}
DELIMITER_WORDS = {"comma": ",", "semicolon": ";", "tab": "\t",
                   "pipe": "|", "\\t": "\t"}

# Finding codes, for --ignore. Keep this list in sync with the README.
CODES = (
    "formula-injection", "leading-zero", "big-integer", "long-digits",
    "gene-date", "e-notation", "ambiguous-date", "ragged-row",
    "duplicate-header", "empty-header", "header-whitespace",
    "bom", "invalid-utf8", "nul-byte", "embedded-newline",
    "whitespace-field", "delimiter-mismatch", "empty-row",
    "trailing-empty-column",
)

SEVERITIES = ("error", "warning", "info")


class Finding(NamedTuple):
    path: str
    line: int
    severity: str  # "error", "warning" or "info"
    code: str
    message: str
    column: Optional[str] = None       # header name, if known
    column_index: Optional[int] = None  # 1-based

    def __str__(self):
        where = "%s:%d" % (self.path, self.line)
        if self.column:
            where += " [%s]" % self.column
        elif self.column_index is not None:
            where += " [column %d]" % self.column_index
        return "%s: %s %s: %s" % (where, self.severity, self.code,
                                  self.message)

    def as_dict(self):
        return {
            "file": self.path,
            "line": self.line,
            "column": self.column,
            "column_index": self.column_index,
            "severity": self.severity,
            "rule": self.code,
            "message": self.message,
        }


# --- value patterns -------------------------------------------------

# Integer-like with a leading zero: 01234, 007, -0123, ZIP+4 01234-5678.
# Deliberately not 0 itself, and not decimals like 0.5.
_LEADING_ZERO_RE = re.compile(r"^[+-]?0\d+$|^0\d{4}-\d{4}$")
_INTEGER_RE = re.compile(r"^[+-]?\d+$")
_DIGITS_RE = re.compile(r"^\d+$")

# Gene symbols Excel helpfully converts to dates. MARCH1 -> 1-Mar,
# SEPT2 -> 2-Sep, DEC1 -> 1-Dec, OCT4 -> 4-Oct and so on. This has
# corrupted enough published genomics data that journals now check
# supplementary tables for it.
_GENE_RE = re.compile(
    r"^(?:JAN|FEB|MARCH|APR|MAY|JUN|JUL|AUG|SEPT|OCT|NOV|DEC)\d{1,2}$",
    re.IGNORECASE)
# The already-converted form: 1-Mar, 2-Sep, 4-Oct.
_CONVERTED_GENE_RE = re.compile(
    r"^\d{1,2}-(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)$",
    re.IGNORECASE)

# RIKEN-style identifiers like 2310009E13, which Excel reads as
# scientific notation. A short mantissa (1E5) is probably meant as a
# number, so require at least five digits before the E, and an
# uppercase E: identifiers use uppercase, typed floats usually don't.
_E_NOTATION_RE = re.compile(r"^\d{5,}E\d{1,2}$")

# 01/02/2026: January 2nd or February 1st, depending on locale.
_AMBIGUOUS_DATE_RE = re.compile(
    r"^(\d{1,2})([/.\-])(\d{1,2})\2(\d{2}|\d{4})$")

# A plain number, for telling "-3.14" (fine) from "-2+3" (formula).
_PLAIN_NUMBER_RE = re.compile(
    r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
# Phone-ish: +1-800-555-0100 and friends are not formulas.
_PHONE_RE = re.compile(r"^\+\d[\d\s().\-]*$")


def _looks_like_formula(value):
    """True if a spreadsheet would treat this cell as a formula.

    Leading spaces/tabs don't save you; Excel trims them and
    evaluates what's underneath, which is the whole trick behind
    CSV injection. Plain negative numbers, phone numbers and
    @mentions are not formulas and are left alone.
    """
    stripped = value.lstrip(" \t\r\n\xa0")
    if len(stripped) < 2:
        return False
    first, rest = stripped[0], stripped[1:]
    if first == "=":
        # "=SUM(A1:A2)", "=2+5", DDE payloads like
        # "=cmd|' /C calc'!A0". A lone "=" or "= hello" is text.
        return not rest[0].isspace()
    if first == "+":
        if _PLAIN_NUMBER_RE.match(stripped) or _PHONE_RE.match(stripped):
            return False
        # "+2+2", "+SUM(A1:A2)"
        return rest[0].isalpha() or rest[0] in "(" or bool(
            re.match(r"\d+\s*[-+*/^=(]", rest))
    if first == "-":
        if _PLAIN_NUMBER_RE.match(stripped):
            return False
        # "-2+3", "-SUM(A1:A2)"; but "-3.14" and "-abc" are text.
        return rest[0].isalpha() and "(" in rest or rest[0] == "(" \
            or bool(re.match(r"\d+(?:\.\d+)?\s*[-+*/^=(]", rest))
    if first == "@":
        # Lotus-style / structured-reference formulas: "@SUM(A1:A2)".
        # "@someone" is a mention, not a formula.
        return bool(re.match(r"[A-Za-z_][A-Za-z0-9_.]*\s*\(", rest))
    if first == "|":
        # DDE: "|' /C calc'!A0" style payloads.
        return "!" in rest or bool(re.match(r"\s*['\"]", rest))
    if first == "%":
        # "%1|..." DDE-ish payloads. "50%" never starts with %.
        return "|" in rest or rest.startswith("=")
    return False


def _short(value, limit=40):
    value = value.replace("\n", "\\n").replace("\r", "\\r")
    if len(value) > limit:
        return value[:limit - 3] + "..."
    return value


# --- delimiter sniffing ---------------------------------------------

def sniff_delimiter(text, default=","):
    """Guess the delimiter among comma/semicolon/tab/pipe.

    Counts candidates per line (outside quotes, roughly) and scores
    each by its typical per-line count times how consistently that
    count shows up. A European Excel export uses semicolons and
    commas as decimal points; raw comma totals would mislead, but
    the semicolon count is the consistent one.

    A candidate also has to appear in the header line. Without that
    rule, a one-column file whose data happens to contain pipes (a
    DDE payload, say) would get sniffed as pipe-delimited.
    """
    lines = [ln for ln in text.splitlines()[:50] if ln.strip()]
    if not lines:
        return default
    best, best_score = default, 0.0
    for delim in DELIMITER_CANDIDATES:
        counts = []
        for line in lines:
            in_quotes = False
            count = 0
            for ch in line:
                if ch == '"':
                    in_quotes = not in_quotes
                elif ch == delim and not in_quotes:
                    count += 1
            counts.append(count)
        nonzero = [c for c in counts if c > 0]
        if not nonzero or counts[0] == 0:
            continue
        # The modal count and the share of lines that have it.
        mode = max(set(nonzero), key=nonzero.count)
        consistency = counts.count(mode) / len(counts)
        score = mode * consistency
        # Ties go to the earlier candidate, i.e. comma first.
        if score > best_score:
            best, best_score = delim, score
    return best


def _expected_delimiter(path):
    lower = path.lower()
    if lower.endswith(".tsv"):
        return "\t"
    if lower.endswith(".csv"):
        return ","
    return None


# --- scanning ---------------------------------------------------------

class _Scanner:
    def __init__(self, path, ignore=()):
        self.path = path
        self.ignore = set(ignore)
        self.findings = []

    def add(self, line, severity, code, message,
            column=None, column_index=None):
        if code in self.ignore:
            return
        self.findings.append(Finding(
            self.path, line, severity, code, message,
            column, column_index))

    def scan(self, text, delimiter=None):
        if text.startswith("\ufeff"):
            self.add(1, "warning", "bom",
                     "UTF-8 byte order mark at the start of the file; "
                     "naive parsers keep it in the first header name, "
                     "so 'name' quietly becomes '\\ufeffname'")
            text = text[1:]

        expected = _expected_delimiter(self.path)
        if delimiter is None:
            delimiter = sniff_delimiter(text, default=expected or ",")
            if expected is not None and delimiter != expected:
                self.add(
                    1, "warning", "delimiter-mismatch",
                    "this looks like a %s-delimited file, not %s; "
                    "a parser assuming %s will read every row as one "
                    "big field (European Excel exports semicolons "
                    "like this)" % (
                        DELIMITER_NAMES[delimiter],
                        DELIMITER_NAMES[expected],
                        DELIMITER_NAMES[expected]))

        rows = self._read_rows(text, delimiter)
        if not rows:
            return self.findings
        header_line, header = rows[0]
        self._check_header(header_line, header, rows)
        self._check_rows(header, rows)
        return self.findings

    def _read_rows(self, text, delimiter):
        """Return [(start_line, [fields]), ...], tolerantly."""
        reader = csv.reader(io.StringIO(text, newline=""),
                            delimiter=delimiter)
        rows = []
        previous_line = 0
        try:
            for row in reader:
                start = previous_line + 1
                previous_line = reader.line_num
                rows.append((start, row))
        except csv.Error:
            # A NUL byte or similar makes the csv module give up.
            # Whatever rows we got are still worth checking; the
            # nul-byte finding (from scan_bytes) says why.
            pass
        return rows

    def _column_name(self, header, index):
        if header is not None and index < len(header):
            name = header[index].strip()
            if name:
                return name
        return None

    def _check_header(self, line, header, rows):
        seen = {}
        # A trailing empty column gets its own finding below; don't
        # also call it an empty header.
        trailing_empty = self._has_trailing_empty_column(header, rows)
        for index, name in enumerate(header):
            is_last = index == len(header) - 1
            if name != name.strip(" \t\xa0"):
                self.add(line, "warning", "header-whitespace",
                         "header %r has leading/trailing whitespace; "
                         "lookups for %r will miss it"
                         % (_short(name), name.strip()),
                         column=name.strip() or None,
                         column_index=index + 1)
            stripped = name.strip()
            if not stripped:
                if not (is_last and trailing_empty):
                    self.add(line, "warning", "empty-header",
                             "column %d has an empty header; dict-style "
                             "readers key it as '' and it collides "
                             "with any other empty header"
                             % (index + 1),
                             column_index=index + 1)
                continue
            if stripped in seen:
                self.add(line, "warning", "duplicate-header",
                         "header %r appears again (first at column "
                         "%d); dict-style readers keep only the last "
                         "one and drop the earlier column"
                         % (stripped, seen[stripped] + 1),
                         column=stripped, column_index=index + 1)
            else:
                seen[stripped] = index
        if trailing_empty:
            self.add(line, "warning", "trailing-empty-column",
                     "every row ends with the delimiter, so there is "
                     "a phantom empty column at the end; schemas and "
                     "column counts will be off by one",
                     column_index=len(header))

    def _has_trailing_empty_column(self, header, rows):
        if len(header) < 2 or header[-1].strip() != "":
            return False
        data = [row for _, row in rows[1:] if any(f.strip() for f in row)]
        return bool(data) and all(
            len(row) == len(header) and row[-1].strip() == ""
            for row in data)

    def _check_rows(self, header, rows):
        width = len(header)
        # Index of the last row that has any content, so trailing
        # blank lines aren't reported as empty rows in the middle.
        last_content = 0
        for i, (_, row) in enumerate(rows):
            if any(field.strip() for field in row):
                last_content = i
        for i, (line, row) in enumerate(rows):
            if i == 0:
                # The header can carry a formula too.
                for index, field in enumerate(row):
                    if _looks_like_formula(field):
                        self._formula_finding(line, field, header, index)
                continue
            if not any(field.strip() for field in row):
                if i < last_content:
                    self.add(line, "info", "empty-row",
                             "empty row in the middle of the file; "
                             "some readers stop here, others produce "
                             "a row of nulls")
                continue
            if len(row) != width:
                self.add(line, "warning", "ragged-row",
                         "row has %d field(s), header has %d; columns "
                         "after the gap will shift or go missing"
                         % (len(row), width))
            for index, field in enumerate(row):
                self._check_cell(line, field, header, index)

    def _formula_finding(self, line, field, header, index):
        self.add(line, "error", "formula-injection",
                 "cell %r starts like a spreadsheet formula; opening "
                 "this in Excel/Sheets can evaluate it (CSV "
                 "injection), so quote it or prefix it if it is "
                 "meant as text" % _short(field.strip()),
                 column=self._column_name(header, index),
                 column_index=index + 1)

    def _check_cell(self, line, field, header, index):
        column = self._column_name(header, index)
        col_index = index + 1

        def add(severity, code, message):
            self.add(line, severity, code, message,
                     column=column, column_index=col_index)

        if "\n" in field or "\r" in field:
            add("info", "embedded-newline",
                "quoted field contains a newline; line-based parsers "
                "and naive row counts will split this row in two")

        if _looks_like_formula(field):
            self._formula_finding(line, field, header, index)
            return

        value = field.strip()
        if not value:
            return

        # Whitespace that makes a clean-looking value not match.
        if field != value or "\xa0" in field:
            if "\xa0" in field:
                add("info", "whitespace-field",
                    "field %r contains a non-breaking space (U+00A0); "
                    "it looks like a plain space but equality checks "
                    "and joins will miss" % _short(field))
            else:
                add("info", "whitespace-field",
                    "field %r has leading/trailing whitespace; "
                    "comparisons against %r will fail"
                    % (_short(field), _short(value)))

        if _GENE_RE.match(value):
            add("warning", "gene-date",
                "%r is a gene symbol Excel converts to a date "
                "(MARCH1 becomes 1-Mar, SEPT2 becomes 2-Sep); the "
                "original name is unrecoverable after that" % value)
            return
        if _CONVERTED_GENE_RE.match(value):
            add("warning", "gene-date",
                "%r looks like a gene symbol Excel already converted "
                "to a date (MARCH1 -> 1-Mar); if this column holds "
                "gene names, the original is gone" % value)
            return
        if _E_NOTATION_RE.match(value):
            add("warning", "e-notation",
                "%r looks like an identifier Excel reads as "
                "scientific notation (2310009E13 becomes a huge "
                "number); quote it as text to keep it" % value)
            return

        match = _AMBIGUOUS_DATE_RE.match(value)
        if match:
            first, second = int(match.group(1)), int(match.group(3))
            if 1 <= first <= 12 and 1 <= second <= 12 \
                    and first != second:
                add("warning", "ambiguous-date",
                    "date %r is ambiguous: day/month and month/day "
                    "readings differ, and Excel picks based on "
                    "locale; ISO format (YYYY-MM-DD) does not have "
                    "this problem" % value)
                return

        if _LEADING_ZERO_RE.match(value):
            add("warning", "leading-zero",
                "%r has a leading zero; Excel strips it on open "
                "(01234 becomes 1234), which breaks zip codes and "
                "zero-padded IDs" % value)
            return

        if _INTEGER_RE.match(value):
            digits = value.lstrip("+-")
            try:
                number = int(value)
            except ValueError:
                number = 0
            if abs(number) > MAX_EXACT_INTEGER:
                # Takes precedence over long-digits: past 2**53 the
                # value itself is rounded, which is the worse news.
                add("warning", "big-integer",
                    "integer %s is beyond 2**53; Excel and JavaScript "
                    "store it as a double and silently round it"
                    % value)
            elif len(digits) >= 16 and _DIGITS_RE.match(digits):
                add("warning", "long-digits",
                    "%d-digit number %s; Excel keeps only 15 "
                    "significant digits and shows the rest in "
                    "scientific notation, so card/account numbers "
                    "like this lose their tail"
                    % (len(digits), value))


def scan_text(text, path="<stdin>", delimiter=None, ignore=()):
    """Scan CSV/TSV text and return a list of Finding."""
    return _Scanner(path, ignore).scan(text, delimiter=delimiter)


def scan_bytes(data, path="<stdin>", delimiter=None, ignore=()):
    """Scan raw bytes: BOM/encoding checks, then scan_text.

    Invalid UTF-8 is reported, not raised; the file is decoded with
    replacement characters and scanning continues, because a file
    with one bad byte usually has other traps worth hearing about.
    """
    scanner = _Scanner(path, ignore)
    if b"\x00" in data:
        first = data.index(b"\x00")
        line = data[:first].count(b"\n") + 1
        scanner.add(line, "error", "nul-byte",
                    "NUL byte(s) in the file (%d total); many parsers "
                    "truncate the field or reject the file outright, "
                    "and UTF-16 files look like this when read as "
                    "UTF-8" % data.count(b"\x00"))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        line = data[:exc.start].count(b"\n") + 1
        scanner.add(line, "error", "invalid-utf8",
                    "invalid UTF-8 at byte %d (%s); the file is "
                    "probably Latin-1/Windows-1252 from Excel, and "
                    "strict UTF-8 readers will reject it"
                    % (exc.start, exc.reason))
        text = data.decode("utf-8", errors="replace")
    findings = scanner.scan(text, delimiter=delimiter)
    return sorted(findings, key=lambda f: (f.line, f.column_index or 0))


def scan_file(path, delimiter=None, ignore=()):
    with open(path, "rb") as handle:
        return scan_bytes(handle.read(), path=path,
                          delimiter=delimiter, ignore=ignore)


def _collect_files(paths):
    """Expand directories to *.csv/*.tsv under them, recursively.

    Returns (files, missing). A file named directly is scanned
    whatever its extension; "-" means stdin.
    """
    files, missing = [], []
    for path in paths:
        if path == "-":
            files.append(path)
        elif os.path.isdir(path):
            for root, dirs, names in os.walk(path):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for name in sorted(names):
                    if name.lower().endswith(CSV_SUFFIXES):
                        files.append(os.path.join(root, name))
        elif os.path.isfile(path):
            files.append(path)
        else:
            missing.append(path)
    return files, missing


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="csv-traps",
        description="Scan CSV/TSV files for values that parse fine "
                    "but get silently mangled by spreadsheets or "
                    "downstream parsers.")
    parser.add_argument("paths", nargs="+", metavar="PATH",
                        help="CSV/TSV files or directories to scan "
                             "recursively; - reads stdin")
    parser.add_argument("--format", choices=("text", "json"),
                        default="text",
                        help="output format (default: text)")
    parser.add_argument("--json", action="store_true",
                        help="same as --format json")
    parser.add_argument("--delimiter", metavar="DELIM",
                        help="force a delimiter instead of sniffing: "
                             "comma, semicolon, tab, pipe, or the "
                             "character itself")
    parser.add_argument("--ignore", action="append", default=[],
                        metavar="CODE",
                        help="silence a check; repeatable. Codes: "
                             + ", ".join(CODES))
    args = parser.parse_args(argv)

    unknown = [code for code in args.ignore if code not in CODES]
    if unknown:
        parser.error("unknown --ignore code(s): %s"
                     % ", ".join(unknown))

    delimiter = None
    if args.delimiter is not None:
        delimiter = DELIMITER_WORDS.get(args.delimiter, args.delimiter)
        if len(delimiter) != 1:
            parser.error("--delimiter must be a single character or "
                         "one of: comma, semicolon, tab, pipe")

    files, missing = _collect_files(args.paths)
    for path in missing:
        print("csv-traps: no such file or directory: %s" % path,
              file=sys.stderr)
    if missing:
        return 2

    all_findings = []
    for path in files:
        if path == "-":
            findings = scan_bytes(sys.stdin.buffer.read(),
                                  path="<stdin>",
                                  delimiter=delimiter,
                                  ignore=args.ignore)
        else:
            findings = scan_file(path, delimiter=delimiter,
                                 ignore=args.ignore)
        all_findings.extend(findings)

    counts = {severity: 0 for severity in SEVERITIES}
    for finding in all_findings:
        counts[finding.severity] += 1

    if args.json or args.format == "json":
        print(json.dumps({
            "files_scanned": len(files),
            "summary": counts,
            "findings": [f.as_dict() for f in all_findings],
        }, indent=2))
    else:
        _print_text(files, all_findings, counts)

    # Info findings are heads-ups, not failures. Anything at
    # warning or above fails, so this drops into CI as-is.
    return 1 if counts["error"] or counts["warning"] else 0


def _print_text(files, findings, counts):
    if not findings:
        print("csv-traps: no traps found in %d file(s). "
              "Spreadsheet-safe, as far as anyone can tell."
              % len(files))
        return
    by_file = {}
    for finding in findings:
        by_file.setdefault(finding.path, []).append(finding)
    for path in files:
        label = "<stdin>" if path == "-" else path
        file_findings = by_file.get(label)
        if not file_findings:
            continue
        print(label)
        for finding in file_findings:
            where = "  line %d" % finding.line
            if finding.column:
                where += " [%s]" % finding.column
            elif finding.column_index is not None:
                where += " [column %d]" % finding.column_index
            print("%s: %s %s: %s" % (where, finding.severity,
                                     finding.code, finding.message))
    print()
    print("csv-traps: %d file(s) scanned, %d error(s), %d warning(s), "
          "%d info" % (len(files), counts["error"], counts["warning"],
                       counts["info"]))


if __name__ == "__main__":
    sys.exit(main())
