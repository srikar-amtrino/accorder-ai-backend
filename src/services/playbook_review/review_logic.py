"""From a playbook's rules and the model's assessments to the review the add-in receives.

A playbook review answers one question per rule: does the contract meet the
rule's primary position, and if not, does it meet one of the rule's approved
fallback positions? The model is asked exactly that, several times over, and
this module does the rest in plain code:

- rules and their fallbacks are gathered into groups, whether a fallback
  arrives inside its rule or as a rule of its own under the same title;
- a fallback with approved language is shown to the model as an amendment to
  the primary position, so a contract is never passed on a concession alone
  while it misses the rest of the position;
- the outcome of a rule is the one most of the independent assessments reach,
  and the share that reach it is the confidence. A tie goes to the less
  favourable outcome, so a split is looked at rather than passed;
- the paragraph, the quoted words and the linked paragraphs are checked
  against the document, and anything that is not there is dropped;
- the severity of a finding is the rule's priority. The model's own view of
  severity is used only for a rule sent without a priority;
- every rule sent gets a result, and a rule that could not be assessed is
  reported as an error, never left out.

Nothing here calls a model.
"""

import html
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from src.schemas.clause_extraction_output import natural_key
from src.schemas.playbook_review import (
    MET,
    NOT_ADDRESSED,
    NOT_MET,
    FallbackReview,
    FindingType,
    MissingClause,
    ParagraphEdit,
    PlayBookReviewResponse,
    ResponseStatus,
    ReviewDetails,
    ReviewOutcome,
    ReviewScope,
    ReviewSummary,
    RuleAssessment,
    RuleCheckRequest,
    RuleDraft,
    RuleInfo,
    RuleReviewResult,
)

# Limits the playbook specification sets on a rule. A rule outside them is still reviewed, with a warning.
TITLE_MIN_CHARS = 3
TITLE_MAX_CHARS = 150
INSTRUCTION_MAX_CHARS = 10000
DESCRIPTION_MAX_CHARS = 2000

PRIMARY = "primary"

# When the assessments split evenly, the outcome further up this list wins.
_OUTCOME_RANK = {ReviewOutcome.ISSUE: 3, ReviewOutcome.NOT_FOUND: 2, ReviewOutcome.MEETS_FALLBACK: 1, ReviewOutcome.COMPLIANT: 0}

_NOT_MET_OUTCOMES = (ReviewOutcome.ISSUE, ReviewOutcome.MEETS_FALLBACK, ReviewOutcome.NOT_FOUND)


class PlaybookReviewError(RuntimeError):
    """The review could not be carried out: no rule received a usable assessment."""


@dataclass(frozen=True)
class Position:
    """One position of a rule: the primary one (index 0) or a fallback (1, 2, ...)."""

    index: int
    instruction: str
    description: str
    fallback_id: Optional[str] = None
    # Primary: the position the company wants, when instruction says what to verify instead.
    preferred_position: str = ""
    # Fallback: the company's wording for the concession. With it, the fallback amends the primary position rather than replacing it.
    approved_language: str = ""
    # The input rule this position was sent as; None for a fallback nested inside its rule.
    rule_index: Optional[int] = None

    @property
    def label(self) -> str:
        return PRIMARY if self.index == 0 else f"fallback_{self.index}"


@dataclass(frozen=True)
class RuleGroup:
    """A primary rule with its fallback positions, in order of preference."""

    index: int
    rule: RuleInfo
    positions: Tuple[Position, ...]

    @property
    def rule_index(self) -> int:
        return self.positions[0].rule_index or 0


@dataclass
class Decision:
    """What the assessments, taken together, say about one rule."""

    outcome: ReviewOutcome
    matched_position: Optional[int] = None
    confidence: Optional[float] = None
    verdicts: Dict[int, str] = field(default_factory=dict)
    reasons: Dict[int, str] = field(default_factory=dict)
    para_identifier: str = ""
    matched_clause_name: str = ""
    quote: str = ""
    linked_para_identifiers: List[str] = field(default_factory=list)
    finding_type: Optional[FindingType] = None
    severity: str = "Medium"
    in_scope: bool = True


# ----------------------------------------------------------------------------
# Rules
# ----------------------------------------------------------------------------


def _title_key(title: str) -> str:
    return " ".join(title.lower().split())


def _primary_position(rule: RuleInfo, rule_index: int) -> Position:
    return Position(index=0, instruction=rule.instruction, description=rule.description, preferred_position=rule.preferred_position or "", rule_index=rule_index)


def build_rule_groups(rules: Sequence[RuleInfo]) -> Tuple[List[RuleGroup], List[str]]:
    """Gather the rules into groups of a primary position and its fallbacks.

    A fallback nested in its rule comes first, by its order; a fallback sent as
    a rule of its own joins the primary rule with the same title, in the order
    sent. A fallback rule with no primary rule of that title is reviewed on its
    own, and a warning says so.
    """

    warnings: List[str] = []
    primary_by_title: Dict[str, int] = {}
    members: Dict[int, List[Position]] = {}

    for rule_index, rule in enumerate(rules):
        if rule.is_fallback:
            continue
        primary_by_title[_title_key(rule.title)] = rule_index
        positions = [_primary_position(rule, rule_index)]
        ordered = sorted(enumerate(rule.fallbacks), key=lambda item: (item[1].order is None, item[1].order or 0, item[0]))
        for _, fallback in ordered:
            positions.append(
                Position(
                    index=len(positions),
                    instruction=fallback.instruction,
                    description=fallback.description or "",
                    fallback_id=fallback.fallback_id,
                    approved_language=fallback.approved_language or "",
                )
            )
        members[rule_index] = positions

    for rule_index, rule in enumerate(rules):
        if not rule.is_fallback:
            continue
        owner = primary_by_title.get(_title_key(rule.title))
        if owner is None:
            warnings.append(f'Fallback rule "{rule.title}" has no primary rule with the same title; it was reviewed on its own.')
            members[rule_index] = [_primary_position(rule, rule_index)]
            continue
        positions = members[owner]
        positions.append(Position(index=len(positions), instruction=rule.instruction, description=rule.description, fallback_id=rule.rule_id, rule_index=rule_index))

    groups = [RuleGroup(index=group_index, rule=rules[rule_index], positions=tuple(members[rule_index])) for group_index, rule_index in enumerate(sorted(members))]
    return groups, warnings


def rule_limit_warnings(rules: Sequence[RuleInfo]) -> List[str]:
    """Rules outside the limits the playbook specification sets. They are reviewed all the same."""

    warnings: List[str] = []
    for rule in rules:
        if not TITLE_MIN_CHARS <= len(rule.title) <= TITLE_MAX_CHARS:
            warnings.append(f'Rule "{rule.title[:60]}": the title should be {TITLE_MIN_CHARS} to {TITLE_MAX_CHARS} characters.')
        if len(rule.instruction) > INSTRUCTION_MAX_CHARS:
            warnings.append(f'Rule "{rule.title[:60]}": the instruction is longer than {INSTRUCTION_MAX_CHARS} characters.')
        if len(rule.description) > DESCRIPTION_MAX_CHARS:
            warnings.append(f'Rule "{rule.title[:60]}": the description is longer than {DESCRIPTION_MAX_CHARS} characters.')
        if not rule.instruction.strip():
            warnings.append(f'Rule "{rule.title[:60]}": there is no instruction; it was reviewed against its description.')
    return warnings


# ----------------------------------------------------------------------------
# What the model is shown
# ----------------------------------------------------------------------------


def document_paragraphs(request: RuleCheckRequest) -> Dict[str, str]:
    """The document's non-empty paragraphs by identifier, in document order, with HTML entities decoded."""

    paragraphs: Dict[str, str] = {}
    for paragraph in request.textinformation:
        text = html.unescape(paragraph.text).strip()
        if text and paragraph.paraindetifier not in paragraphs:
            paragraphs[paragraph.paraindetifier] = text
    return paragraphs


def render_document(paragraphs: Dict[str, str], labels: Optional[Dict[str, str]] = None) -> str:
    """The document as the model reads it. labels, by paragraph id, give the clause a paragraph starts.

    Word numbers clauses itself, so "9(b)" is usually not in the text. Without the labels the model could neither
    follow a reference to Section 9(b) nor name it in a finding.
    """

    if not labels:
        lines = [f"[{identifier}] {text}" for identifier, text in paragraphs.items()]
        return "CONTRACT PARAGRAPHS\nEach paragraph is shown as [id] text.\n\n" + "\n".join(lines)
    lines = [f"[{identifier}] <{labels[identifier]}> {text}" if identifier in labels else f"[{identifier}] {text}" for identifier, text in paragraphs.items()]
    intro = "Each paragraph is shown as [id] <clause number and headings> text. The part in angle brackets locates the clause; it is not part of the contract's text."
    return f"CONTRACT PARAGRAPHS\n{intro}\n\n" + "\n".join(lines)


def render_review_context(request: RuleCheckRequest) -> str:
    lines = []
    if request.agreement_type:
        lines.append(f"Agreement type: {request.agreement_type}")
    if request.party_represented:
        lines.append(f"The reviewer represents: {request.party_represented}")
    if request.playbook_type:
        lines.append(f"Playbook type: {request.playbook_type}")
    return "\n".join(lines)


def _position_payload(position: Position) -> Dict[str, object]:
    if position.preferred_position:
        payload: Dict[str, object] = {"position": position.index, "kind": PRIMARY, "preferred_position": position.preferred_position, "verify": position.instruction}
        # A playbook in the legal team's format repeats its preferred position as the description; it is shown once.
        if position.description and position.description != position.preferred_position:
            payload["description"] = position.description
        return payload
    if position.approved_language:
        payload = {"position": position.index, "kind": "fallback_amendment", "concession": position.instruction, "approved_language": position.approved_language}
    else:
        payload = {"position": position.index, "kind": PRIMARY if position.index == 0 else "fallback", "instruction": position.instruction}
    if position.description:
        payload["description"] = position.description
    return payload


def _rule_names(rule: RuleInfo) -> Dict[str, str]:
    names = {"title": rule.title}
    if _title_key(rule.heading) != _title_key(rule.title):
        names["clause_heading"] = rule.heading
    return names


def render_rule_topics(groups: Sequence[RuleGroup]) -> str:
    """The subject of every rule, for the missing-clauses check: its title and the opening of its instruction."""

    lines = []
    for group in groups:
        instruction = " ".join((group.rule.instruction or group.rule.description).split())
        lines.append(f"- {group.rule.title}: {instruction[:300]}")
    return "\n".join(lines)


def render_rules(groups: Sequence[RuleGroup], hints: Optional[Dict[int, Dict[str, Any]]] = None) -> str:
    """The rules of one assessment call, as JSON. hints, by group index, say where in the contract to look first."""

    payload = []
    for group in groups:
        entry: Dict[str, Any] = {"rule_index": group.index, **_rule_names(group.rule), "positions": [_position_payload(position) for position in group.positions]}
        if hints and group.index in hints:
            entry["where_to_look"] = hints[group.index]
        payload.append(entry)
    return json.dumps(payload, indent=1, ensure_ascii=False)


# ----------------------------------------------------------------------------
# Deciding
# ----------------------------------------------------------------------------


def _sample_outcome(assessment: RuleAssessment, group: RuleGroup) -> Tuple[ReviewOutcome, Optional[int]]:
    """The outcome one assessment implies: the most preferred position it finds met."""

    verdicts = {verdict.position: verdict.verdict for verdict in assessment.positions}
    primary = verdicts.get(0, NOT_MET)
    if primary == MET:
        return ReviewOutcome.COMPLIANT, 0
    for position in group.positions[1:]:
        if verdicts.get(position.index) == MET:
            return ReviewOutcome.MEETS_FALLBACK, position.index
    if primary == NOT_ADDRESSED:
        return ReviewOutcome.NOT_FOUND, None
    return ReviewOutcome.ISSUE, None


_QUOTE_FOLDS = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', " ": " "})


def _fold_for_match(text: str) -> str:
    return " ".join(text.translate(_QUOTE_FOLDS).split()).lower()


def _verified_quote(quote: str, paragraph_text: str) -> str:
    """The quote, when its words are in the paragraph; otherwise nothing. An unverifiable quote is never shown."""

    cleaned = quote.strip().strip("\"'“”").strip()
    cleaned = re.sub(r"^(\.\.\.|…)\s*|\s*(\.\.\.|…)$", "", cleaned)
    if not cleaned or not paragraph_text:
        return ""
    return cleaned if _fold_for_match(cleaned) in _fold_for_match(paragraph_text) else ""


def decide(group: RuleGroup, samples: Sequence[RuleAssessment], paragraphs: Dict[str, str], expected: int = 0) -> Decision:
    """Combine the independent assessments of one rule into its decision.

    expected is the number of assessments asked for: one that failed or came back unusable counts
    against the confidence, so a rule decided by the only sample left is not reported as certain.
    """

    valid = [sample for sample in samples if any(verdict.position == 0 for verdict in sample.positions)]
    if not valid:
        return Decision(outcome=ReviewOutcome.ERROR)

    outcomes = [_sample_outcome(sample, group) for sample in valid]
    votes = Counter(outcomes)
    winner = max(votes, key=lambda key: (votes[key], _OUTCOME_RANK[key[0]], key[1] or 0))
    outcome, matched_position = winner
    agreeing = [sample for sample, sample_outcome in zip(valid, outcomes) if sample_outcome == winner]

    anchor = ""
    if outcome is not ReviewOutcome.NOT_FOUND:
        anchors = Counter(sample.para_identifier for sample in agreeing if sample.para_identifier in paragraphs)
        anchor = anchors.most_common(1)[0][0] if anchors else ""
    representative = next((sample for sample in agreeing if sample.para_identifier == anchor), agreeing[0])

    # Each position's verdict is counted among the samples that reached the winning outcome: a sample that
    # found position 0 met marks every fallback met as a matter of course, which says nothing about them.
    verdicts: Dict[int, str] = {}
    for position in group.positions:
        counted = Counter(verdict.verdict for sample in agreeing for verdict in sample.positions if verdict.position == position.index)
        majority = max(counted, key=lambda verdict: (counted[verdict], verdict != MET)) if counted else NOT_MET
        verdicts[position.index] = majority
    # The per-position verdicts must tell the same story as the outcome.
    for position in group.positions:
        if outcome is ReviewOutcome.COMPLIANT:
            met = position.index == 0 or verdicts[position.index] == MET
        elif outcome is ReviewOutcome.MEETS_FALLBACK:
            # Fallbacks run from most to least preferred: once the contract meets one, every later one is met as well.
            met = position.index >= (matched_position or 0)
        else:
            met = False
        if met:
            verdicts[position.index] = MET
        elif verdicts[position.index] == MET:
            verdicts[position.index] = NOT_MET
    if outcome is ReviewOutcome.NOT_FOUND:
        verdicts[0] = NOT_ADDRESSED

    reasons: Dict[int, str] = {}
    for position in group.positions:
        for sample in [representative, *agreeing, *valid]:
            reason = next((verdict.reason for verdict in sample.positions if verdict.position == position.index and verdict.verdict == verdicts[position.index] and verdict.reason), "")
            if reason:
                reasons[position.index] = reason
                break

    if outcome is ReviewOutcome.MEETS_FALLBACK and matched_position:
        for position in group.positions[matched_position + 1 :]:
            reasons[position.index] = f"Not needed: the contract already meets fallback {matched_position}, which the client prefers to this one."

    finding_type: Optional[FindingType] = None
    if outcome is ReviewOutcome.NOT_FOUND:
        finding_type = FindingType.OMISSION
    elif outcome is not ReviewOutcome.COMPLIANT:
        finding_type = FindingType(representative.finding_type) if representative.finding_type else FindingType.DEVIATION

    linked: List[str] = []
    if anchor:
        for identifier in representative.linked_para_identifiers:
            if identifier in paragraphs and identifier != anchor and identifier not in linked:
                linked.append(identifier)

    # The first quote that is really in the anchored paragraph, starting with the representative's.
    same_anchor = [representative, *(sample for sample in agreeing if sample.para_identifier == anchor)]
    quote = next((verified for verified in (_verified_quote(sample.quote, paragraphs.get(anchor, "")) for sample in same_anchor) if verified), "")

    return Decision(
        outcome=outcome,
        matched_position=matched_position,
        confidence=round(votes[winner] / max(len(valid), expected), 2),
        verdicts=verdicts,
        reasons=reasons,
        para_identifier=anchor,
        matched_clause_name=representative.matched_clause_name if anchor else "",
        quote=quote,
        linked_para_identifiers=linked,
        finding_type=finding_type,
        severity=Counter(sample.severity for sample in agreeing).most_common(1)[0][0],
    )


def mark_scope(request: RuleCheckRequest, decisions: Dict[int, Decision]) -> None:
    """Flag the decisions that lie outside a selected or changed scope.

    A finding is in scope when its anchored paragraph, or a paragraph it was
    read together with, is in scope. A rule that could not be assessed stays in
    scope: nothing is known about where it lands.
    """

    if request.review_scope is ReviewScope.ALL:
        return
    scope: Set[str] = set(request.scope_para_ids)
    for decision in decisions.values():
        if decision.outcome is ReviewOutcome.ERROR:
            continue
        touched = {decision.para_identifier, *decision.linked_para_identifiers} - {""}
        decision.in_scope = bool(touched & scope)


# ----------------------------------------------------------------------------
# Drafting
# ----------------------------------------------------------------------------


def positions_to_draft(group: RuleGroup, decision: Decision) -> List[Position]:
    """The positions a redraft is wanted for: the primary one, and every fallback preferred to whatever the contract already meets."""

    if not decision.in_scope or decision.outcome not in _NOT_MET_OUTCOMES:
        return []
    if decision.outcome is ReviewOutcome.NOT_FOUND:
        return [group.positions[0]]
    if not decision.para_identifier:
        return []
    limit = decision.matched_position if decision.outcome is ReviewOutcome.MEETS_FALLBACK else len(group.positions)
    return [position for position in group.positions[: limit or 0] if decision.verdicts.get(position.index) != MET]


def paragraph_owners(decisions: Mapping[int, Decision], drafted: Collection[int]) -> Dict[str, Set[int]]:
    """The redrafted rule groups anchored at each paragraph. A paragraph's redraft belongs to the rules anchored there.

    Only the rules in drafted count: a compliant or out-of-scope rule is not redrafted, so it does not keep
    another rule's fix off its paragraph.
    """

    owners: Dict[str, Set[int]] = {}
    for index, decision in decisions.items():
        if index in drafted and decision.para_identifier:
            owners.setdefault(decision.para_identifier, set()).add(index)
    return owners


def _owned_by_others(index: int, owners: Optional[Mapping[str, Set[int]]]) -> Set[str]:
    """The paragraphs another rule is anchored at and this one is not: that rule's own redraft covers them."""

    return {identifier for identifier, indexes in (owners or {}).items() if index not in indexes}


def render_draft_rules(items: Sequence[Tuple[RuleGroup, Decision]], owners: Optional[Mapping[str, Set[int]]] = None) -> str:
    """The rules of one drafting call, as JSON. owners, the rules anchored at each paragraph, keeps a rule off another rule's paragraph."""

    payload = []
    for group, decision in items:
        entry: Dict[str, object] = {"rule_index": group.index, **_rule_names(group.rule)}
        if decision.outcome is ReviewOutcome.NOT_FOUND:
            entry["not_addressed"] = True
        else:
            entry["paragraph_to_redraft"] = decision.para_identifier
            if decision.linked_para_identifiers:
                entry["read_together_with"] = decision.linked_para_identifiers
            others = _owned_by_others(group.index, owners) - {decision.para_identifier}
            if others:
                entry["redrafted_by_other_rules"] = sorted(others, key=natural_key)
        if decision.reasons.get(0):
            entry["shortfall"] = decision.reasons[0]
        positions = positions_to_draft(group, decision)
        # An amendment only makes sense against the position it amends.
        if positions and positions[0].index and any(position.approved_language for position in positions):
            entry["preferred_position"] = group.positions[0].preferred_position or group.positions[0].instruction
        entry["positions"] = [_position_payload(position) for position in positions]
        payload.append(entry)
    return json.dumps(payload, indent=1, ensure_ascii=False)


# ----------------------------------------------------------------------------
# The response
# ----------------------------------------------------------------------------


def _status(outcome: ReviewOutcome, rule: RuleInfo, severity: str) -> ResponseStatus:
    if outcome is ReviewOutcome.COMPLIANT:
        return ResponseStatus.GOOD
    if outcome is ReviewOutcome.NOT_FOUND:
        return ResponseStatus.NOT_FOUND
    if outcome is ReviewOutcome.ERROR:
        return ResponseStatus.ERROR
    return ResponseStatus(rule.priority.value if rule.priority else severity)


# A clause number at the start of a paragraph, such as "7 " or "4(b) ".
_LEADING_NUMBER = re.compile(r"^\s*\d+(?:\.\d+)*(?:\([a-z0-9]+\))*\.?\s+(?=[A-Z])")


def _own_numbering(fix: str, original: str) -> str:
    """The fix without a clause number the paragraph itself does not start with: the number comes from the label the review shows, not from the text."""

    match = _LEADING_NUMBER.match(fix)
    return fix[match.end() :] if match and not _LEADING_NUMBER.match(original) else fix


@dataclass
class _Redraft:
    """The wording drafted for one position: the anchored paragraph and any other paragraph it needs."""

    fix: str = ""
    other_edits: List[ParagraphEdit] = field(default_factory=list)


def _redraft(draft: Optional[RuleDraft], position: int, anchor: str, paragraphs: Dict[str, str], excluded: Collection[str] = ()) -> _Redraft:
    """The redraft for one position.

    A replacement that leaves its paragraph as it was, names a paragraph the
    contract does not have, or rewrites a paragraph in excluded (another
    rule's, which that rule redrafts itself) is dropped: two rules must not
    offer conflicting wording for the same paragraph.
    """

    drafted = next((item for item in draft.positions if item.position == position), None) if draft else None
    if drafted is None:
        return _Redraft()
    original = paragraphs.get(anchor, "")
    fix = _own_numbering(drafted.suggested_fix, original)
    fix = "" if fix.strip() == original.strip() else fix
    edits: List[ParagraphEdit] = []
    for edit in drafted.other_edits:
        target = edit.para_identifier
        allowed = target in paragraphs and target != anchor and target not in excluded and target not in {kept.para_identifier for kept in edits}
        if allowed and edit.suggested_fix and edit.suggested_fix.strip() != paragraphs[target].strip():
            edits.append(ParagraphEdit(para_identifier=target, suggested_fix=_own_numbering(edit.suggested_fix, paragraphs[target])))
    return _Redraft(fix=fix, other_edits=edits)


def _wrap(rule: RuleInfo, content: RuleReviewResult) -> PlayBookReviewResponse:
    return PlayBookReviewResponse(rule_title=rule.title, rule_type=rule.rule_type, rule_instruction=rule.instruction, rule_description=rule.description, content=content)


def _fallback_reviews(group: RuleGroup, decision: Decision, draft: Optional[RuleDraft], paragraphs: Dict[str, str], excluded: Collection[str] = ()) -> List[FallbackReview]:
    """Each fallback of a rule the contract does not meet at its preferred position. Nothing for a met, missing or failed rule."""

    if decision.outcome not in (ReviewOutcome.ISSUE, ReviewOutcome.MEETS_FALLBACK):
        return []
    reviews = []
    for position in group.positions[1:]:
        verdict = MET if decision.verdicts.get(position.index) == MET else NOT_MET
        redraft = _redraft(draft, position.index, decision.para_identifier, paragraphs, excluded) if verdict != MET else _Redraft()
        reviews.append(
            FallbackReview(
                position=position.index,
                fallback_id=position.fallback_id,
                verdict=verdict,
                reason=decision.reasons.get(position.index, ""),
                approved_language=position.approved_language or None,
                suggested_fix=redraft.fix,
                other_edits=redraft.other_edits,
            )
        )
    return reviews


def _error_reason() -> str:
    return "This rule could not be evaluated. Run the review again to check it."


def build_results(
    request: RuleCheckRequest,
    groups: Sequence[RuleGroup],
    decisions: Dict[int, Decision],
    drafts: Dict[int, RuleDraft],
    paragraphs: Dict[str, str],
    extra_fields: Optional[Dict[int, Dict[str, Any]]] = None,
    owners: Optional[Mapping[str, Set[int]]] = None,
) -> List[PlayBookReviewResponse]:
    """One result per rule sent, in the order sent. extra_fields, by group index, go into each result's details.

    owners, the rules anchored at each paragraph (paragraph_owners), keeps a
    rule's other_edits off paragraphs another rule redrafts.
    """

    rules = request.rulesinformation
    extra_fields = extra_fields or {}
    by_rule_index: Dict[int, PlayBookReviewResponse] = {}

    for group in groups:
        decision = decisions[group.index]
        draft = drafts.get(group.index) if decision.in_scope else None
        primary_met = decision.outcome is ReviewOutcome.COMPLIANT
        errored = decision.outcome is ReviewOutcome.ERROR
        matched_label = group.positions[decision.matched_position].label if decision.matched_position is not None else None
        excluded = _owned_by_others(group.index, owners)

        def common(rule: RuleInfo, rule_index: int, position: str, finding_type: Optional[FindingType]) -> Dict[str, Any]:
            details = None
            if request.include_details:
                details = ReviewDetails(
                    position=position,
                    priority=rule.priority,
                    finding_type=finding_type,
                    linked_para_identifiers=decision.linked_para_identifiers,
                    guidance=rule.guidance,
                    comments=rule.comments,
                    clause_heading=rule.clause_heading,
                    preferred_position=rule.preferred_position,
                    source_clause=rule.source_clause,
                    **extra_fields.get(group.index, {}),
                )
            return {
                "rule_index": rule_index,
                "para_identifiers": [decision.para_identifier] if decision.para_identifier else [],
                "matched_clause_name": decision.matched_clause_name,
                "rule_id": rule.rule_id,
                "matched_position": matched_label,
                "quote": decision.quote,
                "confidence": decision.confidence,
                "in_scope": decision.in_scope,
                "details": details,
            }

        primary = _Redraft() if primary_met or decision.outcome is ReviewOutcome.NOT_FOUND else _redraft(draft, 0, decision.para_identifier, paragraphs, excluded)
        primary_content = RuleReviewResult(
            **common(group.rule, group.rule_index, PRIMARY, decision.finding_type),
            status=_status(decision.outcome, group.rule, decision.severity),
            reason=_error_reason() if errored else decision.reasons.get(0, ""),
            suggestion="" if primary_met or draft is None else clean_suggestion(draft.suggestion),
            suggested_fix=primary.fix,
            outcome=decision.outcome,
            other_edits=primary.other_edits,
            fallbacks=_fallback_reviews(group, decision, draft, paragraphs, excluded),
            suggested_clause=draft.suggested_clause if draft is not None and decision.outcome is ReviewOutcome.NOT_FOUND else "",
        )
        by_rule_index[group.rule_index] = _wrap(group.rule, primary_content)

        # A fallback sent as a rule of its own gets its own result, judged at its own position.
        for position in group.positions[1:]:
            if position.rule_index is None:
                continue
            rule = rules[position.rule_index]
            redraft = _Redraft()
            if errored:
                outcome, reason = ReviewOutcome.ERROR, _error_reason()
            elif primary_met:
                # The contract already meets the preferred position, so there is nothing to fall back to.
                outcome, reason = ReviewOutcome.COMPLIANT, decision.reasons.get(0, "")
            elif decision.verdicts.get(position.index) == MET:
                outcome, reason = ReviewOutcome.COMPLIANT, decision.reasons.get(position.index, "")
            else:
                outcome = ReviewOutcome.NOT_FOUND if decision.outcome is ReviewOutcome.NOT_FOUND else ReviewOutcome.ISSUE
                reason = decision.reasons.get(position.index) or decision.reasons.get(0, "")
                redraft = _redraft(draft, position.index, decision.para_identifier, paragraphs, excluded)
            content = RuleReviewResult(
                **common(rule, position.rule_index, position.label, None if outcome is ReviewOutcome.COMPLIANT else decision.finding_type),
                status=_status(outcome, rule if rule.priority else group.rule, decision.severity),
                reason=reason,
                suggestion="",
                suggested_fix=redraft.fix,
                outcome=outcome,
                other_edits=redraft.other_edits,
            )
            by_rule_index[position.rule_index] = _wrap(rule, content)

    return [by_rule_index[rule_index] for rule_index in sorted(by_rule_index)]


# A sentence of a suggestion that talks about the review rather than the contract: the lawyer reading it sees only the contract.
_REVIEW_TALK = re.compile(
    r"\b(?:another|other|separate)\s+rules?\b|\brules?\s+\d+\b|\b(?:position|fallback)\s+\d+\b|\bP\d{4,}\b|\bparagraph ids?\b"
    r"|\baddressed (?:in|by|under) (?:that|its own|a separate|another) (?:clause|section|rule)\b",
    re.IGNORECASE,
)


def clean_suggestion(text: str) -> str:
    """The suggestion without any sentence about rules, positions, fallbacks or paragraph ids."""

    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    return " ".join(sentence for sentence in sentences if not _REVIEW_TALK.search(sentence))


_NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
_NUMBER = r"(?:\d[\d,]*(?:\.\d+)?|(?:" + "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True)) + r")(?:[- ](?:one|two|three|four|five|six|seven|eight|nine))?)"
_PERIOD = re.compile(r"\b(" + _NUMBER + r")(?:\s*\(\d+\))?[\s-]*(?:business[\s-]+|calendar[\s-]+|working[\s-]+)?(day|week|month|year|hour)s?\b", re.IGNORECASE)
_AMOUNT = re.compile(r"(?:US\$|\$|USD\s?|EUR\s?|€|£|GBP\s?)\s?(\d[\d,]*(?:\.\d+)?)", re.IGNORECASE)
_PERCENT = re.compile(r"\b(\d+(?:\.\d+)?)\s*(?:%|per\s?cent)", re.IGNORECASE)
# Periods are compared in one unit, so "one year" and "twelve months" are the same figure.
_IN_DAYS = {"hour": 1 / 24, "day": 1, "week": 7, "month": 30, "year": 360}


def _number(token: str) -> Optional[float]:
    token = token.lower().replace(",", "")
    try:
        return float(token)
    except ValueError:
        parts = re.split(r"[- ]", token)
        if all(part in _NUMBER_WORDS for part in parts):
            return float(sum(_NUMBER_WORDS[part] for part in parts))
    return None


def _figures(text: str) -> Dict[Tuple[str, float], str]:
    """The periods, amounts and percentages a text sets, keyed by kind and value, with the words that set each."""

    found: Dict[Tuple[str, float], str] = {}
    for match in _PERIOD.finditer(text):
        value = _number(match.group(1))
        if value is not None:
            found.setdefault(("period", round(value * _IN_DAYS[match.group(2).lower()], 3)), match.group(0))
    for kind, pattern in (("amount", _AMOUNT), ("percent", _PERCENT)):
        for match in pattern.finditer(text):
            value = _number(match.group(1))
            if value is not None:
                found.setdefault((kind, value), match.group(0))
    return found


def unsupported_figures(group: RuleGroup, decision: Decision, result: RuleReviewResult, paragraphs: Dict[str, str]) -> List[str]:
    """Periods, amounts and percentages a rule's fixes set that neither the playbook rule nor the paragraphs they replace state.

    The drafter is told to use only the playbook's figures; this finds any it made up, so a reviewer can check them.
    """

    sources = [
        group.rule.title,
        group.rule.instruction,
        group.rule.description,
        group.rule.guidance or "",
        *(text for position in group.positions for text in (position.instruction, position.description, position.preferred_position, position.approved_language)),
        paragraphs.get(decision.para_identifier, ""),
        *(paragraphs.get(identifier, "") for identifier in decision.linked_para_identifiers),
    ]
    known = set(_figures(" ".join(sources)))
    fixes = [result.suggested_fix, result.suggested_clause, *(edit.suggested_fix for edit in result.other_edits)]
    for fallback in result.fallbacks:
        fixes.extend([fallback.suggested_fix, *(edit.suggested_fix for edit in fallback.other_edits)])
    for edit in [*result.other_edits, *(edit for fallback in result.fallbacks for edit in fallback.other_edits)]:
        known |= set(_figures(paragraphs.get(edit.para_identifier, "")))
    made_up: Dict[Tuple[str, float], str] = {}
    for fix in fixes:
        for key, words in _figures(fix or "").items():
            if key not in known:
                made_up.setdefault(key, words)
    return list(made_up.values())


_TOPIC_STOP_WORDS = {"a", "an", "and", "the", "of", "for", "to", "in", "on", "or", "by", "with", "clause", "clauses", "provision", "provisions"}
# Headings that name no subject: a rule titled "General" must not hide a missing clause that has the word in its name.
_GENERIC_TITLES = {"general", "miscellaneous", "services", "other", "terms"}


def _topic_words(text: str) -> Set[str]:
    return {word for word in re.findall(r"[a-z]+", text.lower()) if word not in _TOPIC_STOP_WORDS}


def drop_rule_topics(missing_clauses: Sequence[MissingClause], groups: Sequence[RuleGroup]) -> List[MissingClause]:
    """Leave out a missing clause that names a rule's own subject: that rule's result already reports it.

    A clause is on a rule's subject when every word of the rule's title is in
    the clause's name ("Governing Law - Blank Jurisdiction" for the rule
    "Governing Law").
    """

    rule_topics = [words for words in (_topic_words(group.rule.title) for group in groups) if words - _GENERIC_TITLES]
    return [clause for clause in missing_clauses if not any(topic <= _topic_words(clause.clause_name) for topic in rule_topics)]


def build_summary(groups: Sequence[RuleGroup], decisions: Dict[int, Decision], paragraphs: Dict[str, str]) -> ReviewSummary:
    """Totals for the run. Every rule is counted exactly once, so the totals add up to total_rules."""

    summary = ReviewSummary(total_rules=len(groups), paragraphs_processed=len(paragraphs))
    anchors: Set[str] = set()
    linked: Set[str] = set()
    by_priority: Counter = Counter()

    for group in groups:
        decision = decisions[group.index]
        if decision.outcome is ReviewOutcome.ERROR:
            summary.errors += 1
            continue
        if not decision.in_scope:
            summary.out_of_scope += 1
            continue
        if decision.para_identifier:
            anchors.add(decision.para_identifier)
        linked.update(decision.linked_para_identifiers)
        if decision.outcome is ReviewOutcome.COMPLIANT:
            summary.compliant += 1
            continue
        if decision.outcome is ReviewOutcome.MEETS_FALLBACK:
            summary.meets_fallback += 1
        elif decision.outcome is ReviewOutcome.ISSUE:
            summary.issues += 1
        else:
            summary.not_found += 1
        by_priority[group.rule.priority.value if group.rule.priority else decision.severity] += 1

    summary.findings_by_priority = dict(by_priority)
    summary.clauses_matched = len(anchors)
    summary.linked_clause_count = len(linked - anchors)
    return summary
