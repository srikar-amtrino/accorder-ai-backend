"""Combine a playbook's rules with the Clause Extraction API's output into one playbook review request.

Until Salesforce and the extractor are connected to this service, the two come
as separate JSON files: the rules in the usual `rulesinformation` format, and
the extractor's response for the document. This builds the request the
playbook review endpoint accepts from them.

The extractor output is embedded unchanged as `clause_extraction`. The review
still reads the document as `textinformation` paragraphs, so when the rules
file does not carry them, they are rebuilt from the extraction: one entry per
clause or complete lead-in, in document order, under the id of its first
paragraph. The ids are the Word file's own when it has them, otherwise the
extractor's (P00001, ...).
"""

from typing import Any, Dict, List, Optional, Tuple

from src.schemas.clause_extraction_output import ClauseExtractionOutput
from src.schemas.playbook_format import playbook_rows, rules_from_playbook
from src.schemas.playbook_review import RuleCheckRequest, TextInfo

REQUEST_METADATA_KEYS = ("playbook_id", "playbook_version", "playbook_type", "agreement_type", "party_represented", "review_scope", "scope_para_ids", "include_details")


def rules_from_payload(payload: Any) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """The rules and any request metadata from a rules file.

    The file is a bare list of rules, {"rulesinformation": [...], ...}, or a playbook in the legal team's own format:
    {"Playbook": [...], "Use and review": [...]} or the bare list of its rows.
    """

    rows = playbook_rows(payload)
    if rows is not None:
        return rules_from_playbook(rows), {}
    if isinstance(payload, list):
        return payload, {}
    if isinstance(payload, dict) and isinstance(payload.get("rulesinformation"), list):
        extras = {key: value for key, value in payload.items() if key != "rulesinformation"}
        return payload["rulesinformation"], extras
    raise ValueError('the rules file must be a list of rules or an object with a "rulesinformation" or "Playbook" list')


def text_information_from_extraction(extraction: ClauseExtractionOutput) -> Tuple[List[Dict[str, str]], List[str]]:
    """Stand-in document paragraphs built from the extraction, in document order."""

    place = extraction.document_order()
    units: List[Tuple[int, str, str]] = []
    warnings: List[str] = []
    multi_paragraph = []
    cut_short = []

    for clause in extraction.clauses:
        if not clause.paragraph_ids or not clause.text.strip():
            continue
        if len(clause.paragraph_ids) > 1:
            multi_paragraph.append(clause.unit_id)
        units.append((place[clause.unit_id], clause.paragraph_ids[0], clause.text.strip()))

    for unit in extraction.non_clause_units:
        if not unit.paragraph_ids or not unit.text_start.strip():
            continue
        if not unit.text_is_complete:
            cut_short.append(f"{unit.kind or 'text'} {unit.unit_id}")
            continue
        units.append((place[unit.unit_id], unit.paragraph_ids[0], unit.text_start.strip()))

    units.sort(key=lambda unit: unit[0])
    # Exhibits and schedules follow the body of the agreement.
    units += [(len(units), clause.paragraph_ids[0], clause.text.strip()) for clause in extraction.attachment_clauses if clause.paragraph_ids and clause.text.strip()]
    seen = set()
    paragraphs = []
    for _, paragraph_id, text in units:
        if paragraph_id in seen:
            warnings.append(f"Paragraph {paragraph_id} starts more than one extracted unit; only the first was kept.")
            continue
        seen.add(paragraph_id)
        paragraphs.append({"paraindetifier": paragraph_id, "text": text})

    if multi_paragraph:
        warnings.append(f"{len(multi_paragraph)} clause(s) span more than one paragraph and were kept whole under their first paragraph id: {', '.join(multi_paragraph)}")
    if cut_short:
        warnings.append(
            f"The extractor sent only the opening of {len(cut_short)} non-clause unit(s), so they were left out: {', '.join(cut_short)}. "
            "Call the extractor with ?include_steps=true to have them read."
        )
    return paragraphs, warnings


def with_text_from_extraction(request: RuleCheckRequest) -> Tuple[RuleCheckRequest, List[str]]:
    """The request with its document paragraphs built from the clause extraction when it was sent without them.

    Paragraphs that were sent are always kept: they carry the caller's own ids (Word's, for the add-in).
    """

    if request.textinformation or request.clause_extraction is None:
        return request, []
    paragraphs, warnings = text_information_from_extraction(request.clause_extraction)
    text = [TextInfo(paraindetifier=paragraph["paraindetifier"], text=paragraph["text"]) for paragraph in paragraphs]
    return request.model_copy(update={"textinformation": text}), warnings


def build_merged_request(
    rules_payload: Any,
    extraction_payload: Dict[str, Any],
    overrides: Optional[Dict[str, Any]] = None,
    include_text: bool = True,
) -> Tuple[Dict[str, Any], List[str]]:
    """The merged request, validated against RuleCheckRequest, and the warnings raised while building it.

    overrides sets request metadata such as party_represented; a value of None leaves the rules file's value in place.
    """

    rules, extras = rules_from_payload(rules_payload)
    extraction = ClauseExtractionOutput.model_validate(extraction_payload)
    warnings: List[str] = []

    request: Dict[str, Any] = {"rulesinformation": rules}
    for key in REQUEST_METADATA_KEYS:
        if extras.get(key) is not None:
            request[key] = extras[key]
    for key, value in (overrides or {}).items():
        if value is not None:
            request[key] = value

    if extras.get("textinformation"):
        request["textinformation"] = extras["textinformation"]
    elif include_text:
        paragraphs, text_warnings = text_information_from_extraction(extraction)
        request["textinformation"] = paragraphs
        warnings.extend(text_warnings)
    else:
        request["textinformation"] = []

    request["clause_extraction"] = extraction_payload

    RuleCheckRequest.model_validate(request)
    return request, warnings
