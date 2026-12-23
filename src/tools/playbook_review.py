# import asyncio
# import hashlib
# import html
# import re
# from pathlib import Path
# from typing import Dict, List, Optional, Tuple

# from src.config.logging import get_logger
# from src.core.container import get_bedrock_model
# from src.schemas.playbook_review import (
#     MissingClausesLLMResponse,
#     PlayBookReviewFinalResponse,
#     PlayBookReviewLLMResponse,
#     PlayBookReviewResponse,
#     RuleCheckRequest,
#     RuleInfo,
#     RuleResult,
#     TextInfo,
# )
# from src.services.llm.base_model import BaseLLMModel

# logger = get_logger(__name__)


# AGENT_NAME = "playbook_review_agent"

# SIMILARITY_SYSTEM_PROMPT = Path(r"src/services/prompts/v1/ai_review_system.mustache").read_text(encoding="utf-8")
# SIMILARITY_USER_PROMPT = Path(r"src/services/prompts/v1/ai_review_user.mustache").read_text(encoding="utf-8")

# MISSING_CLAUSES_PROMPT = Path(r"src/services/prompts/v1/missing_clauses.mustache").read_text(encoding="utf-8")


# def _hash(text: str) -> str:
#     return hashlib.md5(text.encode("utf-8")).hexdigest()


# def _normalize(text: str) -> str:
#     """Lowercase and strip all punctuation/whitespace for fuzzy matching."""
#     return re.sub(r"[^a-z0-9\s]", "", text.lower()).strip()


# def extract_clauses_from_paragraphs(textinformation: List[TextInfo], rule_titles: List[str], session_id: str) -> Dict[str, List[TextInfo]]:
#     """Extract clause paragraphs from the document for each unique rule title."""

#     # normalised title -> original title
#     normalized_titles: Dict[str, str] = {_normalize(t): t for t in rule_titles}

#     # initialise empty lists for every unique title
#     clause_map: Dict[str, List[TextInfo]] = {title: [] for title in rule_titles}
#     current_clause: Optional[str] = None

#     for para in textinformation:
#         para_norm = _normalize(para.text)
#         matched_title: Optional[str] = None

#         for norm_title, original_title in normalized_titles.items():
#             if para_norm == norm_title or para_norm.startswith(norm_title):
#                 matched_title = original_title
#                 break

#         if matched_title is not None:
#             # This paragraph opens a new (or the same) clause.
#             current_clause = matched_title
#             clause_map[current_clause].append(para)
#         elif current_clause is not None:
#             # Body paragraph — belongs to the active clause.
#             clause_map[current_clause].append(para)
#         # else: before any recognised heading — skip.

#     for title, paras in clause_map.items():
#         if not paras:
#             logger.warning("no paragraphs found for rule rule will be skipped.", rule_title=title, session_id=session_id)

#     return clause_map


# def _build_reviewed_rules_summary(reviewed: Dict[Tuple[str, str], PlayBookReviewResponse]) -> str:
#     """Builds a concise summary of reviewed rules and their statuses for the missing clauses evaluation."""

#     lines = []
#     for (title, rule_type), review in reviewed.items():
#         para_ids = ", ".join(review.content.para_identifiers) or "none"
#         lines.append(f"RULE: {title} ({rule_type}) | STATUS: {review.content.status} | PARAS: {para_ids}")
#     return "\n".join(lines) if lines else "None"


# async def get_missing_clauses(llm_model: BaseLLMModel, full_text: str, reviewed_rules_summary: str, session_id: str) -> MissingClausesLLMResponse:
#     """Gets missing clauses from the LLM based on the full document text and a summary of reviewed rules."""

#     try:
#         response: MissingClausesLLMResponse = await llm_model.generate(
#             prompt=MISSING_CLAUSES_PROMPT,
#             context={
#                 "data": full_text,
#                 "reviewed_rules_summary": reviewed_rules_summary,
#             },
#             response_model=MissingClausesLLMResponse,
#             session_id=session_id,
#         )
#         logger.info("Missing clauses identified", count=len(response.missing_clauses), session_id=session_id)
#         return response

#     except Exception as exc:
#         logger.exception("Missing clauses evaluation failed.", session_id=session_id)
#         return MissingClausesLLMResponse(
#             missing_clauses=[],
#             total_missing=0,
#             summary=f"LLM error: {exc}",
#         )


# async def _process_rule(rule: RuleInfo, clause_map: Dict[str, List[TextInfo]], llm_model: BaseLLMModel, session_id: str) -> Tuple[Tuple[str, str], PlayBookReviewResponse]:
#     """Evaluates a single rule against its extracted clause paragraphs."""

#     current_rule_type = getattr(rule, "rule_type", None) or getattr(rule, "type", None) or "primary"

#     matched_paras: List[TextInfo] = clause_map.get(rule.title, [])

#     if not matched_paras:
#         logger.warning("No clause paragraphs found for rule returning empty result.", rule=rule.title, current_rule_type=current_rule_type, session_id=session_id)
#         llm_response = PlayBookReviewLLMResponse(
#             para_identifiers=[],
#             matched_clause_name="",
#             status="Not Found",
#             reason="",
#             suggestion="",
#             suggested_fix="",
#         )
#         return (rule.title, current_rule_type), PlayBookReviewResponse(
#             rule_type=current_rule_type,
#             rule_title=rule.title,
#             rule_instruction=rule.instruction,
#             rule_description=rule.description,
#             content=llm_response,
#         )

#     paragraph_context = "\n\n".join(f"PARA_ID: {p.paraindetifier}\nTEXT: {html.unescape(p.text).strip()}" for p in matched_paras)

#     result = RuleResult(
#         title=rule.title,
#         instruction=rule.instruction,
#         description=rule.description,
#         paragraphidentifier=",".join(p.paraindetifier for p in matched_paras),
#         paragraphcontext=paragraph_context,
#         similarity_scores=[],
#     )

#     try:
#         generated_response: PlayBookReviewLLMResponse = await llm_model.generate(
#             prompt=SIMILARITY_USER_PROMPT,
#             context={
#                 "rule_title": result.title,
#                 "rule_instruction": result.instruction,
#                 "rule_description": result.description,
#                 "paragraphs": result.paragraphcontext,
#                 "rule_type": current_rule_type,
#             },
#             response_model=PlayBookReviewLLMResponse,
#             session_id=session_id,
#             system_message=SIMILARITY_SYSTEM_PROMPT,
#         )
#         llm_response = generated_response

#     except Exception:
#         logger.exception("LLM rule evaluation failed for rule", rule.title, session_id=session_id)
#         llm_response = PlayBookReviewLLMResponse(
#             para_identifiers=[],
#             matched_clause_name="",
#             status="Not Found",
#             reason="",
#             suggestion="",
#             suggested_fix="",
#         )

#     return (rule.title, current_rule_type), PlayBookReviewResponse(
#         rule_type=current_rule_type,
#         rule_title=rule.title,
#         rule_instruction=rule.instruction,
#         rule_description=rule.description,
#         content=llm_response,
#     )


# async def review_document(session_id: str, request: RuleCheckRequest, force_update_rules: Optional[List[str]] = None) -> PlayBookReviewFinalResponse:
#     """Main entry point for playbook review. Extracts clauses, evaluates rules, and identifies missing clauses."""

#     force_update_rules = force_update_rules or []

#     llm_model = get_bedrock_model()

#     rules_to_update: List[RuleInfo] = request.rulesinformation

#     # Deduplicate titles for extraction — preserving order, ignoring rule_type.
#     # All variants sharing a title will read from the same clause_map entry.
#     unique_titles: List[str] = list(dict.fromkeys(rule.title for rule in rules_to_update))

#     clause_map = extract_clauses_from_paragraphs(
#         request.textinformation,
#         unique_titles,
#         session_id=session_id,
#     )

#     matched_count = sum(1 for paras in clause_map.values() if paras)
#     logger.info("Clause extraction complete.", matched_count=matched_count, total_titles=len(unique_titles), session_id=session_id)

#     # Evaluate all rules (including fallback variants) concurrently.
#     updates: List[Tuple[Tuple[str, str], PlayBookReviewResponse]] = await asyncio.gather(
#         *[
#             _process_rule(
#                 rule=rule,
#                 clause_map=clause_map,
#                 llm_model=llm_model,
#                 session_id=session_id,
#             )
#             for rule in rules_to_update
#         ]
#     )

#     all_reviews: List[PlayBookReviewResponse] = [result for _, result in updates]

#     logger.info("Completed evaluation of %d rules.", len(all_reviews))

#     full_text = "\n\n".join(f"PARA_ID: {p.paraindetifier}\nTEXT: {p.text}" for p in request.textinformation)
#     reviewed_rules_summary = _build_reviewed_rules_summary(dict(updates))
#     missing_clauses = await get_missing_clauses(llm_model, full_text, reviewed_rules_summary, session_id)

#     return PlayBookReviewFinalResponse(
#         rules_review=all_reviews,
#         missing_clauses=missing_clauses,
#     )


import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncGenerator, Collection, Dict, List, Optional, Sequence, Set, Tuple, Type, TypeVar

import pystache
from pydantic import BaseModel

from src.config.logging import get_logger
from src.config.settings import get_settings
from src.core.container import get_bedrock_model
from src.exceptions.llm_exceptions import LLMOutputTruncatedError
from src.schemas.playbook_review import (
    MissingClause,
    MissingClausesResult,
    PlayBookReviewFinalResponse,
    PlayBookReviewResponse,
    ReviewOutcome,
    RuleAssessment,
    RuleCheckRequest,
    RuleDraft,
    RulesAssessment,
    RulesDraft,
)
from src.services.playbook_review.clause_mapping import RuleGuidance, plan_rule_guidance
from src.services.playbook_review.merge_input import with_text_from_extraction
from src.services.playbook_review.review_logic import (
    Decision,
    PlaybookReviewError,
    RuleGroup,
    build_results,
    build_rule_groups,
    build_summary,
    decide,
    document_paragraphs,
    drop_rule_topics,
    mark_scope,
    paragraph_owners,
    positions_to_draft,
    render_document,
    render_draft_rules,
    render_review_context,
    render_rule_topics,
    render_rules,
    rule_limit_warnings,
    unsupported_figures,
)

logger = get_logger(__name__)

_PROMPTS_ROOT = Path(__file__).resolve().parent.parent / "services" / "prompts"

# One template holds the whole agent: a shared core (who the reviewer is, how a playbook and a contract are read,
# how a lawyer writes) and the three tasks. Each task's system message is the core with that task's section.
_TEMPLATE = (_PROMPTS_ROOT / "v4" / "playbook_review" / "playbook_review.mustache").read_text(encoding="utf-8")
ASSESS, DRAFT, MISSING = "assess", "draft", "missing"


def _system_message(task: str) -> str:
    return str(pystache.render(_TEMPLATE, {"system": True, task: True})).strip()


_ASSESS_SYSTEM, _DRAFT_SYSTEM, _MISSING_SYSTEM = (_system_message(task) for task in (ASSESS, DRAFT, MISSING))

# Rules per model call. Smaller batches return sooner and run side by side; a redraft is whole paragraphs, so fewer fit.
ASSESS_BATCH_SIZE = 4
DRAFT_BATCH_SIZE = 4
# Rules left without an assessment are asked again in batches this small, so one hard rule cannot take others down with it.
RETRY_BATCH_SIZE = 2

ASSESS_MAX_TOKENS = 16000
DRAFT_MAX_TOKENS = 8000
MISSING_MAX_TOKENS = 3000


ResponseT = TypeVar("ResponseT", bound=BaseModel)


class _ReviewRun:
    """What every model call of one review shares: the document, the reviewer context, and the limit on calls in flight."""

    def __init__(self, session_id: str, document: str, review_context: str) -> None:
        self.session_id = session_id
        self.document = document
        self.review_context = review_context
        self.semaphore = asyncio.Semaphore(get_settings().playbook_review_max_concurrent_calls)

    async def generate(self, response_model: Type[ResponseT], task: str, context: Dict[str, Any], system_message: str, max_tokens: int) -> Optional[ResponseT]:
        """One schema-enforced model call at temperature 0, retried once on failure. None when it could not be completed.

        The document goes ahead of the prompt as a cached prefix, so the calls
        of a review pay for it once. A response cut off at the output limit is
        not retried: the same call would be cut off again.
        """

        for attempt in (1, 2):
            try:
                async with self.semaphore:
                    return await get_bedrock_model().generate(
                        prompt=_TEMPLATE,
                        context={**context, "user": True, task: True, "review_context": self.review_context},
                        response_model=response_model,
                        session_id=self.session_id,
                        system_message=system_message,
                        temperature=0.0,
                        max_tokens=max_tokens,
                        cached_prefix=self.document,
                        fail_on_truncation=True,
                    )
            except LLMOutputTruncatedError:
                logger.warning("playbook review call was cut off at its output limit", response_model=response_model.__name__, session_id=self.session_id)
                return None
            except Exception as error:
                logger.exception("playbook review call failed", response_model=response_model.__name__, attempt=attempt, session_id=self.session_id)
                if attempt == 1 and "Throttl" in type(error).__name__ + str(error):
                    # Over the Bedrock quota: give it a moment before the one retry.
                    await asyncio.sleep(3)
        return None


def _batches(items: Sequence[Any], size: int) -> List[List[Any]]:
    return [list(items[start:][:size]) for start in range(0, len(items), size)]


async def _assess(run: _ReviewRun, groups: Sequence[RuleGroup], samples: int, batch_size: int, hints: Optional[Dict[int, Dict[str, Any]]] = None) -> Dict[int, List[RuleAssessment]]:
    """Take `samples` independent assessments of every rule. A rule a call left out simply has fewer. hints say where to look first."""

    batches = _batches(groups, batch_size)
    calls = [(batch, run.generate(RulesAssessment, ASSESS, {"rules": render_rules(batch, hints)}, _ASSESS_SYSTEM, ASSESS_MAX_TOKENS)) for batch in batches for _ in range(samples)]
    responses = await asyncio.gather(*(call for _, call in calls))

    collected: Dict[int, List[RuleAssessment]] = {}
    for (batch, _), response in zip(calls, responses):
        if response is None:
            continue
        asked = {group.index for group in batch}
        answered: set = set()
        for result in response.results:
            # Only the rules this call was asked about count, and each once.
            if result.rule_index in asked and result.rule_index not in answered:
                answered.add(result.rule_index)
                collected.setdefault(result.rule_index, []).append(result)
    return collected


async def _draft(run: _ReviewRun, batch: Sequence[Tuple[RuleGroup, Decision]], owners: Dict[str, Set[int]]) -> Dict[int, RuleDraft]:
    """Redraft the anchored paragraph of every unmet rule in one drafting call. A rule whose redraft failed is absent from the result."""

    response = await run.generate(RulesDraft, DRAFT, {"rules": render_draft_rules(batch, owners)}, _DRAFT_SYSTEM, DRAFT_MAX_TOKENS)
    drafts: Dict[int, RuleDraft] = {}
    if response is None:
        return drafts
    asked = {group.index for group, _ in batch}
    for result in response.results:
        if result.rule_index in asked and result.rule_index not in drafts:
            drafts[result.rule_index] = result
    return drafts


async def _missing_clauses(run: _ReviewRun, groups: Sequence[RuleGroup]) -> Optional[List[MissingClause]]:
    """Core clauses the agreement lacks that no rule covers. None when the check could not be completed."""

    response = await run.generate(MissingClausesResult, MISSING, {"rule_topics": render_rule_topics(groups)}, _MISSING_SYSTEM, MISSING_MAX_TOKENS)
    return None if response is None else response.missing_clauses


async def _warm_cache(run: _ReviewRun) -> None:
    """Write the document to the prompt cache before the assessment calls start together, so they read it instead of each paying for it."""

    try:
        await get_bedrock_model().warm_prompt_cache(run.document, RulesAssessment, run.session_id, _ASSESS_SYSTEM)
    except Exception:
        logger.warning("playbook review could not warm the prompt cache; continuing without it", session_id=run.session_id)


_NO_ASSESSMENT = "The playbook review could not be completed: the model returned no usable assessment for any rule. Please try again."


@dataclass
class _ReviewPlan:
    """Everything a review works from once the request has been read: the document, the rules, where to look for each, and the warnings so far."""

    request: RuleCheckRequest
    paragraphs: Dict[str, str]
    groups: List[RuleGroup]
    warnings: List[str]
    guidance: Optional[RuleGuidance]
    run: _ReviewRun
    samples: int

    @property
    def hints(self) -> Optional[Dict[int, Dict[str, Any]]]:
        return self.guidance.hints if self.guidance else None

    @property
    def result_fields(self) -> Optional[Dict[int, Dict[str, Any]]]:
        return self.guidance.result_fields() if self.guidance else None

    @property
    def batches(self) -> List[List[RuleGroup]]:
        return _batches(self.groups, ASSESS_BATCH_SIZE)


@dataclass
class _BatchOutcome:
    """The decisions on one batch of rules, the redrafts made for them, and which rules needed one."""

    decisions: Dict[int, Decision]
    drafts: Dict[int, RuleDraft]
    drafted: List[int] = field(default_factory=list)


def _empty_response(request: RuleCheckRequest) -> PlayBookReviewFinalResponse:
    return PlayBookReviewFinalResponse(rules_review=[], missing_clauses=[], playbook_id=request.playbook_id, playbook_version=request.playbook_version)


def _plan_review(session_id: str, request: RuleCheckRequest) -> _ReviewPlan:
    """Read the request: the document, the rule groups, and with a clause extraction, where each rule is to be looked for. ValueError when there is no document."""

    # Sent with only the clause extraction, the document is read from the extraction.
    request, text_warnings = with_text_from_extraction(request)
    paragraphs = document_paragraphs(request)
    if not paragraphs:
        raise ValueError("No document text was provided to review: send textinformation, clause_extraction, or both.")

    groups, warnings = build_rule_groups(request.rulesinformation)
    warnings.extend(text_warnings)
    warnings.extend(rule_limit_warnings(request.rulesinformation))
    if not request.party_represented and any(rule.preferred_position for rule in request.rulesinformation):
        warnings.append("party_represented was not sent, so the review had to work out from the playbook which party it acts for. Send the company's name to be certain.")
    unknown_scope_ids = [identifier for identifier in request.scope_para_ids if identifier not in paragraphs]
    if unknown_scope_ids:
        warnings.append(f"{len(unknown_scope_ids)} of the paragraphs in scope are not in the document sent and were ignored.")

    # With the clause extraction, every rule is pointed at the clauses whose headings name it, or at what a search of the document finds.
    guidance: Optional[RuleGuidance] = None
    if request.clause_extraction is not None:
        guidance = plan_rule_guidance(groups, request.clause_extraction, paragraphs)
        warnings.extend(guidance.warnings)
        logger.info("playbook rules mapped to clauses", session_id=session_id, **guidance.counts)

    samples = get_settings().playbook_review_samples
    run = _ReviewRun(session_id=session_id, document=render_document(paragraphs, guidance.labels if guidance else None), review_context=render_review_context(request))
    logger.info("playbook review started", rules=len(groups), paragraphs=len(paragraphs), samples=samples, session_id=session_id)
    return _ReviewPlan(request=request, paragraphs=paragraphs, groups=groups, warnings=warnings, guidance=guidance, run=run, samples=samples)


async def _start_review(plan: _ReviewPlan) -> "asyncio.Task[Optional[List[MissingClause]]]":
    """Start the check for missing clauses alongside the rules, and write the document to the prompt cache when several calls will read it."""

    missing_task = asyncio.create_task(_missing_clauses(plan.run, plan.groups))
    if len(plan.batches) * plan.samples > 1:
        await _warm_cache(plan.run)
    return missing_task


async def _assess_batch(plan: _ReviewPlan, batch: Sequence[RuleGroup]) -> Dict[int, Decision]:
    """Assess one batch of rules, ask again about any the model skipped, and decide each."""

    assessments = await _assess(plan.run, batch, plan.samples, ASSESS_BATCH_SIZE, plan.hints)
    unanswered = [group for group in batch if not assessments.get(group.index)]
    if unanswered:
        logger.warning("playbook rules left without an assessment; asking again", rules=len(unanswered), session_id=plan.run.session_id)
        assessments.update(await _assess(plan.run, unanswered, plan.samples, RETRY_BATCH_SIZE, plan.hints))

    decisions = {group.index: decide(group, assessments.get(group.index, []), plan.paragraphs, plan.samples) for group in batch}
    mark_scope(plan.request, decisions)
    return decisions


async def _assess_all(plan: _ReviewPlan) -> _BatchOutcome:
    """Every rule assessed and decided, all batches at once. Fails with PlaybookReviewError when no rule could be assessed."""

    outcome = _BatchOutcome(decisions={}, drafts={})
    for decisions in await asyncio.gather(*(_assess_batch(plan, batch) for batch in plan.batches)):
        outcome.decisions.update(decisions)
    if _all_errored(outcome):
        raise PlaybookReviewError(_NO_ASSESSMENT)
    groups = {group.index: group for group in plan.groups}
    outcome.drafted = [index for index, decision in outcome.decisions.items() if positions_to_draft(groups[index], decision)]
    return outcome


def _draft_batches(plan: _ReviewPlan, outcome: _BatchOutcome) -> List[List[Tuple[RuleGroup, Decision]]]:
    """The drafting calls to make, once every rule is decided: by then each knows which paragraphs the other rules redraft."""

    items = [(group, outcome.decisions[group.index]) for group in plan.groups if group.index in outcome.drafted]
    return _batches(items, DRAFT_BATCH_SIZE)


def _results(plan: _ReviewPlan, outcome: _BatchOutcome, indexes: Collection[int]) -> List[PlayBookReviewResponse]:
    """The results of the rule groups in indexes, as they appear in the final response."""

    groups = [group for group in plan.groups if group.index in indexes]
    return build_results(plan.request, groups, outcome.decisions, outcome.drafts, plan.paragraphs, plan.result_fields, paragraph_owners(outcome.decisions, outcome.drafted))


def _final_response(session_id: str, plan: _ReviewPlan, outcome: _BatchOutcome, missing_clauses: Optional[List[MissingClause]]) -> PlayBookReviewFinalResponse:
    """The whole review: every rule's result, the missing clauses, the totals and the warnings."""

    warnings = list(plan.warnings)
    decisions, groups = outcome.decisions, plan.groups
    errored = sum(1 for decision in decisions.values() if decision.outcome is ReviewOutcome.ERROR)
    if errored:
        warnings.append(f"{errored} of {len(groups)} rules could not be evaluated and are marked as errors. Run the review again to check them.")
    undrafted = sum(1 for index in outcome.drafted if index not in outcome.drafts)
    if undrafted:
        warnings.append(f"A suggested fix could not be drafted for {undrafted} of the rules that need one.")
    if missing_clauses is None:
        warnings.append("The check for missing clauses could not be completed.")
    if plan.guidance:
        warnings.extend(plan.guidance.decision_warnings(groups, decisions))
    rules_review = _results(plan, outcome, decisions)
    warnings.extend(_figure_warnings(plan, outcome, rules_review))

    summary = build_summary(groups, decisions, plan.paragraphs)
    if plan.guidance:
        summary.rules_by_mapping = plan.guidance.counts
    logger.info("playbook review finished", session_id=session_id, **summary.model_dump(exclude={"findings_by_priority", "rules_by_mapping"}))

    return PlayBookReviewFinalResponse(
        rules_review=rules_review,
        missing_clauses=drop_rule_topics(missing_clauses or [], groups),
        summary=summary,
        playbook_id=plan.request.playbook_id,
        playbook_version=plan.request.playbook_version,
        warnings=warnings,
    )


def _figure_warnings(plan: _ReviewPlan, outcome: _BatchOutcome, rules_review: Sequence[PlayBookReviewResponse]) -> List[str]:
    """A warning for each rule whose suggested wording sets a period, amount or percentage the playbook and the contract do not."""

    contents = {result.content.rule_index: result.content for result in rules_review}
    warnings = []
    for group in plan.groups:
        content, decision = contents.get(group.rule_index), outcome.decisions.get(group.index)
        if content is None or decision is None:
            continue
        figures = unsupported_figures(group, decision, content, plan.paragraphs)
        if figures:
            warnings.append(f"{group.rule.label}: the suggested wording sets {', '.join(figures)}, which neither the playbook nor the contract clause states. Check it before the fix is used.")
    return warnings


def _all_errored(outcome: _BatchOutcome) -> bool:
    return all(decision.outcome is ReviewOutcome.ERROR for decision in outcome.decisions.values())


async def playbook_review_service(session_id: str, request: RuleCheckRequest) -> PlayBookReviewFinalResponse:
    """Review a document against a playbook's rules.

    Every rule sent gets a result. A rule that could not be assessed is
    returned with outcome "error"; when no rule could be assessed the review
    fails with PlaybookReviewError rather than returning an empty result that
    would read as a clean contract.
    """

    if not request.rulesinformation:
        logger.warning("No rules provided in the request.", session_id=session_id)
        return _empty_response(request)

    plan = _plan_review(session_id, request)
    missing_task = await _start_review(plan)
    try:
        outcome = await _assess_all(plan)
        owners = paragraph_owners(outcome.decisions, outcome.drafted)
        for drafts in await asyncio.gather(*(_draft(plan.run, batch, owners) for batch in _draft_batches(plan, outcome))):
            outcome.drafts.update(drafts)
        missing_clauses = await missing_task
    except BaseException:
        missing_task.cancel()
        raise
    return _final_response(session_id, plan, outcome, missing_clauses)


# async def playbook_review_service(session_id: str, request: RuleCheckRequest) -> PlayBookReviewFinalResponse:
#     """Service function for playbook review."""

#     if not request.rulesinformation:
#         logger.warning("No rules provided in the request.", session_id=session_id)
#         return PlayBookReviewFinalResponse(
#             rules_review=[],
#             missing_clauses=None,
#         )

#     try:
#         # Run both LLM calls in parallel
#         review_response, missing_clauses_response = await asyncio.gather(
#             review_document(session_id, request),
#             identify_missing_clauses(session_id, request),
#         )

#         reviews = []

#         for result in review_response.results:

#             if result.rule_index < 0 or result.rule_index >= len(request.rulesinformation):
#                 logger.warning("Received invalid rule index from LLM response, skipping.", rule_index=result.rule_index, session_id=session_id)
#                 continue

#             rule = request.rulesinformation[result.rule_index]

#             reviews.append(
#                 PlayBookReviewResponse(
#                     rule_title=rule.title,
#                     rule_type=rule.rule_type,
#                     rule_instruction=rule.instruction,
#                     rule_description=rule.description,
#                     content=result,
#                 )
#             )

#         return PlayBookReviewFinalResponse(
#             rules_review=reviews,
#             missing_clauses=missing_clauses_response,
#         )

#     except Exception:
#         logger.exception("Playbook review failed with an error.", session_id=session_id)

#         return PlayBookReviewFinalResponse(
#             rules_review=[],
#             missing_clauses=None,
#         )


# async def identify_missing_clauses(session_id: str, request: RuleCheckRequest) -> MissingClausesLLMResponse:

#     llm_model: BaseLLMModel = get_bedrock_model()

#     try:
#         response: MissingClausesLLMResponse = await llm_model.generate(
#             prompt=_MISSING_CLAUSES_USER,
#             context={"document_content": [para.model_dump() for para in request.textinformation]},
#             response_model=MissingClausesLLMResponse,
#             session_id=session_id,
#             system_message=_MISSING_CLAUSES_SYSTEM,
#         )

#         return response

#     except Exception:
#         logger.exception("Missing clause review failed.", session_id=session_id)

#         return MissingClausesLLMResponse(missing_clauses=[])


def _event(payload: Dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _mapping_overview(plan: _ReviewPlan) -> List[Dict[str, Any]]:
    """Each rule and the clauses it was mapped to, before any is reviewed."""

    fields = plan.result_fields or {}
    return [{"rule_index": group.rule_index, "rule_title": group.rule.title, "rule_id": group.rule.rule_id, **fields.get(group.index, {})} for group in plan.groups]


async def playbook_review_stream_service(session_id: str, request: RuleCheckRequest) -> AsyncGenerator[str, None]:
    """The same review as playbook_review_service, sent as server-sent events while it runs.

    Events, each a JSON object on a "data:" line:
      {"event": "started", "total_rules", "rules_by_mapping", "mapping", "warnings"}  once the rules are mapped to clauses
      {"event": "rule_result", "result": {...}}  for every rule sent, as soon as it is decided; results arrive in batches, not in rule order
      {"event": "complete", "response": {...}}  the whole review, exactly as POST /playbook-review returns it
      {"event": "error", "error": "..."}  when the review fails; nothing follows it but [DONE]
    The stream always ends with "data: [DONE]".
    """

    missing_task: Optional[asyncio.Task] = None
    batch_tasks: List[asyncio.Task] = []
    try:
        if not request.rulesinformation:
            logger.warning("No rules provided in the request.", session_id=session_id)
            yield _event({"event": "complete", "response": _empty_response(request).model_dump(mode="json")})
            yield "data: [DONE]\n\n"
            return

        plan = _plan_review(session_id, request)
        yield _event(
            {
                "event": "started",
                "total_rules": len(plan.request.rulesinformation),
                "rules_by_mapping": plan.guidance.counts if plan.guidance else {},
                "mapping": _mapping_overview(plan) if plan.guidance else [],
                "warnings": plan.warnings,
            }
        )

        missing_task = await _start_review(plan)
        assess_task = asyncio.create_task(_assess_all(plan))
        batch_tasks.append(assess_task)
        outcome = await assess_task

        # Rules that need no redraft are final now; the rest follow as their drafting call returns.
        for result in _results(plan, outcome, set(outcome.decisions) - set(outcome.drafted)):
            yield _event({"event": "rule_result", "result": result.model_dump(mode="json")})
        owners = paragraph_owners(outcome.decisions, outcome.drafted)
        batches = _draft_batches(plan, outcome)
        draft_tasks = [asyncio.create_task(_draft(plan.run, batch, owners)) for batch in batches]
        batch_tasks.extend(draft_tasks)
        pending = dict(zip(draft_tasks, batches))
        while pending:
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                batch = pending.pop(task)
                outcome.drafts.update(task.result())
                for result in _results(plan, outcome, {group.index for group, _ in batch}):
                    yield _event({"event": "rule_result", "result": result.model_dump(mode="json")})

        missing_clauses = await missing_task
        yield _event({"event": "complete", "response": _final_response(session_id, plan, outcome, missing_clauses).model_dump(mode="json")})
    except Exception as exc:
        logger.exception("Playbook review streaming failed.", session_id=session_id)
        yield _event({"event": "error", "error": str(exc)})
    finally:
        # The client may have gone away mid-review: stop the model calls still running.
        for task in [*batch_tasks, *([missing_task] if missing_task else [])]:
            if not task.done():
                task.cancel()
    yield "data: [DONE]\n\n"


# async def _pump_stream(stream_factory: Callable[[], AsyncGenerator], section: str, queue: asyncio.Queue) -> None:
#     """Consume a stream and push chunks into a shared queue."""
#     try:
#         logger.info("%s: starting stream", section)

#         stream = stream_factory()

#         first_chunk = True
#         async for chunk in stream:
#             if first_chunk:
#                 logger.info("%s: received first chunk", section)
#                 first_chunk = False

#             await queue.put(
#                 {
#                     "__section__": section,
#                     "__data__": chunk,
#                 }
#             )

#     except Exception as exc:
#         logger.exception("%s stream failed", section)
#         await queue.put(
#             {
#                 "__section__": section,
#                 "__error__": str(exc),
#             }
#         )

#     finally:
#         await queue.put(
#             {
#                 "__section__": section,
#                 "__completed__": True,
#             }
#         )


# async def playbook_review_stream_service(session_id: str, request: RuleCheckRequest) -> AsyncGenerator:
#     """Run rules review and missing clauses streams concurrently."""
#     try:
#         start_time = time.time()

#         rules_context = {
#             "rules": [
#                 {
#                     "rule_index": idx,
#                     "title": rule.title,
#                     "instruction": rule.instruction,
#                     "description": rule.description,
#                     "rule_type": rule.rule_type,
#                 }
#                 for idx, rule in enumerate(request.rulesinformation)
#             ],
#             "paragraphs": [para.model_dump() for para in request.textinformation],
#         }

#         missing_context = {
#             "document_content": [para.model_dump() for para in request.textinformation],
#         }

#         # Use separate model instances to avoid any hidden locks
#         review_model = get_bedrock_model()
#         missing_model = get_bedrock_model()

#         queue: asyncio.Queue = asyncio.Queue()

#         async def review_stream() -> AsyncGenerator:
#             async for chunk in review_model.generate_stream(
#                 prompt=_PLAYBOOK_REVIEW_USER,
#                 context=rules_context,
#                 session_id=session_id,
#                 system_message=_PLAYBOOK_REVIEW_SYSTEM,
#             ):
#                 yield chunk

#         async def missing_stream() -> AsyncGenerator:
#             async for chunk in missing_model.generate_stream(
#                 prompt=_MISSING_CLAUSES_USER,
#                 context=missing_context,
#                 session_id=session_id,
#                 system_message=_MISSING_CLAUSES_SYSTEM,
#             ):
#                 yield chunk

#         review_task = asyncio.create_task(_pump_stream(review_stream, "rules_review", queue))

#         missing_task = asyncio.create_task(_pump_stream(missing_stream, "missing_clauses", queue))

#         completed = 0

#         while completed < 2:
#             item = await queue.get()

#             if item.get("__completed__"):
#                 completed += 1
#                 continue

#             if "__error__" in item:
#                 logger.error("stream error", section=item["__section__"], error=item["__error__"], session_id=session_id)
#                 continue

#             yield f"data: {json.dumps(item)}\n\n"

#         await asyncio.gather(review_task, missing_task, return_exceptions=True)

#         logger.info("playbook review streaming completed", session_id=session_id, time_taken=time.time() - start_time)

#         yield "data: [DONE]\n\n"

#     except Exception as exc:
#         logger.exception("Playbook review streaming failed", session_id=session_id)
#         yield f'data: {json.dumps({"error": str(exc)})}\n\n'
