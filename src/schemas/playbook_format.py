"""The legal team's playbook format, and how it becomes the rules the review runs on.

The legal team keeps a playbook as a sheet with one row per rule:

    Source Clause Heading | Rule Title | Instructions | Preferred Position | Source Clause | Risk Level |
    Fallback 1 – Guidance | Fallback 1 – Language | Fallback 2 – Guidance | Fallback 2 – Language

As JSON that is {"Playbook": [{"Rule Title": "...", ...}, ...], "Use and review": [...]}.

Three things about it shape the conversion:

- Titles repeat the template's clause headings by design: "Term and Termination" can be two rules. Rules are told
  apart by their id, numbered from the row order (R01, R02, ...) when the playbook has no id column.
- A fallback is a targeted amendment, not a position of its own. Its Guidance names the concession, its Language is
  the approved wording, and everything in the preferred position it does not touch still applies.
- Source Clause gives section numbers of the company's own template. They mean nothing in the contract under review,
  so they are returned to the reviewer but never used to find a clause.

Nothing here depends on the rule schema, so the schema can use it to accept a playbook as it is.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

# Column -> the rule field it fills. Headings are compared without case, spaces, dashes or other punctuation.
_COLUMNS = {
    "sourceclauseheading": "clause_heading",
    "clauseheading": "clause_heading",
    "ruletitle": "title",
    "title": "title",
    "instructions": "instruction",
    "instruction": "instruction",
    "preferredposition": "preferred_position",
    "sourceclause": "source_clause",
    "risklevel": "priority",
    "priority": "priority",
    "ruleid": "rule_id",
    "tags": "tags",
    "comments": "comments",
}
_FALLBACK_COLUMN = re.compile(r"fallback(\d+)(guidance|language)")
# The columns that mark a row as the legal team's format rather than a rule in the request format.
_SIGNATURE = {"preferredposition", "fallback1guidance", "fallback1language"}
_PLAYBOOK_KEY = "playbook"
_PRIORITIES = ("critical", "high", "medium", "low")


def _norm(heading: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(heading or "").casefold())


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def is_playbook_row(row: Any) -> bool:
    """Whether a row is in the legal team's format. A rule in the request format uses snake_case names, which never count."""

    if not isinstance(row, dict) or "instruction" in row or "preferred_position" in row:
        return False
    columns = {_norm(key) for key in row}
    return "ruletitle" in columns and bool(columns & _SIGNATURE)


def playbook_rows(payload: Any) -> Optional[List[Any]]:
    """The rows of a playbook in the legal team's format: the "Playbook" sheet of an export, or the bare list of its rows. None for anything else."""

    if isinstance(payload, dict):
        rows: Optional[List[Any]] = next((value for key, value in payload.items() if _norm(key) == _PLAYBOOK_KEY and isinstance(value, list)), None)
        # A sheet named "Playbook" is the legal team's whatever is in it: a bad row is reported, not passed over.
        return rows
    if isinstance(payload, list) and any(is_playbook_row(row) for row in payload):
        return payload
    return None


def _priority(value: str) -> Optional[str]:
    folded = value.casefold()
    return next((priority.capitalize() for priority in _PRIORITIES if re.search(rf"\b{priority}\b", folded)), None)


def _convert_row(row: Dict[str, Any], number: int) -> Tuple[Dict[str, Any], List[str]]:
    """One row as a rule in the request format, and what is wrong with it."""

    fields: Dict[str, str] = {}
    fallbacks: Dict[int, Dict[str, str]] = {}
    for heading, value in row.items():
        key, text = _norm(heading), _text(value)
        fallback = _FALLBACK_COLUMN.fullmatch(key)
        if fallback and text:
            fallbacks.setdefault(int(fallback.group(1)), {})[fallback.group(2)] = text
        elif key in _COLUMNS and text:
            fields.setdefault(_COLUMNS[key], text)

    title = fields.get("title") or fields.get("clause_heading") or ""
    preferred = fields.get("preferred_position", "")
    rule: Dict[str, Any] = {
        "rule_id": fields.get("rule_id") or f"R{number:02d}",
        "title": title,
        "instruction": fields.get("instruction") or preferred,
        # Clients that only know title / instruction / description still show the preferred position.
        "description": preferred,
        "preferred_position": preferred or None,
        "clause_heading": fields.get("clause_heading") or title,
        "source_clause": fields.get("source_clause"),
        "comments": fields.get("comments"),
        "fallbacks": [],
    }
    if fields.get("tags"):
        rule["tags"] = [tag.strip() for tag in re.split(r"[,;\n]", fields["tags"]) if tag.strip()]

    problems = []
    if not title:
        problems.append("no Rule Title")
    if not preferred and not fields.get("instruction"):
        problems.append("no Preferred Position or Instructions")
    if fields.get("priority"):
        rule["priority"] = _priority(fields["priority"])
        if rule["priority"] is None:
            problems.append(f'Risk Level "{fields["priority"]}" is not Critical, High, Medium or Low')
    for order, (column, parts) in enumerate(sorted(fallbacks.items()), start=1):
        guidance, language = parts.get("guidance", ""), parts.get("language", "")
        if not language:
            problems.append(f"Fallback {column} has Guidance but no Language")
        rule["fallbacks"].append({"instruction": guidance or language, "approved_language": language or None, "order": order})
    return rule, problems


def rules_from_playbook(rows: List[Any]) -> List[Dict[str, Any]]:
    """The playbook's rules in the request format. ValueError names every row that cannot be used, so none is dropped silently."""

    rules, problems = [], []
    for number, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            problems.append(f"rule {number}: not a row of columns")
            continue
        if not any(_text(value) for value in row.values()):
            continue
        rule, row_problems = _convert_row(row, number)
        problems.extend(f'rule {number} ("{rule["title"][:60]}"): {problem}' for problem in row_problems)
        rules.append(rule)
    if problems:
        raise ValueError("the playbook has rows that cannot be reviewed: " + "; ".join(problems))
    if not rules:
        raise ValueError("the playbook has no rules")
    return rules
