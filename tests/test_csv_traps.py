import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from csv_traps import scan_bytes, scan_text  # noqa: E402
from csv_traps.cli import main, sniff_delimiter  # noqa: E402


def codes(text, **kwargs):
    return [f.code for f in scan_text(text, **kwargs)]


def one_cell(value, header="value"):
    """Scan a one-column CSV holding a single data cell."""
    return scan_text("%s\n%s\n" % (header, value))


class TestCleanInput(unittest.TestCase):
    def test_plain_csv_is_clean(self):
        text = "name,zip,amount\nAda,10001,-3.14\nBob,90210,42\n"
        self.assertEqual(scan_text(text), [])

    def test_zero_and_decimal_are_fine(self):
        self.assertEqual(one_cell("0"), [])
        self.assertEqual(one_cell("0.5"), [])
        self.assertEqual(one_cell("-0.25"), [])

    def test_iso_date_is_fine(self):
        self.assertEqual(one_cell("2026-01-02"), [])

    def test_unambiguous_slash_date_is_fine(self):
        # 13 can't be a month, so there's only one reading.
        self.assertEqual(one_cell("13/02/2026"), [])
        self.assertEqual(one_cell("02/13/2026"), [])

    def test_same_day_month_is_fine(self):
        self.assertEqual(one_cell("05/05/2026"), [])

    def test_ordinary_gene_names_are_fine(self):
        self.assertEqual(one_cell("BRCA1"), [])
        self.assertEqual(one_cell("TP53"), [])
        self.assertEqual(one_cell("MARCH"), [])

    def test_small_scientific_notation_is_fine(self):
        self.assertEqual(one_cell("1E5"), [])
        self.assertEqual(one_cell("2.5e10"), [])

    def test_mention_and_phone_are_fine(self):
        self.assertEqual(one_cell("@someone"), [])
        self.assertEqual(one_cell("+1-800-555-0100"), [])

    def test_negative_number_is_not_a_formula(self):
        self.assertEqual(one_cell("-3.14"), [])
        self.assertEqual(one_cell("-42"), [])


class TestFormulaInjection(unittest.TestCase):
    def test_equals_formula(self):
        findings = one_cell("=SUM(A1:A2)")
        self.assertEqual([f.code for f in findings],
                         ["formula-injection"])
        self.assertEqual(findings[0].severity, "error")
        self.assertEqual(findings[0].line, 2)
        self.assertEqual(findings[0].column, "value")

    def test_dde_payload(self):
        self.assertEqual(codes("a\n=2+5+cmd|' /C calc'!A0\n"),
                         ["formula-injection"])

    def test_leading_tab_does_not_hide_formula(self):
        # Excel trims the tab and evaluates anyway. (Quoted, because
        # an unquoted tab would make this look tab-delimited.)
        self.assertEqual(codes('a\n"\t=SUM(A1:A2)"\n'),
                         ["formula-injection"])

    def test_plus_and_at_formulas(self):
        self.assertEqual(codes("a\n+2+2\n"), ["formula-injection"])
        self.assertEqual(codes("a\n@SUM(A1:A2)\n"),
                         ["formula-injection"])

    def test_minus_formula_but_not_minus_number(self):
        self.assertEqual(codes("a\n-2+3\n"), ["formula-injection"])
        self.assertEqual(codes("a\n-2\n"), [])

    def test_pipe_and_percent_dde(self):
        self.assertEqual(codes("a\n|' /C calc'!A0\n"),
                         ["formula-injection"])
        self.assertEqual(codes("a\n%1|calc\n"), ["formula-injection"])

    def test_equals_with_space_is_text(self):
        self.assertEqual(one_cell("= hello"), [])
        self.assertEqual(one_cell("="), [])

    def test_formula_in_header(self):
        self.assertIn("formula-injection",
                      codes("=SUM(A1:A2),b\n1,2\n"))


class TestNumbers(unittest.TestCase):
    def test_leading_zero_zip(self):
        findings = one_cell("01234")
        self.assertEqual([f.code for f in findings], ["leading-zero"])
        self.assertEqual(findings[0].severity, "warning")

    def test_leading_zero_variants(self):
        self.assertEqual(codes("a\n007\n"), ["leading-zero"])
        self.assertEqual(codes("a\n01234-5678\n"), ["leading-zero"])

    def test_big_integer(self):
        findings = one_cell("9007199254740993")
        self.assertEqual([f.code for f in findings], ["big-integer"])

    def test_big_integer_negative(self):
        self.assertEqual(codes("a\n-9007199254740993\n"),
                         ["big-integer"])

    def test_boundary_integer_is_not_big(self):
        # 2**53 itself is exactly representable, so no big-integer.
        # It is still 16 digits, so Excel's 15-digit display limit
        # earns it a long-digits warning.
        self.assertEqual(codes("a\n9007199254740992\n"),
                         ["long-digits"])

    def test_long_digits_card_number(self):
        # 16 digits but below 2**53: long-digits, not big-integer,
        # and not both.
        findings = one_cell("4111111111111111")
        self.assertEqual([f.code for f in findings], ["long-digits"])

    def test_fifteen_digits_is_fine(self):
        self.assertEqual(one_cell("123456789012345"), [])

    def test_big_integer_wins_over_long_digits(self):
        # 19 digits and past 2**53: one finding, the worse one.
        self.assertEqual(codes("a\n1234567890123456789\n"),
                         ["big-integer"])


class TestGenesAndDates(unittest.TestCase):
    def test_gene_symbols(self):
        for gene in ("MARCH1", "SEPT2", "DEC1", "OCT4", "march1"):
            self.assertEqual(codes("a\n%s\n" % gene), ["gene-date"],
                             gene)

    def test_already_converted_gene(self):
        self.assertEqual(codes("a\n1-Mar\n"), ["gene-date"])
        self.assertEqual(codes("a\n2-Sep\n"), ["gene-date"])

    def test_e_notation_identifier(self):
        self.assertEqual(codes("a\n2310009E13\n"), ["e-notation"])

    def test_ambiguous_date(self):
        findings = one_cell("01/02/2026")
        self.assertEqual([f.code for f in findings],
                         ["ambiguous-date"])

    def test_ambiguous_date_other_separators(self):
        self.assertEqual(codes("a\n01.02.2026\n"), ["ambiguous-date"])
        self.assertEqual(codes("a\n1-2-26\n"), ["ambiguous-date"])


class TestStructure(unittest.TestCase):
    def test_ragged_row_short_and_long(self):
        self.assertEqual(codes("a,b,c\n1,2\n"), ["ragged-row"])
        self.assertEqual(codes("a,b\n1,2,3\n"), ["ragged-row"])

    def test_duplicate_header(self):
        findings = scan_text("a,b,a\n1,2,3\n")
        self.assertEqual([f.code for f in findings],
                         ["duplicate-header"])
        self.assertEqual(findings[0].line, 1)
        self.assertEqual(findings[0].column_index, 3)

    def test_empty_header(self):
        self.assertEqual(codes("a,,c\n1,2,3\n"), ["empty-header"])

    def test_header_whitespace(self):
        self.assertEqual(codes("a, b\n1,2\n"), ["header-whitespace"])

    def test_trailing_empty_column(self):
        findings = scan_text("a,b,\n1,2,\n3,4,\n")
        self.assertEqual([f.code for f in findings],
                         ["trailing-empty-column"])

    def test_empty_row_in_middle(self):
        findings = scan_text("a,b\n1,2\n\n3,4\n")
        self.assertEqual([f.code for f in findings], ["empty-row"])
        self.assertEqual(findings[0].severity, "info")
        self.assertEqual(findings[0].line, 3)

    def test_trailing_blank_lines_are_fine(self):
        self.assertEqual(scan_text("a,b\n1,2\n\n\n"), [])

    def test_embedded_newline(self):
        findings = scan_text('a,b\n"one\ntwo",2\n')
        self.assertEqual([f.code for f in findings],
                         ["embedded-newline"])
        self.assertEqual(findings[0].severity, "info")
        self.assertEqual(findings[0].line, 2)

    def test_whitespace_field(self):
        findings = scan_text("a,b\n1, hello \n")
        self.assertEqual([f.code for f in findings],
                         ["whitespace-field"])

    def test_non_breaking_space_field(self):
        findings = scan_text("a\nhello\xa0world\n")
        self.assertEqual([f.code for f in findings],
                         ["whitespace-field"])
        self.assertIn("non-breaking", findings[0].message)


class TestEncoding(unittest.TestCase):
    def test_bom(self):
        findings = scan_bytes(b"\xef\xbb\xbfname,zip\nAda,10001\n",
                              path="x.csv")
        self.assertEqual([f.code for f in findings], ["bom"])

    def test_bom_in_text(self):
        self.assertEqual(codes("\ufeffname\nAda\n"), ["bom"])

    def test_invalid_utf8_does_not_crash_and_continues(self):
        # Latin-1 'café' plus a leading-zero zip on the next line:
        # both should be reported.
        data = "name,zip\ncaf\xe9,01234\n".encode("latin-1")
        found = [f.code for f in scan_bytes(data, path="x.csv")]
        self.assertIn("invalid-utf8", found)
        self.assertIn("leading-zero", found)

    def test_nul_byte(self):
        findings = scan_bytes(b"a,b\n1,\x002\n", path="x.csv")
        self.assertIn("nul-byte", [f.code for f in findings])
        nul = [f for f in findings if f.code == "nul-byte"][0]
        self.assertEqual(nul.severity, "error")
        self.assertEqual(nul.line, 2)


class TestDelimiter(unittest.TestCase):
    def test_sniff_semicolon(self):
        self.assertEqual(sniff_delimiter("a;b;c\n1;2;3\n"), ";")

    def test_sniff_tab_and_pipe(self):
        self.assertEqual(sniff_delimiter("a\tb\tc\n1\t2\t3\n"), "\t")
        self.assertEqual(sniff_delimiter("a|b|c\n1|2|3\n"), "|")

    def test_sniff_comma_default(self):
        self.assertEqual(sniff_delimiter("a,b,c\n1,2,3\n"), ",")
        self.assertEqual(sniff_delimiter("only\none\n"), ",")

    def test_semicolon_csv_flagged_and_parsed(self):
        # European Excel: semicolons, decimal commas. The zip's
        # leading zero should still be found, which means the file
        # was parsed with the sniffed delimiter.
        text = "name;zip;amount\nAda;01234;3,14\n"
        found = codes(text, path="export.csv")
        self.assertIn("delimiter-mismatch", found)
        self.assertIn("leading-zero", found)

    def test_tsv_with_tabs_is_fine(self):
        self.assertEqual(
            codes("a\tb\n1\t2\n", path="data.tsv"), [])

    def test_delimiter_override_suppresses_mismatch(self):
        text = "name;zip\nAda;10001\n"
        self.assertEqual(
            codes(text, path="export.csv", delimiter=";"), [])


class TestCli(unittest.TestCase):
    def run_main(self, argv, stdin_bytes=None):
        out, err = io.StringIO(), io.StringIO()
        patches = [redirect_stdout(out), redirect_stderr(err)]
        if stdin_bytes is not None:
            fake_stdin = mock.Mock()
            fake_stdin.buffer = io.BytesIO(stdin_bytes)
            patches.append(mock.patch.object(sys, "stdin", fake_stdin))
        for patch in patches:
            patch.__enter__()
        try:
            code = main(argv)
        finally:
            for patch in reversed(patches):
                patch.__exit__(None, None, None)
        return code, out.getvalue(), err.getvalue()

    def write(self, directory, name, content):
        path = os.path.join(directory, name)
        mode = "wb" if isinstance(content, bytes) else "w"
        with open(path, mode) as handle:
            handle.write(content)
        return path

    def test_exit_zero_when_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, "clean.csv", "a,b\n1,2\n")
            code, out, _ = self.run_main([path])
        self.assertEqual(code, 0)
        self.assertIn("no traps found", out)

    def test_exit_one_on_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, "messy.csv", "zip\n01234\n")
            code, out, _ = self.run_main([path])
        self.assertEqual(code, 1)
        self.assertIn("leading-zero", out)
        self.assertIn("1 warning(s)", out)

    def test_exit_zero_on_info_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, "info.csv", 'a\n"one\ntwo"\n')
            code, out, _ = self.run_main([path])
        self.assertEqual(code, 0)
        self.assertIn("embedded-newline", out)

    def test_exit_two_on_missing_path(self):
        code, _, err = self.run_main(["/no/such/file.csv"])
        self.assertEqual(code, 2)
        self.assertIn("no such file", err)

    def test_json_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, "messy.csv", "gene\nMARCH1\n")
            code, out, _ = self.run_main(["--format", "json", path])
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(payload["files_scanned"], 1)
        self.assertEqual(payload["summary"]["warning"], 1)
        finding = payload["findings"][0]
        self.assertEqual(finding["rule"], "gene-date")
        self.assertEqual(finding["line"], 2)
        self.assertEqual(finding["column"], "gene")
        self.assertEqual(finding["column_index"], 1)

    def test_stdin(self):
        code, out, _ = self.run_main(
            ["-"], stdin_bytes=b"zip\n01234\n")
        self.assertEqual(code, 1)
        self.assertIn("leading-zero", out)

    def test_directory_recursion(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, "sub"))
            self.write(tmp, "a.csv", "zip\n01234\n")
            self.write(os.path.join(tmp, "sub"), "b.tsv",
                       "gene\tzip\nMARCH1\t10001\n")
            self.write(tmp, "notes.txt", "zip\n01234\n")
            code, out, _ = self.run_main([tmp])
        self.assertEqual(code, 1)
        self.assertIn("2 file(s) scanned", out)
        self.assertIn("leading-zero", out)
        self.assertIn("gene-date", out)

    def test_ignore_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, "messy.csv", "zip\n01234\n")
            code, out, _ = self.run_main(
                ["--ignore", "leading-zero", path])
        self.assertEqual(code, 0)
        self.assertIn("no traps found", out)

    def test_delimiter_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, "eu.csv", "name;zip\nAda;10001\n")
            code, out, _ = self.run_main(
                ["--delimiter", "semicolon", path])
        self.assertEqual(code, 0)
        self.assertIn("no traps found", out)


if __name__ == "__main__":
    unittest.main()
