"""Reading a playbook rules spreadsheet into the rules JSON."""

import zipfile
from pathlib import Path
from typing import List
from xml.sax.saxutils import escape

import pytest

from src.services.playbook_review.rules_excel import UNACCEPTABLE_LABEL, detect_columns, read_workbook, rows_to_rules, rules_file_problems

_WORKBOOK = (
    '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Rules" sheetId="1" r:id="rId1"/></sheets></workbook>'
)
_RELS = (
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
)


def _xlsx(path: Path, rows: List[List[str]]) -> str:
    """A minimal workbook: headings and the first column as shared strings, the rest inline, numbers as numbers."""

    shared: List[str] = []
    xml_rows = []
    for row_number, row in enumerate(rows, start=1):
        cells = []
        for column, value in enumerate(row):
            reference = f"{chr(ord('A') + column)}{row_number}"
            if value == "":
                continue
            if value.replace(".", "", 1).isdigit():
                cells.append(f'<c r="{reference}"><v>{value}</v></c>')
            elif row_number == 1 or column == 0:
                shared.append(value)
                cells.append(f'<c r="{reference}" t="s"><v>{len(shared) - 1}</v></c>')
            else:
                cells.append(f'<c r="{reference}" t="inlineStr"><is><t>{escape(value)}</t></is></c>')
        xml_rows.append(f'<row r="{row_number}">{"".join(cells)}</row>')
    sheet = f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>{"".join(xml_rows)}</sheetData></worksheet>'
    strings = "".join(f"<si><t>{escape(value)}</t></si>" for value in shared)
    shared_xml = f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">{strings}</sst>'
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/workbook.xml", _WORKBOOK)
        archive.writestr("xl/_rels/workbook.xml.rels", _RELS)
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
        archive.writestr("xl/sharedStrings.xml", shared_xml)
    return str(path)


LEGAL_SHEET = [
    ["#", "Clause (Taxonomy)", "Risk Allocation", "Acceptable Standard", "Unacceptable Triggers", "Fallback Guidelines"],
    ["1", "Limitation of Liability", "High", "Mutual cap at 12 months' fees", "Uncapped liability", "Offer a cap at 24 months' fees"],
    ["2.0", "Governing Law", "Medium risk", "English law", "", ""],
    [],
    ["3", "", "Low", "orphan row", "", ""],
]


def test_legal_team_sheet_becomes_rules(tmp_path: Path) -> None:
    rows = read_workbook(_xlsx(tmp_path / "rules.xlsx", LEGAL_SHEET))["Rules"]
    column_map = detect_columns(rows)

    rules, problems = rows_to_rules(rows, column_map)

    assert [rule["title"] for rule in rules] == ["Limitation of Liability", "Governing Law"]
    cap, law = rules
    assert cap["rule_id"] == "1" and law["rule_id"] == "2"
    assert cap["instruction"] == "Mutual cap at 12 months' fees"
    assert cap["description"] == f"{UNACCEPTABLE_LABEL} Uncapped liability"
    assert cap["guidance"] == "Offer a cap at 24 months' fees"
    assert cap["fallbacks"] == []
    assert (cap["priority"], law["priority"]) == ("High", "Medium")
    assert problems == ["row 5: no title, skipped"]
    assert rules_file_problems(rules) == []


def test_fallback_columns_become_ordered_fallback_positions(tmp_path: Path) -> None:
    sheet = [
        ["Rule Title", "Instruction", "Description", "Priority", "Fallback 1", "Fallback 2", "Tags"],
        ["Payment Terms", "Payment within 60 days", "Cash flow", "Critical", "Payment within 45 days", "", "Fees; Invoicing"],
    ]
    rows = read_workbook(_xlsx(tmp_path / "rules.xlsx", sheet))["Rules"]

    [rule], problems = rows_to_rules(rows, detect_columns(rows))

    assert rule["fallbacks"] == [{"instruction": "Payment within 45 days", "order": 1}]
    assert rule["tags"] == ["Fees", "Invoicing"]
    assert problems == []


def test_headings_can_be_mapped_by_hand_and_one_column_can_feed_two_fields(tmp_path: Path) -> None:
    sheet = [["Area", "What we want", "Fallback Guidelines"], ["Confidentiality", "Mutual obligations", "Accept one-way protection for Client"]]
    rows = read_workbook(_xlsx(tmp_path / "rules.xlsx", sheet))["Rules"]

    column_map = detect_columns(rows, {"title": "Area", "tags": "Area", "instruction": "What we want", "fallback": "Fallback Guidelines"})
    [rule], _ = rows_to_rules(rows, column_map)

    assert (rule["title"], rule["tags"]) == ("Confidentiality", ["Confidentiality"])
    assert rule["fallbacks"] == [{"instruction": "Accept one-way protection for Client", "order": 1}]
    assert "guidance" not in rule


def test_unknown_priority_and_duplicate_titles_are_reported(tmp_path: Path) -> None:
    sheet = [["Title", "Instruction", "Priority"], ["Waiver", "Written waivers only", "Amber"], ["Waiver", "No implied waiver", "Low"]]
    rows = read_workbook(_xlsx(tmp_path / "rules.xlsx", sheet))["Rules"]

    rules, problems = rows_to_rules(rows, detect_columns(rows))

    assert "priority" not in rules[0]
    assert any("row 2" in problem and "Amber" in problem for problem in problems)
    assert any("more than one primary rule" in problem for problem in rules_file_problems(rules))


def test_sheet_without_a_title_column_is_refused(tmp_path: Path) -> None:
    rows = read_workbook(_xlsx(tmp_path / "rules.xlsx", [["Area", "Priority", "Notes"], ["Waiver", "Low", "x"]]))["Rules"]

    with pytest.raises(ValueError, match="--map"):
        detect_columns(rows)
