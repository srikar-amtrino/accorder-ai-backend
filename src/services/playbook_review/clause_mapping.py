"""Map playbook rules to the clauses the Clause Extraction API found, by the clauses' heading paths.

The extractor gives every clause its heading path, outermost first: the
heading of the article it sits in ("Fees and Payment"), then the clause's own
heading, which says what kind of clause it is ("Invoicing"). A rule goes to
the clauses whose heading path covers the words of the rule's clause heading
(its title, when the playbook gives no separate heading). Taken together the
two levels name a clause far better than either title alone: "Fees and Invoicing" is not the heading of any clause, but
it is covered by "Fees and Payment > Invoicing".

Words count by how rare they are among the headings: "invoice" says more than
"services", and a word no heading uses ("Actions" in "Limitation of Actions")
counts in full against the match, so that rule does not land on "Limitation of
Liability". Tags are not matched against headings: a tag alone lands on the
wrong clause too often ("Contract Changes" on "Independent Contractor"); they
help the search instead. A compound title that no heading covers whole
("Governing Law & Dispute Resolution") is mapped part by part.

For each rule group (a primary rule with its fallbacks) the mapping says one of:

- mapped: the clauses whose headings cover the rule, best first; the clauses of
  the article the rule names come before a clause elsewhere whose own heading
  mentions it (a definition, say). Several rules can be about one article
  ("Services", "General"), so among clauses that match equally well the ones
  whose text shares the most words with the rule's own position come first;
- no_clause: no heading covers the rule. The caller searches the document
  before reporting the clause as missing, starting with the near misses;
- no_headings: the extraction found no headings at all, so every rule is searched.

Fallback positions share the mapping of their primary rule. Nothing here calls a model.
"""

import math
import re
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from src.schemas.clause_extraction_output import ClauseExtractionOutput, ExtractedClause
from src.schemas.playbook_review import ReviewOutcome, RuleInfo
from src.services.playbook_review.review_logic import Decision, RuleGroup

LEAD_IN = "lead_in"

# The share of a rule title's (weighted) words a heading path must hold for the rule to map to the clause.
MATCH_THRESHOLD = 0.6
# Below the threshold but at least this: a near miss, searched first.
NEAR_MISS_THRESHOLD = 0.3
MAX_NEAR_MISSES = 3
# A clause "heading" longer than this is a sentence the extractor took for a title, not a heading.
MAX_HEADING_WORDS = 10

# Words that say nothing about which clause a rule is about.
_STOPWORDS = frozenset(
    "a an and any are as at be by for from if in into is it of on or such that the this to under will with without shall may must not no its their "
    "agreement clause clauses provision provisions party parties section".split()
)


class MappingStatus(str, Enum):
    MAPPED = "mapped"
    NO_CLAUSE = "no_clause"
    NO_HEADINGS = "no_headings"


def _stem(word: str) -> str:
    """A crude stem that is enough for contract headings: invoice and invoicing, terminate and termination, fee and fees."""

    if len(word) > 6:
        return word[:6]
    return word[:-1] if word.endswith("s") and len(word) > 3 else word


# Words contracts use for the same thing; each is read as the one it maps to.
_SYNONYMS = {
    "customer": "client",
    "provider": "supplier",
    "vendor": "supplier",
    "modification": "amendment",
    "variation": "amendment",
    "liable": "liability",
    "licence": "license",
    "licencing": "license",
    "advertising": "publicity",
    "advertise": "publicity",
}


# A converted PDF can leave a letter standing alone inside a word: "Sup p ort", "Ap p lication".
_SPLIT_LETTER = re.compile(r"(?<=[a-z]) ([b-hj-z]) (?=[a-z])")


def _words(*texts: Optional[str]) -> Set[str]:
    words: Set[str] = set()
    for text in texts:
        for word in re.findall(r"[a-z0-9]+", _SPLIT_LETTER.sub(r"\1", (text or "").casefold())):
            if len(word) > 2 and word not in _STOPWORDS:
                singular = word[:-1] if word.endswith("s") else word
                words.add(_stem(_SYNONYMS.get(singular, word)))
    return words


def title_parts(title: str) -> List[str]:
    """The subjects of a compound title: "Governing Law & Dispute Resolution" -> ["Governing Law", "Dispute Resolution"]. Empty for a simple title."""

    parts = [part.strip() for part in re.split(r"\s*(?:&|/|,|;|\band\b)\s*", title, flags=re.IGNORECASE) if _words(part)]
    return parts if len(parts) > 1 else []


_FOLDS = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', " ": " "})


def _fold(text: str) -> str:
    return " ".join((text or "").translate(_FOLDS).split()).lower()


def _dedupe(values: Iterable[str]) -> Tuple[str, ...]:
    seen: Dict[str, None] = {}
    for value in values:
        if value and value not in seen:
            seen[value] = None
    return tuple(seen)


# ----------------------------------------------------------------------------
# Clauses
# ----------------------------------------------------------------------------


def clean_heading_path(heading_path: Sequence[str]) -> Tuple[str, ...]:
    """The headings worth matching: blanks dropped, a heading repeated at the next level (["Insurance", "Insurance"])
    kept once, and a clause "heading" that is really a sentence left out."""

    levels: List[str] = []
    for depth, heading in enumerate(heading for heading in heading_path if heading and heading.strip()):
        heading = heading.strip()
        if depth > 0 and len(heading.split()) > MAX_HEADING_WORDS:
            continue
        if levels and _fold(heading) == _fold(levels[-1]):
            continue
        levels.append(heading)
    return tuple(levels)


@dataclass(frozen=True)
class DocumentClause:
    """One extracted clause, with what the review needs to know about it."""

    order: int
    unit_id: str
    label: str
    article: Optional[str]
    heading_path: Tuple[str, ...]
    paragraph_ids: Tuple[str, ...]
    text: str
    sentences: Tuple[Tuple[str, str], ...]
    # Text that introduces the clause, such as "Company will:" before a list of obligations.
    lead_in: Optional[str] = None
    lead_in_complete: bool = True
    reference_unit_ids: Tuple[str, ...] = ()

    @property
    def clause_heading(self) -> Optional[str]:
        """The outer heading: the clause's subject, e.g. 'Fees and Payment'."""

        return self.heading_path[0] if self.heading_path else None

    @property
    def sub_headings(self) -> Tuple[str, ...]:
        """The inner headings: what kind of clause it is, e.g. 'Invoicing'."""

        return self.heading_path[1:]

    @property
    def name(self) -> str:
        """How the clause is shown to a reviewer, e.g. '4(c) Fees and Payment > Invoicing'."""

        return f"{self.label} {' > '.join(self.heading_path)}".strip()


def _resolve_references(clause: ExtractedClause, unit_by_label: Dict[str, str], unit_ids: Set[str]) -> Tuple[str, ...]:
    """The unit ids of the clauses this clause refers to, where the reference points at a clause that was extracted."""

    resolved = []
    for reference in clause.references:
        for candidate in (reference.resolves_to, reference.label):
            if not candidate:
                continue
            candidate = candidate.strip()
            target = candidate if candidate in unit_ids else unit_by_label.get(candidate)
            if target and target != clause.unit_id:
                resolved.append(target)
                break
    return _dedupe(resolved)


def clauses_from_extraction(extraction: ClauseExtractionOutput) -> List[DocumentClause]:
    """The extracted clauses in document order, each with its lead-in attached and its references resolved.

    A lead-in ("Company will:") is attached to the clauses of its article that
    come after it, because the clauses do not make sense without it. The
    extractor sends only the opening of a lead-in, so a lead-in that was cut
    short is marked as incomplete.
    """

    lead_ins = [unit for unit in extraction.non_clause_units if (unit.kind or "").strip().lower() == LEAD_IN and unit.text_start.strip()]
    unit_ids = {clause.unit_id for clause in extraction.clauses}
    unit_by_label = {clause.label.strip(): clause.unit_id for clause in extraction.clauses if clause.label}

    place = extraction.document_order()

    clauses: List[DocumentClause] = []
    for order, clause in enumerate(sorted(extraction.clauses, key=lambda clause: place[clause.unit_id])):
        lead_in = None
        lead_in_complete = True
        for unit in lead_ins:
            if clause.article is None or unit.unit_id != clause.article or place[unit.unit_id] > place[clause.unit_id]:
                continue
            lead_in = unit.text_start.strip()
            lead_in_complete = unit.text_is_complete
        clauses.append(
            DocumentClause(
                order=order,
                unit_id=clause.unit_id,
                label=(clause.label or clause.unit_id).strip(),
                article=clause.article,
                heading_path=clean_heading_path(clause.heading_path or ([clause.title] if clause.title else [])),
                paragraph_ids=tuple(clause.paragraph_ids),
                text=clause.text,
                sentences=tuple((sentence.id, sentence.text) for sentence in clause.sentences),
                lead_in=lead_in,
                lead_in_complete=lead_in_complete,
                reference_unit_ids=_resolve_references(clause, unit_by_label, unit_ids),
            )
        )
    return clauses


def extraction_warnings(clauses: Sequence[DocumentClause]) -> List[str]:
    """What the reviewer should know about the extraction before trusting the mapping."""

    warnings = []
    if clauses and not any(clause.heading_path for clause in clauses):
        warnings.append("The clause extraction found no headings, so no rule could be mapped by heading; every rule was searched for instead.")
    unheaded = [clause.label for clause in clauses if not clause.heading_path]
    if unheaded and len(unheaded) < len(clauses):
        warnings.append(f"{len(unheaded)} extracted clause(s) have no heading and can only be found by search: {', '.join(unheaded[:10])}{' ...' if len(unheaded) > 10 else ''}")
    cut_short = sorted({clause.article or clause.label for clause in clauses if clause.lead_in and not clause.lead_in_complete})
    if cut_short:
        warnings.append(f"The extractor sent only the opening of the lead-in text of article(s) {', '.join(cut_short)}.")
    return warnings


# ----------------------------------------------------------------------------
# Rules to clauses, by heading path
# ----------------------------------------------------------------------------


@dataclass(frozen=True)
class ClauseMatch:
    clause: DocumentClause
    # Share of the rule's title the whole heading path covers, 0 to 1.
    coverage: float
    # The same, for the outer heading alone and for the inner headings alone.
    heading_coverage: float = 0.0
    sub_heading_coverage: float = 0.0
    # The title, or the part of a compound title, the headings were matched against.
    matched_on: str = ""
    # How much of the rule's own wording the clause's text shares, 0 to 1. It orders equal matches; it never makes one.
    relevance: float = 0.0


@dataclass
class RuleMapping:
    """Where in the document one rule group applies."""

    group_index: int
    rule_title: str
    rule_id: Optional[str]
    status: MappingStatus
    matches: List[ClauseMatch] = field(default_factory=list)
    # Clauses whose headings came close: search them first.
    near_misses: List[ClauseMatch] = field(default_factory=list)
    # Clauses the matched clauses refer to, which may hold part of the answer.
    linked_unit_ids: List[str] = field(default_factory=list)
    note: str = ""

    @property
    def unit_ids(self) -> List[str]:
        return [match.clause.unit_id for match in self.matches]

    @property
    def paragraph_ids(self) -> List[str]:
        return list(_dedupe(paragraph_id for match in self.matches for paragraph_id in match.clause.paragraph_ids))

    @property
    def needs_search(self) -> bool:
        """Whether the clause has to be looked for in the text before the rule can be reported as missing."""

        return self.status is not MappingStatus.MAPPED


class HeadingIndex:
    """The heading words of every clause, each weighted by how few clauses use it."""

    def __init__(self, clauses: Sequence[DocumentClause]) -> None:
        self.clauses = list(clauses)
        self.heading_words = {clause.unit_id: _words(clause.clause_heading) for clause in self.clauses}
        self.sub_heading_words = {clause.unit_id: _words(*clause.sub_headings) for clause in self.clauses}
        frequency: Dict[str, int] = {}
        for clause in self.clauses:
            for word in self.heading_words[clause.unit_id] | self.sub_heading_words[clause.unit_id]:
                frequency[word] = frequency.get(word, 0) + 1
        self.frequency = frequency
        self.count = max(len(self.clauses), 1)

    def weight(self, word: str) -> float:
        # A word no heading uses weighs as much as the rarest: missing it costs the match the most.
        return math.log(1 + self.count / max(self.frequency.get(word, 0), 1))

    def coverage(self, name: Set[str], words: Set[str]) -> float:
        total = sum(self.weight(word) for word in name)
        return sum(self.weight(word) for word in name & words) / total if total else 0.0

    def score(self, title: str, clause: DocumentClause) -> ClauseMatch:
        """How well the clause's heading path covers a rule title (or one part of a compound title)."""

        name = _words(title)
        heading = self.heading_words[clause.unit_id]
        sub_heading = self.sub_heading_words[clause.unit_id]
        return ClauseMatch(
            clause=clause,
            coverage=self.coverage(name, heading | sub_heading),
            heading_coverage=self.coverage(name, heading),
            sub_heading_coverage=self.coverage(name, sub_heading),
            matched_on=title,
        )


def _rank(match: ClauseMatch) -> Tuple:
    return (-round(match.coverage, 6), -round(match.heading_coverage, 6), -round(match.sub_heading_coverage, 6), -round(match.relevance, 6), match.clause.order)


class _TextRelevance:
    """How much of a rule's own wording each clause's text shares, a word counting for more the fewer clauses use it."""

    def __init__(self, clauses: Sequence[DocumentClause]) -> None:
        self.words = {clause.unit_id: _words(clause.text, *clause.sub_headings) for clause in clauses}
        frequency: Dict[str, int] = {}
        for words in self.words.values():
            for word in words:
                frequency[word] = frequency.get(word, 0) + 1
        self.rarity = {word: math.log(1 + len(self.words) / count) for word, count in frequency.items()}

    def score(self, rule: RuleInfo, clause: DocumentClause) -> float:
        wanted = {word for word in _rule_detail_words(rule) if word in self.rarity}
        total = sum(self.rarity[word] for word in wanted)
        return sum(self.rarity[word] for word in wanted & self.words[clause.unit_id]) / total if total else 0.0


def map_rules(groups: Sequence[RuleGroup], clauses: Sequence[DocumentClause]) -> List[RuleMapping]:
    """Map every rule group to the clauses whose heading paths cover its clause heading."""

    index = HeadingIndex(clauses)
    relevance = _TextRelevance(clauses)
    has_headings = any(clause.heading_path for clause in clauses)
    by_unit = {clause.unit_id: clause for clause in clauses}
    mappings = []

    for group in groups:
        mapping = RuleMapping(group_index=group.index, rule_title=group.rule.title, rule_id=group.rule.rule_id, status=MappingStatus.NO_CLAUSE)
        mappings.append(mapping)
        if not has_headings:
            mapping.status = MappingStatus.NO_HEADINGS
            mapping.note = "The clause extraction found no headings."
            continue

        heading = group.rule.heading
        headed = [clause for clause in clauses if clause.heading_path]
        closeness = {clause.unit_id: relevance.score(group.rule, clause) for clause in headed}
        scored = sorted((replace(index.score(heading, clause), relevance=closeness[clause.unit_id]) for clause in headed), key=_rank)
        mapping.matches = [match for match in scored if match.coverage >= MATCH_THRESHOLD]
        # A compound title ("Confidentiality & Data Protection") names several subjects. A subject the
        # whole-title matches already cover adds nothing; any other is mapped on its own.
        for part in title_parts(heading):
            if any(index.score(part, match.clause).coverage >= MATCH_THRESHOLD for match in mapping.matches):
                continue
            mapped = set(mapping.unit_ids)
            part_matches = (replace(index.score(part, clause), relevance=closeness[clause.unit_id]) for clause in headed if clause.unit_id not in mapped)
            mapping.matches += [match for match in part_matches if match.coverage >= MATCH_THRESHOLD]
        mapping.matches.sort(key=_rank)
        if mapping.matches:
            mapping.status = MappingStatus.MAPPED
            matched = set(mapping.unit_ids)
            linked = (unit_id for match in mapping.matches for unit_id in match.clause.reference_unit_ids if unit_id not in matched and unit_id in by_unit)
            mapping.linked_unit_ids = list(_dedupe(linked))
        else:
            mapping.near_misses = [match for match in scored if match.coverage >= NEAR_MISS_THRESHOLD][:MAX_NEAR_MISSES]
            mapping.note = "No clause heading covers the rule; search the document before reporting it as missing."

    return mappings


def mapping_counts(mappings: Sequence[RuleMapping]) -> Dict[str, int]:
    counts = {status.value: 0 for status in MappingStatus}
    for mapping in mappings:
        counts[mapping.status.value] += 1
    return counts


# ----------------------------------------------------------------------------
# From the mapping to the review
# ----------------------------------------------------------------------------

# Paragraphs pointed at per rule, so an article with many clauses does not flood the prompt.
MAX_POINTED_PARAGRAPHS = 8
# Passages the search offers for a rule no clause was mapped to.
MAX_SEARCH_HITS = 3
# A document paragraph shorter than this is not matched to a clause by its text: a heading or "Company will:" would match too much.
_MIN_LOCATE_CHARS = 25

FOUND_BY_HEADING = "heading_path"
FOUND_BY_SEARCH = "search"

# Words of a rule's instruction that say nothing about its subject: how reviewers write, and who the parties are.
_INSTRUCTION_STOPWORDS = frozenset(
    _stem(word) for word in "verify confirm check ensure flag assess whether should review reviewer contract also including include customer provider supplier client company vendor".split()
)
# A passage that names the rule's subject in its opening words (its heading) ranks above one that mentions it in passing.
_HEADING_WORDS = 8
_HEADING_BONUS = 2.0


def _rule_detail_words(rule: RuleInfo) -> Set[str]:
    """The words that say what the rule is after, beyond its title."""

    return _words(rule.instruction, rule.description, rule.preferred_position) - _INSTRUCTION_STOPWORDS


def _locate(clause: DocumentClause, paragraphs: Dict[str, str], folded: Dict[str, str]) -> List[str]:
    """The ids, among the document paragraphs under review, that hold the clause.

    The extractor numbers paragraphs itself (P00001, ...). When the review was
    sent those same ids, they are used directly. When it was sent Word's ids,
    the clause is found by its text instead: a paragraph whose text is part of
    the clause, or that contains the clause's opening words.
    """

    direct = [paragraph_id for paragraph_id in clause.paragraph_ids if paragraph_id in paragraphs]
    if direct:
        return direct
    clause_text = _fold(clause.text)
    if len(clause_text) < _MIN_LOCATE_CHARS:
        return []
    opening = clause_text[:120]
    return [paragraph_id for paragraph_id, text in folded.items() if len(text) >= _MIN_LOCATE_CHARS and (text in clause_text or opening in text)]


def _sentences(text: str) -> List[str]:
    return [sentence for sentence in re.split(r"(?<=[.;:])\s+", text) if sentence.strip()]


class PassageSearch:
    """A sentence search over the document's paragraphs, to find where a rule's subject is dealt with.

    A sentence scores for each word of the rule's title it holds, a little less
    for a word of the rule's tags, and a little for words of the instruction,
    never as much as one title word, so a sentence has to share the rule's
    subject to be offered at all. A word counts for more the fewer paragraphs
    use it: "invoice" says more than "services". A paragraph whose heading
    names the subject gets a bonus.

    A rule with a preferred position has an instruction that lists what to
    verify ("Verify Texas law and exclusive Denton County courts"), and often a
    heading that names no subject ("General"). Its instruction words count as tags.
    """

    TAG_WEIGHT = 0.6
    DETAIL_WEIGHT = 0.25
    MAX_DETAIL_HITS = 8

    def __init__(self, paragraphs: Dict[str, str]) -> None:
        self.paragraphs = [(paragraph_id, [_words(sentence) for sentence in _sentences(text)], _words(" ".join(text.split()[:_HEADING_WORDS]))) for paragraph_id, text in paragraphs.items()]
        document_frequency: Dict[str, int] = {}
        for _, sentences, _ in self.paragraphs:
            for word in set().union(*sentences) if sentences else ():
                document_frequency[word] = document_frequency.get(word, 0) + 1
        count = max(len(self.paragraphs), 1)
        self.rarity = {word: math.log(1 + count / frequency) for word, frequency in document_frequency.items()}

    def search(self, rule: RuleInfo, limit: int = MAX_SEARCH_HITS) -> List[str]:
        """The ids of the paragraphs that best match the rule, best first."""

        weights = {word: self.TAG_WEIGHT for word in _words(*(rule.tags or []))}
        if rule.preferred_position:
            weights.update({word: self.TAG_WEIGHT for word in _words(rule.instruction) - _INSTRUCTION_STOPWORDS})
        weights.update({word: 1.0 for word in _words(rule.title, rule.clause_heading)})
        topic = {word: weight * self.rarity[word] for word, weight in weights.items() if word in self.rarity}
        if not topic:
            return []
        detail = _rule_detail_words(rule) - set(topic)

        scored = []
        for order, (paragraph_id, sentences, heading) in enumerate(self.paragraphs):
            best = 0.0
            for words in sentences:
                hits = [topic[word] for word in words if word in topic]
                if hits:
                    best = max(best, sum(hits) + self.DETAIL_WEIGHT * min(len(detail & words), self.MAX_DETAIL_HITS))
            if best:
                if any(word in topic for word in heading):
                    best += _HEADING_BONUS
                scored.append((-best, order, paragraph_id))
        return [paragraph_id for _, _, paragraph_id in sorted(scored)[:limit]]


def search_passages(rule: RuleInfo, paragraphs: Dict[str, str], limit: int = MAX_SEARCH_HITS) -> List[str]:
    """The paragraphs whose sentences best match the rule's wording, best first."""

    return PassageSearch(paragraphs).search(rule, limit)


@dataclass
class RuleGuidance:
    """What the mapping tells the review, by rule group."""

    mappings: Dict[int, RuleMapping]
    # The "where_to_look" entry of each rule in the assessment prompt.
    hints: Dict[int, Dict[str, Any]]
    # The paragraphs each rule was pointed at.
    pointed: Dict[int, List[str]]
    warnings: List[str]
    # The clause each paragraph starts, by paragraph id, e.g. "9(b) Data Protection > Safeguards".
    labels: Dict[str, str] = field(default_factory=dict)

    @property
    def counts(self) -> Dict[str, int]:
        return {status: count for status, count in mapping_counts(list(self.mappings.values())).items() if count}

    def result_fields(self) -> Dict[int, Dict[str, Any]]:
        """The mapping fields of each rule's result."""

        fields = {}
        for index, mapping in self.mappings.items():
            fields[index] = {
                "mapping_status": mapping.status.value,
                "mapped_clauses": [match.clause.name for match in mapping.matches],
                "found_by": self.hints.get(index, {}).get("found_by"),
            }
        return fields

    def decision_warnings(self, groups: Sequence[RuleGroup], decisions: Dict[int, Decision]) -> List[str]:
        """Where the review and the mapping disagree: a sign the rule's title, or the headings, need a look."""

        elsewhere, unseen = [], []
        for group in groups:
            mapping = self.mappings.get(group.index)
            decision = decisions.get(group.index)
            if mapping is None or decision is None or mapping.status is not MappingStatus.MAPPED or decision.outcome is ReviewOutcome.ERROR:
                continue
            if decision.outcome is ReviewOutcome.NOT_FOUND:
                unseen.append(group.rule.label)
            elif decision.para_identifier and self.pointed.get(group.index) and decision.para_identifier not in self.pointed[group.index]:
                elsewhere.append(group.rule.label)

        warnings = []
        if unseen:
            warnings.append(f"{len(unseen)} rule(s) were reported not found although a clause with a matching heading was extracted: {', '.join(unseen)}")
        if elsewhere:
            warnings.append(f"{len(elsewhere)} rule(s) were anchored outside the clauses whose headings matched them: {', '.join(elsewhere)}")
        return warnings


def plan_rule_guidance(groups: Sequence[RuleGroup], extraction: ClauseExtractionOutput, paragraphs: Dict[str, str]) -> RuleGuidance:
    """Map every rule to its clauses by heading path and decide what the assessment is pointed at.

    A mapped rule is pointed at the paragraphs of its clauses. Any other rule
    is pointed at its near-miss clauses and then at what a search of the
    document's sentences finds; the assessment then confirms whether those
    passages address the rule before it is reported as not found.
    """

    clauses = clauses_from_extraction(extraction)
    mappings = map_rules(groups, clauses)
    warnings = extraction_warnings(clauses)

    folded = {paragraph_id: _fold(text) for paragraph_id, text in paragraphs.items()}
    located = {clause.unit_id: _locate(clause, paragraphs, folded) for clause in clauses}
    unlocated = [clause.label for clause in clauses if not located[clause.unit_id]]
    if unlocated:
        warnings.append(f"{len(unlocated)} of {len(clauses)} extracted clauses could not be matched to the document's paragraphs: {', '.join(unlocated[:10])}{' ...' if len(unlocated) > 10 else ''}")

    search = PassageSearch(paragraphs)
    hints: Dict[int, Dict[str, Any]] = {}
    pointed: Dict[int, List[str]] = {}
    for group, mapping in zip(groups, mappings):
        if mapping.status is MappingStatus.MAPPED:
            ids = list(_dedupe(paragraph_id for match in mapping.matches for paragraph_id in located[match.clause.unit_id]))[:MAX_POINTED_PARAGRAPHS]
            hint: Dict[str, Any] = {"found_by": FOUND_BY_HEADING, "clauses": [match.clause.name for match in mapping.matches][:MAX_POINTED_PARAGRAPHS], "paragraphs": ids}
            linked = [paragraph_id for paragraph_id in _dedupe(paragraph_id for unit_id in mapping.linked_unit_ids for paragraph_id in located.get(unit_id, [])) if paragraph_id not in ids]
            if linked:
                hint["referenced_paragraphs"] = linked[:MAX_POINTED_PARAGRAPHS]
                ids = ids + hint["referenced_paragraphs"]
        else:
            near = [paragraph_id for match in mapping.near_misses for paragraph_id in located[match.clause.unit_id]]
            ids = list(_dedupe([*near, *search.search(group.rule)]))[:MAX_POINTED_PARAGRAPHS]
            hint = {"found_by": FOUND_BY_SEARCH, "paragraphs": ids}
        hints[group.index] = hint
        pointed[group.index] = ids

    labels: Dict[str, str] = {}
    for clause in clauses:
        for paragraph_id in located[clause.unit_id][:1]:
            labels.setdefault(paragraph_id, clause.name)
    return RuleGuidance(mappings={group.index: mapping for group, mapping in zip(groups, mappings)}, hints=hints, pointed=pointed, warnings=warnings, labels=labels)
