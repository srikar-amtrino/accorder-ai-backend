"""Merge a rules JSON file and a Clause Extraction API output into one playbook review request.

Usage:
    python scripts/merge_playbook_input.py --rules rules.json --extraction extraction.json -o merged.json --show-mapping

The rules file is {"rulesinformation": [...]} (or a bare list of rules) in the usual
format; a rule maps to the clauses whose heading paths (article heading > clause
heading) cover its title. The extraction file is the response of
POST /v1/extract/docx, unchanged; classify is not needed.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.schemas.clause_extraction_output import ClauseExtractionOutput  # noqa: E402
from src.schemas.playbook_review import RuleCheckRequest  # noqa: E402
from src.services.playbook_review.clause_mapping import MappingStatus, clauses_from_extraction, extraction_warnings, map_rules, mapping_counts  # noqa: E402
from src.services.playbook_review.merge_input import build_merged_request  # noqa: E402
from src.services.playbook_review.review_logic import build_rule_groups  # noqa: E402


def _load(path: str) -> Any:
    with open(path, encoding="utf-8-sig") as handle:
        return json.load(handle)


def _print_mapping(request: dict) -> None:
    parsed = RuleCheckRequest.model_validate(request)
    groups, group_warnings = build_rule_groups(parsed.rulesinformation)
    extraction = parsed.clause_extraction or ClauseExtractionOutput(clauses=[])
    clauses = clauses_from_extraction(extraction)
    mappings = map_rules(groups, clauses)

    print(f"\n{len(clauses)} clauses, {len(groups)} rule groups ({len(parsed.rulesinformation)} rules)")
    for warning in group_warnings + extraction_warnings(clauses):
        print(f"  ! {warning}")
    print("\nMapping:", ", ".join(f"{status} {count}" for status, count in mapping_counts(mappings).items() if count))
    for mapping in mappings:
        if mapping.status is MappingStatus.MAPPED:
            where = "; ".join(f"{match.clause.name} ({match.coverage:.0%})" for match in mapping.matches)
            if mapping.linked_unit_ids:
                where += f"  (linked: {', '.join(mapping.linked_unit_ids)})"
        else:
            where = "search"
            if mapping.near_misses:
                where += f", near misses first: {'; '.join(f'{match.clause.name} ({match.coverage:.0%})' for match in mapping.near_misses)}"
        print(f"  {mapping.rule_title[:40]:40} {mapping.status.value:11} {where}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rules", required=True, help="Rules JSON file")
    parser.add_argument("--extraction", required=True, help="Clause Extraction API output JSON file")
    parser.add_argument("-o", "--output", help="Where to write the merged request; printed when omitted")
    parser.add_argument("--party-represented", help="Party the reviewer represents, e.g. Company")
    parser.add_argument("--agreement-type", help="e.g. MSA")
    parser.add_argument("--playbook-id")
    parser.add_argument("--playbook-version")
    parser.add_argument("--playbook-type")
    parser.add_argument("--no-text", action="store_true", help="Leave textinformation empty instead of rebuilding it from the extraction")
    parser.add_argument("--show-mapping", action="store_true", help="Print how each rule maps to the extracted clauses")
    args = parser.parse_args()

    overrides = {
        "party_represented": args.party_represented,
        "agreement_type": args.agreement_type,
        "playbook_id": args.playbook_id,
        "playbook_version": args.playbook_version,
        "playbook_type": args.playbook_type,
    }
    try:
        request, warnings = build_merged_request(_load(args.rules), _load(args.extraction), overrides, include_text=not args.no_text)
    except ValueError as error:
        print(f"Could not build the request: {error}", file=sys.stderr)
        return 1

    for warning in warnings:
        print(f"  ! {warning}")
    text = json.dumps(request, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"Wrote {args.output}: {len(request['rulesinformation'])} rules, {len(request['textinformation'])} paragraphs, {len(request['clause_extraction']['clauses'])} clauses")
    else:
        print(text)

    if args.show_mapping:
        _print_mapping(request)
    return 0


if __name__ == "__main__":
    sys.exit(main())
