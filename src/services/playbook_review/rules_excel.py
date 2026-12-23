"""Turn a playbook rules spreadsheet (.xlsx) into the rules JSON the playbook review takes.

The legal team keeps rules in Excel, one row per rule. Their column headings
vary from sheet to sheet, so each column is matched to a rule field by its
heading (see HEADER_ALIASES), and any heading can be mapped by hand. Columns
whose heading starts with "Fallback" become the rule's fallback positions, in
column order. Every rule is checked against RuleInfo, and a row that fails is
reported by its row number rather than silently dropped.

A sheet in the legal team's standard playbook format (Rule Title, Preferred
Position, Fallback 1 – Guidance, Fallback 1 – Language, ...) needs none of that
matching: playbook_sheet recognises it and its rows convert as they are.

The workbook is read with the standard library: an .xlsx file is a zip of XML.
"""

import re
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple
from xml.etree import ElementTree

from pydantic import ValidationError

from src.schemas.playbook_format import is_playbook_row
from src.schemas.playbook_review import RuleCheckRequest, RuleInfo

_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PACKAGE_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"

FALLBACK = "fallback"

# Rule field -> the headings that mean it, compared without case, spaces or punctuation.
HEADER_ALIASES: Dict[str, Tuple[str, ...]] = {
    "title": ("title", "rule title", "rule name", "rule", "clause", "clause name", "clause title", "clause taxonomy", "topic", "heading"),
    "instruction": (
        "instruction",
        "instructions",
        "rule instruction",
        "standard instruction",
        "standard instructions",
        "review instruction",
        "playbook instruction",
        "preferred position",
        "standard position",
        "primary position",
        "acceptable standard",
        "acceptable position",
        "what to check",
    ),
    "description": ("description", "rule description", "rationale", "explanation", "purpose", "business purpose", "why it matters"),
    # What makes the clause unacceptable. Added to the description, which the model reads with the instruction.
    "unacceptable": ("unacceptable triggers", "unacceptable", "unacceptable positions", "unacceptable position", "red flags", "triggers"),
    "priority": ("priority", "risk", "risk level", "risk rating", "risk allocation", "risk classification", "severity", "criticality"),
    "rule_id": ("rule id", "ruleid", "id", "rule no", "rule number", "ref", "reference", "no", "sno", "srno", "slno", "#"),
    "tags": ("tags", "tag", "keywords"),
    # Advice on how to redraft, not a position the contract can meet; returned with the rule's result.
    "guidance": ("guidance", "reviewer guidance", "negotiation guidance", "fallback guidelines", "fallback guidance", "drafting guidance"),
    "comments": ("comments", "comment", "notes", "internal notes"),
    "rule_type": ("rule type", "position type"),
}

UNACCEPTABLE_LABEL = "Not acceptable:"

_PRIORITIES = ("critical", "high", "medium", "low")


def _norm(text: Any) -> str:
    text = str(text or "").strip()
    # "#" means "number"; it is the one heading made only of punctuation.
    return "#" if text == "#" else re.sub(r"[^a-z0-9]", "", text.casefold())


# ----------------------------------------------------------------------------
# Reading the workbook
# ----------------------------------------------------------------------------


def _column_index(reference: str, default: int) -> int:
    """The 0-based column of a cell reference such as "C12"; default when the reference has no column letters."""

    letters = re.match(r"[A-Z]+", reference or "")
    if not letters:
        return default
    index = 0
    for letter in letters.group(0):
        index = index * 26 + ord(letter) - ord("A") + 1
    return index - 1


def _cell_value(cell: ElementTree.Element, shared: List[str]) -> str:
    kind = cell.get("t")
    if kind == "inlineStr":
        return "".join(node.text or "" for node in cell.iter(f"{_MAIN}t"))
    value = cell.find(f"{_MAIN}v")
    if value is None or value.text is None:
        return ""
    if kind == "s":
        return shared[int(value.text)]
    if kind == "b":
        return "TRUE" if value.text == "1" else "FALSE"
    text = value.text
    # Whole numbers stored as floats: a rule id of 12 arrives as "12.0".
    return text[:-2] if re.fullmatch(r"-?\d+\.0", text) else text


def _shared_strings(archive: zipfile.ZipFile) -> List[str]:
    if "xl/sharedStrings.xml" not in archive.namelist():
        return []
    strings = []
    for item in ElementTree.fromstring(archive.read("xl/sharedStrings.xml")).findall(f"{_MAIN}si"):
        # Plain text is a <t>; rich text is runs <r><t>; phonetic hints (<rPh>) are not part of the text.
        parts = [node.text or "" for node in item.findall(f"{_MAIN}t")]
        parts += [node.text or "" for run in item.findall(f"{_MAIN}r") for node in run.findall(f"{_MAIN}t")]
        strings.append("".join(parts))
    return strings


def read_workbook(path: str) -> Dict[str, List[List[str]]]:
    """Every sheet of the workbook, in order, as rows of cell text. Empty cells are empty strings."""

    with zipfile.ZipFile(path) as archive:
        shared = _shared_strings(archive)
        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        relations = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        targets = {relation.get("Id"): relation.get("Target", "") for relation in relations.findall(f"{_PACKAGE_REL}Relationship")}

        sheets: Dict[str, List[List[str]]] = {}
        for sheet in workbook.iter(f"{_MAIN}sheet"):
            target = targets.get(sheet.get(f"{_REL}id"), "")
            member = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
            rows: List[List[str]] = []
            for row in ElementTree.fromstring(archive.read(member)).iter(f"{_MAIN}row"):
                values: Dict[int, str] = {}
                for position, cell in enumerate(row.findall(f"{_MAIN}c")):
                    column = _column_index(cell.get("r") or "", position)
                    values[column] = _cell_value(cell, shared).strip()
                row_number = int(row.get("r", len(rows) + 1))
                while len(rows) < row_number - 1:
                    rows.append([])
                rows.append([values.get(column, "") for column in range(max(values, default=-1) + 1)])
            sheets[sheet.get("name", f"Sheet{len(sheets) + 1}")] = rows
    return sheets


def playbook_sheet(rows: Sequence[Sequence[str]]) -> Optional[List[Dict[str, str]]]:
    """The sheet's rows keyed by heading, when it is in the legal team's standard playbook format. None for any other sheet."""

    for header_row, headers in enumerate(rows[:15]):
        if is_playbook_row(dict.fromkeys(headers)):
            first_rule = header_row + 1
            return [dict(zip(headers, [*row, *[""] * (len(headers) - len(row))])) for row in rows[first_rule:] if any(row)]
    return None


# ----------------------------------------------------------------------------
# Rows to rules
# ----------------------------------------------------------------------------


@dataclass
class ColumnMap:
    """Which column holds which rule field."""

    header_row: int  # 0-based
    headers: List[str]
    fields: Dict[str, int]
    fallbacks: List[int] = field(default_factory=list)

    @property
    def unmapped(self) -> List[str]:
        used = set(self.fields.values()) | set(self.fallbacks)
        return [header for index, header in enumerate(self.headers) if header and index not in used]


def _match_header(header: str) -> Optional[str]:
    key = _norm(header)
    if not key:
        return None
    for field_name, aliases in HEADER_ALIASES.items():
        if key in {_norm(alias) for alias in aliases}:
            return field_name
    if key.startswith(FALLBACK) and not any(word in key for word in ("description", "id", "rationale", "guidance", "guideline")):
        return FALLBACK
    return None


def detect_columns(rows: Sequence[Sequence[str]], overrides: Optional[Dict[str, str]] = None, header_row: Optional[int] = None) -> ColumnMap:
    """Find the heading row and map its columns to rule fields.

    The heading row is the first of the first 15 rows with at least two
    recognised headings, unless header_row (0-based) is given. overrides maps a
    rule field to a heading, for headings the aliases do not know.
    """

    overrides = overrides or {}
    candidates = [header_row] if header_row is not None else range(min(len(rows), 15))
    best: Optional[ColumnMap] = None
    for row_index in candidates:
        headers = list(rows[row_index]) if row_index < len(rows) else []
        fields: Dict[str, int] = {}
        fallbacks: List[int] = []
        for column, header in enumerate(headers):
            matched = _match_header(header)
            if matched == FALLBACK:
                fallbacks.append(column)
            elif matched and matched not in fields:
                fields[matched] = column
        for field_name, header in overrides.items():
            if field_name != FALLBACK and field_name not in HEADER_ALIASES:
                raise ValueError(f'"{field_name}" is not a rule field; use one of: {", ".join(HEADER_ALIASES)}, fallback')
            columns = [column for column, value in enumerate(headers) if _norm(value) == _norm(header)]
            if not columns:
                continue
            if field_name == FALLBACK:
                fallbacks = sorted(set(fallbacks) | set(columns))
                fields = {name: column for name, column in fields.items() if column not in columns}
            else:
                # One column may feed two fields, e.g. a clause name as both title and tags.
                fields[field_name] = columns[0]
                fallbacks = [column for column in fallbacks if column != columns[0]]
        column_map = ColumnMap(header_row=row_index, headers=headers, fields=fields, fallbacks=fallbacks)
        if len(fields) + len(fallbacks) >= 2 or header_row is not None:
            best = column_map
            break
    if best is None:
        raise ValueError("no heading row found: none of the first 15 rows has two recognised headings. Pass --header-row and --map")
    missing = [name for name in ("title",) if name not in best.fields]
    if missing or ("instruction" not in best.fields and "description" not in best.fields):
        raise ValueError(
            f"row {best.header_row + 1} has no column for the rule's title, or for its instruction or description. "
            f'Headings found: {[header for header in best.headers if header]}. Map them with --map, e.g. --map title="Clause"'
        )
    return best


def _priority(value: str) -> Tuple[Optional[str], bool]:
    """The priority named in the cell ("High risk" -> High). The flag is False when the cell names none."""

    folded = value.casefold()
    for priority in _PRIORITIES:
        if re.search(rf"\b{priority}\b", folded):
            return priority.capitalize(), True
    return None, not value.strip()


def _split_tags(value: str) -> List[str]:
    return [tag.strip() for tag in re.split(r"[,;\n]", value) if tag.strip()]


def rows_to_rules(rows: Sequence[Sequence[str]], column_map: ColumnMap) -> Tuple[List[Dict[str, Any]], List[str]]:
    """The rules, as dicts in the request format, and the problems found, each naming its spreadsheet row."""

    rules: List[Dict[str, Any]] = []
    problems: List[str] = []

    def cell(row: Sequence[str], column: Optional[int]) -> str:
        return row[column].strip() if column is not None and column < len(row) else ""

    for row_index in range(column_map.header_row + 1, len(rows)):
        row = rows[row_index]
        if not any(value.strip() for value in row):
            continue
        sheet_row = row_index + 1
        values = {name: cell(row, column) for name, column in column_map.fields.items()}
        if not values.get("title"):
            problems.append(f"row {sheet_row}: no title, skipped")
            continue

        description = values.get("description", "")
        if values.get("unacceptable"):
            description = f"{description}\n{UNACCEPTABLE_LABEL} {values['unacceptable']}".strip()
        rule: Dict[str, Any] = {
            "title": values["title"],
            "instruction": values.get("instruction", ""),
            "description": description,
        }
        if values.get("priority"):
            priority, recognised = _priority(values["priority"])
            if priority:
                rule["priority"] = priority
            elif not recognised:
                problems.append(f'row {sheet_row}: priority "{values["priority"]}" is not Critical, High, Medium or Low; left empty')
        if values.get("tags"):
            rule["tags"] = _split_tags(values["tags"])
        for name in ("rule_id", "guidance", "comments", "rule_type"):
            if values.get(name):
                rule[name] = values[name]

        fallbacks = [cell(row, column) for column in column_map.fallbacks]
        rule["fallbacks"] = [{"instruction": text, "order": order} for order, text in enumerate((text for text in fallbacks if text), start=1)]

        try:
            RuleInfo.model_validate(rule)
        except ValidationError as error:
            reasons = "; ".join(detail["msg"] for detail in error.errors())
            problems.append(f'row {sheet_row} ("{rule["title"][:50]}"): {reasons}; skipped')
            continue
        rules.append(rule)

    return rules, problems


def rules_file_problems(rules: List[Dict[str, Any]]) -> List[str]:
    """Problems that only show across rules: two primary rules with one title, a repeated rule id."""

    try:
        RuleCheckRequest.model_validate({"rulesinformation": rules, "textinformation": []})
    except ValidationError as error:
        return [detail["msg"].removeprefix("Value error, ") for detail in error.errors()]
    return []
