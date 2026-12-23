"""Convert a playbook rules spreadsheet (.xlsx) into the rules JSON for the playbook review.

First look at how the sheet is read:
    python scripts/excel_rules_to_json.py rules.xlsx --inspect

Then convert it:
    python scripts/excel_rules_to_json.py rules.xlsx -o rules.json

A workbook in the legal team's standard playbook format (Rule Title, Preferred Position, Fallback 1 – Language, ...) is
recognised and converted without any mapping. The review also accepts such a playbook as JSON without converting it first.

Map a heading the script does not recognise to a rule field with --map (repeatable):
    --map title="Clause Heading" --map instruction="Standard Instruction" --map fallback="Acceptable Alternative"

Rule fields: title, instruction, description, priority, rule_id, tags, guidance, comments, rule_type, fallback.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.schemas.playbook_format import rules_from_playbook  # noqa: E402
from src.services.playbook_review.rules_excel import detect_columns, playbook_sheet, read_workbook, rows_to_rules, rules_file_problems  # noqa: E402


def _overrides(pairs: List[str]) -> Dict[str, str]:
    overrides: Dict[str, str] = {}
    for pair in pairs:
        if "=" not in pair:
            raise ValueError(f'--map takes field="Heading", got "{pair}"')
        field_name, header = pair.split("=", 1)
        overrides[field_name.strip()] = header.strip()
    return overrides


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("workbook", help="The .xlsx file")
    parser.add_argument("-o", "--output", help="Where to write the rules JSON")
    parser.add_argument("--sheet", help="Sheet name; the first sheet when omitted")
    parser.add_argument("--header-row", type=int, help="Row number of the headings (1 = first row); found automatically when omitted")
    parser.add_argument("--map", action="append", default=[], metavar='FIELD="Heading"', help="Map a heading to a rule field")
    parser.add_argument("--inspect", action="store_true", help="Show the sheets, the headings and how they map, then stop")
    args = parser.parse_args()

    try:
        sheets = read_workbook(args.workbook)
        name = args.sheet or next(iter(sheets))
        if name not in sheets:
            raise ValueError(f'no sheet "{name}"; the sheets are: {", ".join(sheets)}')
        rows = sheets[name]
        standard = None if args.map or args.header_row else playbook_sheet(rows)
        if standard is not None:
            rules = rules_from_playbook(standard)
            print(f'"{name}" is in the standard playbook format.')
            return _report(rules, rules_file_problems(rules), args)
        column_map = detect_columns(rows, _overrides(args.map), args.header_row - 1 if args.header_row else None)
    except (ValueError, KeyError, OSError) as error:
        print(f"Could not read the rules: {error}", file=sys.stderr)
        return 1

    print(f"Sheets: {', '.join(f'{sheet} ({len(sheet_rows)} rows)' for sheet, sheet_rows in sheets.items())}")
    print(f'Reading "{name}", headings on row {column_map.header_row + 1}:')
    for field_name, column in column_map.fields.items():
        print(f'  {field_name:12} <- "{column_map.headers[column]}"')
    for order, column in enumerate(column_map.fallbacks, start=1):
        print(f'  fallback {order:<3} <- "{column_map.headers[column]}"')
    if column_map.unmapped:
        print(f"  not used: {column_map.unmapped}")

    rules, problems = rows_to_rules(rows, column_map)
    problems += rules_file_problems(rules)
    return _report(rules, problems, args)


def _report(rules: List[Dict[str, Any]], problems: List[str], args: argparse.Namespace) -> int:
    """Say what was read, then write or print the rules."""

    for problem in problems:
        print(f"  ! {problem}")
    print(f"{len(rules)} rules read; {sum(len(rule['fallbacks']) for rule in rules)} fallbacks")

    if args.inspect:
        if rules:
            print("\nFirst rule:\n" + json.dumps(rules[0], ensure_ascii=False, indent=2))
        return 0
    text = json.dumps({"rulesinformation": rules}, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"Wrote {args.output}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
