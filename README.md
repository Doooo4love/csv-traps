# csv-traps

Somebody in New Jersey has the zip code 01234, right up until a
coworker opens the export in Excel, saves it, and sends it back as
1234. Nobody typed that. Excel just decided the leading zero was
decoration. The same thing happens to gene names — MARCH1 becomes
the date 1-Mar, SEPT2 becomes 2-Sep, and once that file is saved the
original names are gone for good. This has corrupted enough
published genomics data that journals now screen supplementary
tables for it. And then there's the nastier version: a cell that
starts with `=` isn't text at all, it's a formula, and if the text
came from a user, opening the CSV can run things. That's CSV
injection, and it works because spreadsheets are helpful like that.

csv-traps scans `.csv` and `.tsv` files for values like these —
things that parse perfectly well and then get quietly mangled by a
spreadsheet or by whatever reads the file next. It reports them with
file, line, and column. Standard-library Python 3.9+, no
dependencies, read-only. It never modifies your files; it just
tells you where the bodies are buried.

It's not on PyPI. Install it from GitHub:

```bash
pip install git+https://github.com/Doooo4love/csv-traps
csv-traps /path/to/your/data
```

Or skip the install and run it from a checkout:

```bash
git clone https://github.com/Doooo4love/csv-traps
cd csv-traps
python3 -m csv_traps /path/to/your/data
```

Directories are searched recursively for `*.csv` and `*.tsv`
(skipping `.git` and `node_modules`). A file you name directly is
scanned whatever its extension, and `-` reads stdin, so
`cat export.csv | csv-traps -` works.

The exit code is 1 if anything at warning level or above was found,
0 if the files are clean (info-level heads-ups don't fail the run),
and 2 for usage problems like a path that doesn't exist. That makes
it easy to drop into CI in front of a data export, which is where
it earns its keep: catching the formula injection before a customer
opens the file, not after.

## What it looks like

There's a deliberately messy file in `examples/` next to a clean
one. Running `python3 -m csv_traps examples` gives:

```
examples/messy.csv
  line 1: warning bom: UTF-8 byte order mark at the start of the file; naive parsers keep it in the first header name, so 'name' quietly becomes '\ufeffname'
  line 1 [zip]: warning duplicate-header: header 'zip' appears again (first at column 2); dict-style readers keep only the last one and drop the earlier column
  line 1 [note]: warning header-whitespace: header ' note' has leading/trailing whitespace; lookups for 'note' will miss it
  line 2 [zip]: warning leading-zero: '01234' has a leading zero; Excel strips it on open (01234 becomes 1234), which breaks zip codes and zero-padded IDs
  line 2 [gene]: warning gene-date: 'MARCH1' is a gene symbol Excel converts to a date (MARCH1 becomes 1-Mar, SEPT2 becomes 2-Sep); the original name is unrecoverable after that
  line 2 [joined]: warning ambiguous-date: date '01/02/2026' is ambiguous: day/month and month/day readings differ, and Excel picks based on locale; ISO format (YYYY-MM-DD) does not have this problem
  line 2 [card]: warning long-digits: 16-digit number 4111111111111111; Excel keeps only 15 significant digits and shows the rest in scientific notation, so card/account numbers like this lose their tail
  line 2 [note]: info embedded-newline: quoted field contains a newline; line-based parsers and naive row counts will split this row in two
  line 4 [gene]: warning gene-date: 'SEPT2' is a gene symbol Excel converts to a date (MARCH1 becomes 1-Mar, SEPT2 becomes 2-Sep); the original name is unrecoverable after that
  line 4 [card]: warning long-digits: 16-digit number 1000000000000000; Excel keeps only 15 significant digits and shows the rest in scientific notation, so card/account numbers like this lose their tail
  line 4 [note]: error formula-injection: cell "=2+5+cmd|' /C calc'!A0" starts like a spreadsheet formula; opening this in Excel/Sheets can evaluate it (CSV injection), so quote it or prefix it if it is meant as text
  line 5 [zip]: warning leading-zero: '00501' has a leading zero; Excel strips it on open (01234 becomes 1234), which breaks zip codes and zero-padded IDs
  line 5 [zip]: warning leading-zero: '00501' has a leading zero; Excel strips it on open (01234 becomes 1234), which breaks zip codes and zero-padded IDs
  line 5 [gene]: warning e-notation: '2310009E13' looks like an identifier Excel reads as scientific notation (2310009E13 becomes a huge number); quote it as text to keep it
  line 6: info empty-row: empty row in the middle of the file; some readers stop here, others produce a row of nulls
  line 7: warning ragged-row: row has 6 field(s), header has 7; columns after the gap will shift or go missing

csv-traps: 2 file(s) scanned, 1 error(s), 13 warning(s), 2 info
```

## What it checks

| Code | Severity | What it catches |
| --- | --- | --- |
| `formula-injection` | error | Cells starting (after optional spaces/tabs) with `=`, `+`, `-`, `@`, `\|` or `%` in a way a spreadsheet would evaluate. Plain negative numbers, phone numbers and `@mentions` are left alone. |
| `invalid-utf8` | error | Bytes that aren't valid UTF-8, usually a Latin-1/Windows-1252 Excel export. Scanning continues past them. |
| `nul-byte` | error | NUL bytes, which truncate fields in some parsers. UTF-16 files read as UTF-8 look like this. |
| `leading-zero` | warning | `01234`, `007`, `01234-5678` — Excel strips the zero. `0` itself and `0.5` are fine. |
| `big-integer` | warning | Integers past 2^53, which Excel and JavaScript store as doubles and silently round. |
| `long-digits` | warning | 16+ digit numbers (card/account numbers). Excel keeps 15 significant digits. A number that's both this and a big integer is reported once, as `big-integer`. |
| `gene-date` | warning | `MARCH1`, `SEPT2`, `DEC1`, `OCT4` and friends, plus the already-converted `1-Mar` form. |
| `e-notation` | warning | Identifiers like `2310009E13` that Excel reads as scientific notation. |
| `ambiguous-date` | warning | `01/02/2026` and kin, where day/month and month/day readings differ and locale decides. |
| `ragged-row` | warning | Rows with more or fewer fields than the header. |
| `duplicate-header` | warning | The same header twice; dict-style readers keep only the last column. |
| `empty-header` | warning | A column with no header name. |
| `header-whitespace` | warning | ` note` instead of `note`; lookups miss. |
| `bom` | warning | A UTF-8 byte order mark, which lands in the first header name in naive parsers. |
| `delimiter-mismatch` | warning | A `.csv` that's really semicolon/tab/pipe-delimited (European Excel does semicolons), or a `.tsv` that isn't tabs. The file is still parsed with the delimiter it actually uses. |
| `trailing-empty-column` | warning | Every row ends with the delimiter, so there's a phantom empty column. |
| `embedded-newline` | info | A quoted field containing a newline. Legal CSV, but it breaks line-based parsers and row counts. |
| `whitespace-field` | info | Leading/trailing spaces, or a non-breaking space that looks like a plain one. Equality checks and joins miss these. |
| `empty-row` | info | A blank row in the middle of the file. Trailing blank lines are ignored. |

The delimiter is sniffed among comma, semicolon, tab and pipe
unless you force one with `--delimiter` (which takes `comma`,
`semicolon`, `tab`, `pipe`, or the character itself). `--format
json` gives you the findings as JSON for some other tool to chew
on, and `--ignore CODE` silences a check — repeatable, `--help`
lists the codes. If your IDs really are 16-digit numbers and every
consumer is known to handle them, `--ignore long-digits` is your
friend.

## Limitations

This is a trap detector, not a CSV validator, and it only knows
about the traps listed above. A few specific things to know:

- The first row is assumed to be a header. A headerless file will
  get its first data row checked as headers, which can produce
  odd findings (a first row of `01234,567` has no duplicate-header
  problem, but you get the idea).
- Formula detection is pattern-based. It errs on the side of not
  flagging things like `-3.14`, `+1-800-555-0100` and `@someone`,
  which means a sufficiently creative payload might slip past, and
  the occasional innocent `=SUM(...)` in a notes column will get
  flagged. For a security gate, treat it as a smoke alarm, not a
  sprinkler system.
- `gene-date` will flag a column that genuinely contains strings
  like `DEC1` meaning something else, and `1-Mar` might be a real
  date somebody typed. Context is yours to judge; the tool just
  points.
- Dates are only checked in `d/m/Y`-style shapes. Written-out dates,
  Excel serial numbers, and two-digit years in other formats sail
  past.
- It doesn't check types, schemas, or whether your numbers are
  plausible. A column of temperatures containing 99999 is your
  problem, not Excel's.

## Development

```bash
python3 -m unittest discover -s tests -v
```

MIT licensed.
