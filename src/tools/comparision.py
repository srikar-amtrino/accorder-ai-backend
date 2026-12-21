import asyncio
import difflib
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Set, Tuple

from docx.document import Document

from src.config.logging import get_logger
from src.core.container import get_bedrock_model, get_session_manager
from src.schemas.comparision import (
    ChangeEntry,
    CompareResponse,
    CompareSummary,
    HolisticChange,
    HolisticCompareResponse,
    InlineDiffToken,
    SectionGroup,
)
from src.services.clause_extraction_client import (
    ClauseExtractionClient,
    ExtractedClause,
    ExtractedDocument,
)
from src.services.llm.base_model import BaseLLMModel

logger = get_logger(__name__)

AGENT_NAME = "document_comparison_agent"

_PROMPTS_DIR = Path(__file__).resolve().parent.parent / "services" / "prompts" / "v2" / "comparsion"
_COMPARISON_SYSTEM = (_PROMPTS_DIR / "clause_comparison_diff_system.mustache").read_text(encoding="utf-8")
_COMPARISON_USER = (_PROMPTS_DIR / "clause_comparison_diff_user.mustache").read_text(encoding="utf-8")

# Each batch classifies at most 10 regions and returns ID-only metadata (no verbatim text),
# keeping output tokens around ~1,200 per call—well below Bedrock's 8,192 ceiling.
MAX_REGIONS_PER_BATCH = 10
MAX_CONCURRENT_BATCHES = 4
_DIFF_MAX_TOKENS = 8192
_FUZZY_MATCH_THRESHOLD = 0.45

_SENTENCE_BOUNDARY = re.compile(r"(?<=[.;:!?])\s+(?=[A-Z(“\"'])")
_WORD_TOKEN_RE = re.compile(r"\S+|\s+")


@dataclass
class DiffRegion:
    """One aligned clause-level difference prepared for classification."""

    region_id: int
    change_kind: str  # "modified" | "added" | "removed" | "reordered"
    clause_a: Optional[ExtractedClause]
    clause_b: Optional[ExtractedClause]
    section_label: str
    diff_lines_a: List[str]
    diff_lines_b: List[str]
    move_hint: str = ""
    indirect_impacts: List[str] = field(default_factory=list)
    reference_warnings: List[str] = field(default_factory=list)


@dataclass
class AlignmentResult:
    """Complete deterministic diff result before LLM classification."""

    regions: List[DiffRegion]
    renumbered_shifts: List[Tuple[ExtractedClause, ExtractedClause]]
    indirect_impacts_count: int
    broken_references_added: List[str]
    extraction_source: str


def _normalize(text: str) -> str:
    """Collapse whitespace for text equality checks."""

    return " ".join((text or "").split())


def _strip_whitespace(text: str) -> str:
    """Strip all whitespace to detect formatting-only differences."""

    return "".join((text or "").split())


def _norm_title(title: str) -> str:
    """Normalize clause titles for alignment across section renumbering."""

    cleaned = re.sub(r'^[\s"\'“”‘’]+|[\s"\'“”‘’.:;]+$', "", (title or "").strip())
    return " ".join(cleaned.lower().split())


def _text_without_label(clause: ExtractedClause) -> str:
    """Return clause text stripped of an explicit leading section number/label (e.g. '2.2 ')."""

    text = (clause.text or "").strip()
    label = (clause.label or clause.unit_id or "").strip()
    if label:
        pattern = re.compile(rf"^(?:section|article|clause)?\s*{re.escape(label)}[.):\s]+", re.IGNORECASE)
        stripped = pattern.sub("", text, count=1).strip()
        if stripped:
            return stripped
    return text


def _section_label(clause: Optional[ExtractedClause], fallback_section: Optional[str] = None) -> str:
    """Derive deterministic section grouping from extractor article/heading_path."""

    if clause is None:
        return fallback_section or "General / Ungrouped"
    top_heading = clause.heading_path[0].strip() if clause.heading_path else ""
    if clause.article and top_heading:
        return f"Article {clause.article} - {top_heading}"
    if top_heading:
        return top_heading
    if clause.article:
        return f"Article {clause.article}"
    return fallback_section or "General / Ungrouped"


def _doc_bytes_from_document(document: Document) -> bytes:
    """Serialize a python-docx Document back to bytes when callers pass Document objects."""

    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


async def _load_extracted_documents(
    file_a_bytes: bytes,
    filename_a: str,
    file_b_bytes: bytes,
    filename_b: str,
) -> Tuple[ExtractedDocument, ExtractedDocument, str]:
    """Extract both documents via Clause Extraction API concurrently (no fallback)."""

    client = ClauseExtractionClient()
    doc_a, doc_b = await client.extract_both(file_a_bytes, filename_a, file_b_bytes, filename_b)
    return doc_a, doc_b, "clause_extractor_api"


def _document_fingerprint(doc: ExtractedDocument) -> str:
    """Stable hash of extracted clauses and attachment clauses for cache & identity checks."""

    canonical = {
        "clauses": [[c.unit_id, c.title, _normalize(c.text)] for c in doc.clauses],
        "attachments": [[c.unit_id, c.title, _normalize(c.text)] for c in doc.attachment_clauses],
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _sentence_list(clause: ExtractedClause) -> List[str]:
    """Return clean sentences for intra-clause diffing."""

    if clause.sentences:
        return [s.text.strip() for s in clause.sentences if s.text.strip()]
    return [s.strip() for s in _SENTENCE_BOUNDARY.split(clause.text) if s.strip()] or ([clause.text] if clause.text else [])


def _intra_clause_diff(clause_a: ExtractedClause, clause_b: ExtractedClause) -> Tuple[List[str], List[str]]:
    """Return differing sentences between two aligned clauses."""

    sents_a = _sentence_list(clause_a)
    sents_b = _sentence_list(clause_b)
    keys_a = [_normalize(s) for s in sents_a]
    keys_b = [_normalize(s) for s in sents_b]
    matcher = difflib.SequenceMatcher(a=keys_a, b=keys_b, autojunk=False)

    diff_a: List[str] = []
    diff_b: List[str] = []

    if _norm_title(clause_a.title) != _norm_title(clause_b.title):
        diff_a.append(f"[Title]: {clause_a.title}")
        diff_b.append(f"[Title]: {clause_b.title}")

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        old_block = sents_a[i1:i2]
        new_block = sents_b[j1:j2]
        if _strip_whitespace("".join(old_block)) == _strip_whitespace("".join(new_block)):
            continue
        diff_a.extend(old_block)
        diff_b.extend(new_block)

    if not diff_a and not diff_b and _strip_whitespace(clause_a.text) != _strip_whitespace(clause_b.text):
        diff_a = [clause_a.text]
        diff_b = [clause_b.text]

    return diff_a, diff_b


def _compute_inline_diff(text_a: Optional[str], text_b: Optional[str]) -> List[InlineDiffToken]:
    """Compute word-level inline redline tokens between Doc A and Doc B."""

    if not text_a and not text_b:
        return []
    if not text_a:
        return [InlineDiffToken(op="insert", text=text_b or "")]
    if not text_b:
        return [InlineDiffToken(op="delete", text=text_a)]

    tokens_a = _WORD_TOKEN_RE.findall(text_a)
    tokens_b = _WORD_TOKEN_RE.findall(text_b)
    matcher = difflib.SequenceMatcher(a=tokens_a, b=tokens_b, autojunk=False)

    merged: List[InlineDiffToken] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            op_pairs = [("equal", "".join(tokens_a[i1:i2]))]
        elif tag == "delete":
            op_pairs = [("delete", "".join(tokens_a[i1:i2]))]
        elif tag == "insert":
            op_pairs = [("insert", "".join(tokens_b[j1:j2]))]
        else:  # replace
            op_pairs = [
                ("delete", "".join(tokens_a[i1:i2])),
                ("insert", "".join(tokens_b[j1:j2])),
            ]
        for op, span in op_pairs:
            if not span:
                continue
            if merged and merged[-1].op == op:
                merged[-1].text += span
            else:
                merged.append(InlineDiffToken(op=op, text=span))  # type: ignore[arg-type]
    return merged


def _align_clause_lists(
    clauses_a: List[ExtractedClause],
    clauses_b: List[ExtractedClause],
    *,
    is_attachment: bool = False,
) -> Tuple[List[Tuple[Optional[ExtractedClause], Optional[ExtractedClause], str, str]], List[Tuple[ExtractedClause, ExtractedClause]]]:
    """Align clauses across Doc A and Doc B in 3 passes to tolerate renumbering, renames, and moves.

    Returns (aligned_changes, renumbered_shifts) where each aligned_change is:
      (clause_a, clause_b, change_kind, move_hint).
    """

    used_a: Set[int] = set()
    used_b: Set[int] = set()
    pairs: List[Tuple[Optional[int], Optional[int], str, str]] = []
    renumbered_shifts: List[Tuple[ExtractedClause, ExtractedClause]] = []

    # Pass 1: Exact normalized (title, label-stripped body) match — keeps identical clauses paired across renumbering.
    by_exact_b: Dict[Tuple[str, str], List[int]] = {}
    for jb, cb in enumerate(clauses_b):
        by_exact_b.setdefault((_norm_title(cb.title), _strip_whitespace(_text_without_label(cb))), []).append(jb)

    for ia, ca in enumerate(clauses_a):
        key = (_norm_title(ca.title), _strip_whitespace(_text_without_label(ca)))
        candidates = [jb for jb in by_exact_b.get(key, []) if jb not in used_b]
        if not candidates:
            continue
        # Prefer exact unit_id match if multiple exist
        jb = next((c for c in candidates if clauses_b[c].unit_id == ca.unit_id), candidates[0])
        used_a.add(ia)
        used_b.add(jb)
        cb = clauses_b[jb]
        if ca.unit_id != cb.unit_id:
            if (ca.article or "") == (cb.article or ""):
                renumbered_shifts.append((ca, cb))
            else:
                pairs.append((ia, jb, "reordered", f"Moved unchanged from {ca.unit_id} to {cb.unit_id}"))

    # Pass 2a: Same normalized title (and top heading if available) — catches modified clauses even if renumbered.
    by_title_b: Dict[str, List[int]] = {}
    for jb, cb in enumerate(clauses_b):
        if jb not in used_b:
            t_key = _norm_title(cb.title)
            if t_key:
                by_title_b.setdefault(t_key, []).append(jb)

    for ia, ca in enumerate(clauses_a):
        if ia in used_a:
            continue
        t_key = _norm_title(ca.title)
        candidates = [jb for jb in by_title_b.get(t_key, []) if jb not in used_b]
        if not candidates:
            continue
        jb = next((c for c in candidates if clauses_b[c].unit_id == ca.unit_id), candidates[0])
        used_a.add(ia)
        used_b.add(jb)
        cb = clauses_b[jb]
        hint = f"Section number shifted from {ca.unit_id} to {cb.unit_id}" if ca.unit_id != cb.unit_id else ""
        pairs.append((ia, jb, "modified", hint))

    # Pass 2b: Same unit_id — catches clauses whose title changed in place (e.g. 'Restrictions and Ownership' -> 'Restrictions').
    by_unit_b: Dict[str, int] = {
        cb.unit_id: jb for jb, cb in enumerate(clauses_b) if jb not in used_b and cb.unit_id
    }
    for ia, ca in enumerate(clauses_a):
        if ia in used_a or not ca.unit_id:
            continue
        jb = by_unit_b.get(ca.unit_id)
        if jb is None or jb in used_b:
            continue
        used_a.add(ia)
        used_b.add(jb)
        pairs.append((ia, jb, "modified", f"Heading changed from '{ca.title}' to '{clauses_b[jb].title}'"))

    # Pass 3: Fuzzy text similarity across remaining unmatched clauses — catches moved + edited clauses.
    scored_candidates: List[Tuple[float, int, int]] = []
    for ia, ca in enumerate(clauses_a):
        if ia in used_a:
            continue
        norm_a = _normalize(ca.text)
        for jb, cb in enumerate(clauses_b):
            if jb in used_b:
                continue
            ratio = difflib.SequenceMatcher(None, norm_a, _normalize(cb.text), autojunk=False).ratio()
            if ratio >= _FUZZY_MATCH_THRESHOLD:
                scored_candidates.append((ratio, ia, jb))

    scored_candidates.sort(key=lambda item: item[0], reverse=True)
    for ratio, ia, jb in scored_candidates:
        if ia in used_a or jb in used_b:
            continue
        used_a.add(ia)
        used_b.add(jb)
        ca = clauses_a[ia]
        cb = clauses_b[jb]
        hint = f"Moved/renamed match ({ratio:.0%} similarity) from {ca.unit_id} ({ca.title}) to {cb.unit_id} ({cb.title})"
        pairs.append((ia, jb, "modified", hint))

    # Pass 4: Remaining unmatched clauses are additions or removals.
    for ia in range(len(clauses_a)):
        if ia not in used_a:
            pairs.append((ia, None, "removed", "Clause removed in Document B"))
    for jb in range(len(clauses_b)):
        if jb not in used_b:
            pairs.append((None, jb, "added", "New clause added in Document B"))

    # Sort roughly in document order (Doc B position when present, else Doc A position)
    def _sort_key(item: Tuple[Optional[int], Optional[int], str, str]) -> Tuple[int, int]:
        ia, jb, _, _ = item
        return (jb if jb is not None else (ia or 0), ia or 0)

    pairs.sort(key=_sort_key)

    resolved: List[Tuple[Optional[ExtractedClause], Optional[ExtractedClause], str, str]] = []
    for ia, jb, kind, hint in pairs:
        ca = clauses_a[ia] if ia is not None else None
        cb = clauses_b[jb] if jb is not None else None
        if is_attachment and not hint:
            hint = "Exhibit / Attachment clause"
        resolved.append((ca, cb, kind, hint))

    return resolved, renumbered_shifts


def _extract_defined_term_name(clause: ExtractedClause) -> Optional[str]:
    """Identify whether a clause defines a capitalized term (Article 1 or quoted title)."""

    raw = (clause.title or "").strip()
    is_quoted = any(q in raw for q in ('"', "“", "”"))
    if clause.article == "1" or is_quoted:
        cleaned = re.sub(r'^["“”\'\s]+|["“”\'\s]+$', "", raw)
        return cleaned or None
    return None


def _compute_definition_impacts(
    doc_b: ExtractedDocument,
    aligned_pairs: List[Tuple[Optional[ExtractedClause], Optional[ExtractedClause], str, str]],
) -> Tuple[Dict[str, List[str]], int]:
    """Find unchanged Doc B clauses that reference definitions modified/added/removed in Doc B."""

    changed_b_ids: Set[str] = {cb.unit_id for _, cb, _, _ in aligned_pairs if cb is not None}
    changed_terms: Dict[str, str] = {}
    for ca, cb, _, _ in aligned_pairs:
        for ref_clause in (cb, ca):
            if ref_clause is None:
                continue
            term = _extract_defined_term_name(ref_clause)
            if term:
                changed_terms[term.lower()] = ref_clause.unit_id

    if not changed_terms:
        return {}, 0

    impacts_by_def_unit: Dict[str, List[str]] = {}
    impacted_unchanged_units: Set[str] = set()

    for clause in doc_b.clauses + doc_b.attachment_clauses:
        if clause.unit_id in changed_b_ids:
            continue
        for usage in clause.definitions_used:
            def_unit = changed_terms.get(usage.term.strip().lower())
            if def_unit:
                impacted_unchanged_units.add(clause.unit_id)
                note = f"Term '{usage.term}' used in unchanged Section {clause.unit_id} ({clause.title})"
                impacts_by_def_unit.setdefault(def_unit, []).append(note)

    return impacts_by_def_unit, len(impacted_unchanged_units)


def _clause_reference_warnings(clause_a: Optional[ExtractedClause], clause_b: Optional[ExtractedClause]) -> List[str]:
    """Build deterministic warnings when Doc B introduces broken refs or unfilled placeholders."""

    if clause_b is None:
        return []
    warnings: List[str] = []
    old_broken = set(clause_a.rule_checks.broken_references) if clause_a else set()
    for ref in clause_b.rule_checks.broken_references:
        suffix = " (newly broken)" if ref not in old_broken else ""
        warnings.append(f"Broken reference: {ref}{suffix}")

    old_placeholders = set(clause_a.rule_checks.placeholders) if clause_a else set()
    for ph in clause_b.rule_checks.placeholders:
        if ph not in old_placeholders:
            warnings.append(f"New unfilled placeholder: {ph}")
    return warnings


def _align_documents(doc_a: ExtractedDocument, doc_b: ExtractedDocument, extraction_source: str) -> AlignmentResult:
    """Align clauses + attachment clauses and compute deterministic legal-graph metadata."""

    body_pairs, body_renumbered = _align_clause_lists(doc_a.clauses, doc_b.clauses, is_attachment=False)
    att_pairs, att_renumbered = _align_clause_lists(doc_a.attachment_clauses, doc_b.attachment_clauses, is_attachment=True)

    all_pairs = body_pairs + att_pairs
    renumbered_shifts = body_renumbered + att_renumbered
    impacts_by_def_unit, indirect_count = _compute_definition_impacts(doc_b, all_pairs)

    old_broken_doc = set(doc_a.document.broken_references)
    broken_added = [ref for ref in doc_b.document.broken_references if ref not in old_broken_doc]

    regions: List[DiffRegion] = []
    for ca, cb, kind, hint in all_pairs:
        if kind == "modified" and ca is not None and cb is not None:
            if _strip_whitespace(ca.text) == _strip_whitespace(cb.text) and ca.unit_id == cb.unit_id:
                continue
            diff_a, diff_b = _intra_clause_diff(ca, cb)
            if not diff_a and not diff_b and _norm_title(ca.title) == _norm_title(cb.title):
                continue
        elif kind == "added" and cb is not None:
            diff_a, diff_b = [], _sentence_list(cb)
        elif kind == "removed" and ca is not None:
            diff_a, diff_b = _sentence_list(ca), []
        else:  # reordered across articles
            diff_a = [ca.text] if ca else []
            diff_b = [cb.text] if cb else []

        sec_label = _section_label(cb or ca)
        if cb and cb in doc_b.attachment_clauses and not sec_label.startswith("Exhibit"):
            sec_label = "Exhibits & Schedules"

        def_key = (cb or ca).unit_id if (cb or ca) else ""
        impacts = impacts_by_def_unit.get(def_key, [])
        ref_warnings = _clause_reference_warnings(ca, cb)

        regions.append(
            DiffRegion(
                region_id=len(regions) + 1,
                change_kind=kind,
                clause_a=ca,
                clause_b=cb,
                section_label=sec_label,
                diff_lines_a=diff_a,
                diff_lines_b=diff_b,
                move_hint=hint,
                indirect_impacts=impacts,
                reference_warnings=ref_warnings,
            )
        )

    return AlignmentResult(
        regions=regions,
        renumbered_shifts=renumbered_shifts,
        indirect_impacts_count=indirect_count,
        broken_references_added=broken_added,
        extraction_source=extraction_source,
    )


def _format_regions_digest(regions: List[DiffRegion]) -> str:
    """Format a batch of DiffRegions into the prompt digest consumed by Claude."""

    blocks: List[str] = []
    for r in regions:
        unit_a = r.clause_a.unit_id if r.clause_a else "(none)"
        unit_b = r.clause_b.unit_id if r.clause_b else "(none)"
        title = (r.clause_b or r.clause_a).title if (r.clause_b or r.clause_a) else ""
        meta = f"unit_a={unit_a} | unit_b={unit_b} | section={r.section_label} | title={title}"
        if r.move_hint:
            meta += f" | note={r.move_hint}"

        orig_text = r.clause_a.text if r.clause_a else "(nothing - this clause appears only in the revised version)"
        rev_text = r.clause_b.text if r.clause_b else "(nothing - this clause appeared only in the original version)"
        what_orig = "\n".join(r.diff_lines_a) if r.diff_lines_a else "(nothing - newly added)"
        what_rev = "\n".join(r.diff_lines_b) if r.diff_lines_b else "(nothing - removed)"

        blocks.append(
            "\n".join(
                [
                    f"=== Change region {r.region_id} ===",
                    f"[METADATA]: {meta}",
                    "[ORIGINAL CLAUSE]:",
                    orig_text,
                    "[REVISED CLAUSE]:",
                    rev_text,
                    "[WHAT CHANGED - original]:",
                    what_orig,
                    "[WHAT CHANGED - revised]:",
                    what_rev,
                ]
            )
        )
    return "\n\n".join(blocks)


def _parse_changes(raw: str) -> Optional[List[HolisticChange]]:
    """Parse free-text JSON into HolisticChange items, tolerating surrounding fences/prose."""

    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()

    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None

    try:
        data = json.loads(text[start : end + 1])
        return HolisticCompareResponse.model_validate(data).changes
    except Exception:
        return None


async def _classify_batch(
    batch: List[DiffRegion],
    llm_client: BaseLLMModel,
    semaphore: asyncio.Semaphore,
    session_id: str,
) -> List[HolisticChange]:
    """Classify one batch of <= MAX_REGIONS_PER_BATCH regions with one retry."""

    digest = _format_regions_digest(batch)
    async with semaphore:
        for attempt in range(2):
            chunks: List[str] = []
            async for chunk in llm_client.generate_stream(
                prompt=_COMPARISON_USER,
                context={"diff_digest": digest},
                session_id=session_id,
                system_message=_COMPARISON_SYSTEM,
                max_tokens=_DIFF_MAX_TOKENS,
            ):
                chunks.append(chunk)

            parsed = _parse_changes("".join(chunks))
            if parsed is not None:
                return parsed
            logger.warning("Change classification batch parse failed", attempt=attempt + 1, batch_size=len(batch), session_id=session_id)

    raise ValueError("Could not parse a valid change list from the model output.")


def _build_entry(region: DiffRegion, classified: Optional[HolisticChange]) -> ChangeEntry:
    """Merge LLM legal classification with deterministic Python-held clause data."""

    text_a = region.clause_a.text if region.clause_a else None
    text_b = region.clause_b.text if region.clause_b else None
    inline_diff = _compute_inline_diff(text_a, text_b)

    fallback_title = (region.clause_b or region.clause_a).title if (region.clause_b or region.clause_a) else f"Clause {region.region_id}"
    heading_path = list((region.clause_b or region.clause_a).heading_path) if (region.clause_b or region.clause_a) else []

    if classified is not None:
        clause_name = classified.clause_name or fallback_title
        change_type = classified.change_type
        modification_type = classified.modification_type
        risk_level = classified.risk_level
        affected_party = classified.affected_party
        summary = classified.summary
        is_substantive = classified.is_substantive
    else:
        clause_name = fallback_title
        change_type = region.change_kind
        modification_type = "language" if region.change_kind == "modified" else None
        risk_level = "medium"
        affected_party = None
        summary = region.move_hint or f"Clause {region.change_kind} in Document B."
        is_substantive = region.change_kind != "reordered"

    return ChangeEntry(
        clause_name=clause_name,
        section=region.section_label,
        change_type=change_type,
        modification_type=modification_type,
        risk_level=risk_level,
        affected_party=affected_party,
        confidence="high",
        text_from_doc_a=text_a,
        text_from_doc_b=text_b,
        summary=summary,
        is_substantive=is_substantive,
        unit_id_a=region.clause_a.unit_id if region.clause_a else None,
        unit_id_b=region.clause_b.unit_id if region.clause_b else None,
        heading_path=heading_path,
        paragraph_ids_a=list(region.clause_a.paragraph_ids) if region.clause_a else [],
        paragraph_ids_b=list(region.clause_b.paragraph_ids) if region.clause_b else [],
        inline_diff=inline_diff,
        indirect_definition_impacts=region.indirect_impacts,
        reference_warnings=region.reference_warnings,
    )


def _merge_batch_entries(batch: List[DiffRegion], classified_list: List[HolisticChange]) -> List[ChangeEntry]:
    """Attach Python-held verbatim texts and metadata onto classified batch entries."""

    by_id: Dict[int, HolisticChange] = {c.region_id: c for c in classified_list}
    return [_build_entry(region, by_id.get(region.region_id)) for region in batch]


def _build_renumbered_entry(shifts: List[Tuple[ExtractedClause, ExtractedClause]]) -> ChangeEntry:
    """Group cascade section-number shifts into one low-risk non-substantive entry."""

    examples = [f"{a.unit_id}->{b.unit_id} ({b.title})" for a, b in shifts[:4]]
    more = f", and {len(shifts) - 4} more" if len(shifts) > 4 else ""
    summary = (
        f"{len(shifts)} unchanged clause(s) shifted section numbering due to insertions or removals: "
        f"{', '.join(examples)}{more}."
    )
    return ChangeEntry(
        clause_name="Renumbered Clauses (Unchanged Text)",
        section="Structural / Renumbering",
        change_type="reordered",
        modification_type="structural",
        risk_level="low",
        affected_party=None,
        confidence="high",
        text_from_doc_a=None,
        text_from_doc_b=None,
        summary=summary,
        is_substantive=False,
        unit_id_a=", ".join(a.unit_id for a, _ in shifts),
        unit_id_b=", ".join(b.unit_id for _, b in shifts),
    )


def group_by_section(changes: List[ChangeEntry]) -> List[SectionGroup]:
    """Group change entries by deterministic parent section heading."""

    section_map: Dict[str, List[ChangeEntry]] = {}
    for change in changes:
        section = change.section or "General / Ungrouped"
        section_map.setdefault(section, []).append(change)
    return [SectionGroup(section_name=name, changes=entries) for name, entries in section_map.items()]


def _compute_summary(
    changes: List[ChangeEntry],
    alignment: AlignmentResult,
    llm_calls_made: int,
) -> CompareSummary:
    """Compute aggregate statistics from all detected changes."""

    added = sum(1 for c in changes if c.change_type == "added")
    removed = sum(1 for c in changes if c.change_type == "removed")
    modified = sum(1 for c in changes if c.change_type == "modified")
    reordered = sum(1 for c in changes if c.change_type == "reordered")
    high_risk = sum(1 for c in changes if c.risk_level == "high")

    if high_risk > 0:
        overall_risk = "high"
    elif any(c.risk_level == "medium" for c in changes):
        overall_risk = "medium"
    else:
        overall_risk = "low"

    return CompareSummary(
        total_changes=len(changes),
        added=added,
        removed=removed,
        modified=modified,
        reordered=reordered,
        overall_risk=overall_risk,
        high_risk_count=high_risk,
        llm_calls_made=llm_calls_made,
        llm_calls_skipped=len(alignment.renumbered_shifts),
        renumbered_count=len(alignment.renumbered_shifts),
        indirect_impacts_count=alignment.indirect_impacts_count,
        broken_references_added=alignment.broken_references_added,
        extraction_source=alignment.extraction_source,
    )


def _zero_changes_summary(extraction_source: str = "clause_extractor_api") -> CompareSummary:
    """Summary for identical, empty, or only-trivially-different comparisons."""

    return CompareSummary(
        total_changes=0,
        added=0,
        removed=0,
        modified=0,
        reordered=0,
        overall_risk="low",
        high_risk_count=0,
        llm_calls_made=0,
        llm_calls_skipped=0,
        extraction_source=extraction_source,
    )


async def run(
    session_id: str,
    document_a: Optional[Document] = None,
    document_b: Optional[Document] = None,
    *,
    file_a_bytes: Optional[bytes] = None,
    filename_a: str = "document_a.docx",
    file_b_bytes: Optional[bytes] = None,
    filename_b: str = "document_b.docx",
) -> CompareResponse:
    """Compare two documents clause-wise via the Clause Extraction API and parallel batched LLM calls."""

    llm_client = get_bedrock_model()
    session_manager = get_session_manager()

    if file_a_bytes is None and document_a is not None:
        file_a_bytes = _doc_bytes_from_document(document_a)
    if file_b_bytes is None and document_b is not None:
        file_b_bytes = _doc_bytes_from_document(document_b)
    if file_a_bytes is None or file_b_bytes is None:
        raise ValueError("Both Document A and Document B must be provided.")

    try:
        doc_a, doc_b, extraction_source = await _load_extracted_documents(
            file_a_bytes,
            filename_a,
            file_b_bytes,
            filename_b,
        )
    except Exception as exc:
        logger.error("Clause extraction failed", error=str(exc), session_id=session_id)
        return CompareResponse(
            success=False,
            error=f"Comparison failed during clause extraction: {exc}",
            summary=_zero_changes_summary(),
            sections=[],
        )

    hash_a = _document_fingerprint(doc_a)
    hash_b = _document_fingerprint(doc_b)

    session_data = session_manager.get_or_create_session(session_id=session_id)
    cached_data = session_data.tool_results.get(AGENT_NAME)
    if cached_data and cached_data.get("doc_1_hash") == hash_a and cached_data.get("doc_2_hash") == hash_b:
        logger.info("Cache hit for session", session_id=session_id, agent=AGENT_NAME)
        return CompareResponse(
            success=cached_data.get("success", True),
            message=cached_data.get("message"),
            summary=cached_data.get("summary", _zero_changes_summary(extraction_source)),
            sections=cached_data.get("sections", []),
        )

    if hash_a == hash_b:
        return CompareResponse(
            success=True,
            message="Both documents are identical. Provide two different documents to compare.",
            summary=_zero_changes_summary(extraction_source),
            sections=[],
        )

    if not doc_a.clauses and not doc_b.clauses and not doc_a.attachment_clauses and not doc_b.attachment_clauses:
        return CompareResponse(success=True, summary=_zero_changes_summary(extraction_source), sections=[])

    alignment = _align_documents(doc_a, doc_b, extraction_source)
    logger.info(
        "Clause alignment complete",
        changed_regions=len(alignment.regions),
        renumbered_shifts=len(alignment.renumbered_shifts),
        extraction_source=extraction_source,
        session_id=session_id,
    )

    if not alignment.regions and not alignment.renumbered_shifts:
        return CompareResponse(
            success=True,
            message="No substantive differences found.",
            summary=_zero_changes_summary(extraction_source),
            sections=[],
        )

    entries: List[ChangeEntry] = []
    llm_calls_made = 0

    if alignment.regions:
        batches = [
            alignment.regions[i : i + MAX_REGIONS_PER_BATCH]
            for i in range(0, len(alignment.regions), MAX_REGIONS_PER_BATCH)
        ]
        llm_calls_made = len(batches)
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_BATCHES)
        try:
            batch_results = await asyncio.gather(
                *[_classify_batch(batch, llm_client, semaphore, session_id) for batch in batches]
            )
        except Exception as exc:
            logger.error("Change classification failed", error=str(exc), session_id=session_id)
            return CompareResponse(
                success=False,
                error=f"Comparison failed: {exc}",
                summary=_zero_changes_summary(extraction_source),
                sections=[],
            )

        for batch, classified_list in zip(batches, batch_results):
            entries.extend(_merge_batch_entries(batch, classified_list))

    if alignment.renumbered_shifts:
        entries.append(_build_renumbered_entry(alignment.renumbered_shifts))

    sections = group_by_section(entries)
    summary = _compute_summary(entries, alignment, llm_calls_made)

    logger.info(
        "Compare complete",
        total_changes=summary.total_changes,
        added=summary.added,
        removed=summary.removed,
        modified=summary.modified,
        reordered=summary.reordered,
        llm_calls_made=llm_calls_made,
        renumbered=summary.renumbered_count,
        session_id=session_id,
    )

    message = "No substantive differences found." if summary.total_changes == 0 else None
    response = CompareResponse(success=True, message=message, summary=summary, sections=sections)

    if session_data is not None:
        session_data.tool_results[AGENT_NAME] = {
            "doc_1_hash": hash_a,
            "doc_2_hash": hash_b,
            "success": response.success,
            "message": response.message,
            "summary": summary.model_dump(),
            "sections": [sec.model_dump() for sec in sections],
        }

    return response


async def compare_documents_stream_service(
    session_id: str,
    document_a: Optional[Document] = None,
    document_b: Optional[Document] = None,
    *,
    file_a_bytes: Optional[bytes] = None,
    filename_a: str = "document_a.docx",
    file_b_bytes: Optional[bytes] = None,
    filename_b: str = "document_b.docx",
) -> AsyncIterator[str]:
    """Stream clause-wise comparison results as SSE fragments forming a valid JSON object.

    Runs the Clause Extraction API concurrently, aligns clauses in Python, then streams
    Python-enriched `ChangeEntry` items batch-by-batch as parallel LLM classification batches
    complete—eliminating mid-stream JSON truncation on large contracts.
    """

    def frame(fragment: str) -> str:
        return f"data: {json.dumps(fragment)}\n\n"

    tasks: List[asyncio.Task[Tuple[int, List[ChangeEntry]]]] = []
    try:
        llm_client = get_bedrock_model()

        if file_a_bytes is None and document_a is not None:
            file_a_bytes = _doc_bytes_from_document(document_a)
        if file_b_bytes is None and document_b is not None:
            file_b_bytes = _doc_bytes_from_document(document_b)
        if file_a_bytes is None or file_b_bytes is None:
            yield f"data: {json.dumps({'error': 'Both Document A and Document B must be provided.'})}\n\n"
            yield "data: [DONE]\n\n"
            return

        doc_a, doc_b, extraction_source = await _load_extracted_documents(
            file_a_bytes,
            filename_a,
            file_b_bytes,
            filename_b,
        )

        hash_a = _document_fingerprint(doc_a)
        hash_b = _document_fingerprint(doc_b)

        if hash_a == hash_b:
            yield f"data: {json.dumps({'message': 'Both documents are identical. Provide two different documents to compare.'})}\n\n"
            yield "data: [DONE]\n\n"
            return

        if not doc_a.clauses and not doc_b.clauses and not doc_a.attachment_clauses and not doc_b.attachment_clauses:
            yield f"data: {json.dumps({'message': 'No content found in the documents.'})}\n\n"
            yield "data: [DONE]\n\n"
            return

        alignment = _align_documents(doc_a, doc_b, extraction_source)
        if not alignment.regions and not alignment.renumbered_shifts:
            yield f"data: {json.dumps({'message': 'No substantive differences found.'})}\n\n"
            yield "data: [DONE]\n\n"
            return

        batches = [
            alignment.regions[i : i + MAX_REGIONS_PER_BATCH]
            for i in range(0, len(alignment.regions), MAX_REGIONS_PER_BATCH)
        ]
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_BATCHES)

        async def _run_and_merge(idx: int, batch: List[DiffRegion]) -> Tuple[int, List[ChangeEntry]]:
            classified = await _classify_batch(batch, llm_client, semaphore, session_id)
            return idx, _merge_batch_entries(batch, classified)

        tasks = [asyncio.create_task(_run_and_merge(idx, b)) for idx, b in enumerate(batches)]

        yield frame('{"changes": [')

        emitted: List[ChangeEntry] = []
        # Await in document order so streamed changes appear sequentially.
        for task in tasks:
            _, batch_entries = await task
            for entry in batch_entries:
                separator = "" if not emitted else ","
                yield frame(separator + entry.model_dump_json())
                emitted.append(entry)

        if alignment.renumbered_shifts:
            renum_entry = _build_renumbered_entry(alignment.renumbered_shifts)
            separator = "" if not emitted else ","
            yield frame(separator + renum_entry.model_dump_json())
            emitted.append(renum_entry)

        summary = _compute_summary(emitted, alignment, len(batches))
        yield frame(f'], "summary": {summary.model_dump_json()}}}')
        yield "data: [DONE]\n\n"

    except Exception as exc:
        logger.exception("Compare streaming failed", session_id=session_id)
        for task in tasks:
            task.cancel()
        yield f'data: {json.dumps({"error": str(exc)})}\n\n'
        yield "data: [DONE]\n\n"
