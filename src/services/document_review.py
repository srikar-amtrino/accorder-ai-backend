import asyncio
import json
import os
import re
from io import BytesIO
from pathlib import Path
from typing import Any, Optional, Type, TypeVar, cast

import requests
import structlog
from fastapi import HTTPException, UploadFile
from pydantic import BaseModel

from src.core.container import get_bedrock_model
from src.schemas.document_review import (
    BoundaryResponse,
    DocumentProfile,
    GapAnalysisResponse,
    GeneratedRuleFields,
    GeneratedSegmentRules,
    GeneratedRuleSet,
    GeneratedRulesResponse,
    ParagraphIn,
    ParagraphsRequest,
    RuleEvaluationResponse,
    RuleRoutingResponse,
    SegmentAnnotation,
)
from src.services.clause_grouping import clauses_with_reference_context
from src.services.llm.base_model import BaseLLMModel

logger = structlog.get_logger(__name__)

CONCURRENCY = int(os.getenv("LLM_CONCURRENCY", "8"))
RETRIES = int(os.getenv("LLM_RETRIES", "2"))
MIN_SEGMENTS = int(os.getenv("MIN_SEGMENTS", "3"))
MAX_SEGMENT_CHARS = int(os.getenv("MAX_SEGMENT_CHARS", "12000"))
TAIL_MIN_PARAS = int(os.getenv("TAIL_MIN_PARAS", "5"))
BOUNDARY_WINDOW = int(os.getenv("BOUNDARY_WINDOW", "120"))
PROFILE_CHARS = int(os.getenv("PROFILE_CHARS", "4000"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "25"))
DOCX_EXTRACTION_URL = os.getenv("DOCX_EXTRACTION_URL", "http://172.24.80.1:8080/v1/extract/docx")
_PROMPT_DIR = Path(__file__).resolve().parent / "prompts" / "v1"
_DOCUMENT_REVIEW_PROMPT = (_PROMPT_DIR / "document_review.mustache").read_text(encoding="utf-8")
_SEGMENTATION_PROMPT = (_PROMPT_DIR / "segment_document.mustache").read_text(encoding="utf-8")
_RULE_GENERATION_PROMPT = (_PROMPT_DIR / "generate_rules.mustache").read_text(encoding="utf-8")
ResponseModel = TypeVar("ResponseModel", bound=BaseModel)


def _make_para(idx: int, text: str, *, style_level=None, num_level=None, label=None, bold: bool = False, in_table: bool = False) -> dict:
    return {
        "id": f"P{idx}",
        "text": text,
        "label": label,
        "in_table": in_table,
        "style_level": style_level,
        "num_level": num_level,
        "bold": bold,
        "caps": text.isupper(),
        "level": None,
    }


def parse_docx(data: bytes) -> list[dict]:
    from docx import Document
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(BytesIO(data))
    counters: dict = {}
    paras: list[dict] = []

    def numbering(p):
        pPr = p._p.pPr
        numPr = pPr.numPr if pPr is not None else None
        if numPr is None and p.style is not None:
            sPr = p.style.element.pPr
            numPr = sPr.numPr if sPr is not None else None
        if numPr is None or numPr.numId is None:
            return None
        return numPr.numId.val, (numPr.ilvl.val if numPr.ilvl is not None else 0)

    def add(p, in_table):
        text = p.text.strip()
        if not text:
            return
        style = (p.style.name if p.style is not None else "") or ""
        style_level = None
        if style.lower().startswith(("heading", "title")):
            m = re.search(r"(\d+)", style)
            style_level = int(m.group(1)) - 1 if m else 0
        num_level = label = None
        n = numbering(p)
        if n:
            num_id, ilvl = n
            c = counters.setdefault(num_id, [0] * 10)
            c[ilvl] += 1
            for i in range(ilvl + 1, 10):
                c[i] = 0
            label = ".".join(str(x) for x in c[: ilvl + 1])
            num_level = ilvl
        runs = [r for r in p.runs if r.text.strip()]
        style_bold = bool(p.style is not None and p.style.font.bold)
        bold = bool(runs) and all((r.bold if r.bold is not None else style_bold) for r in runs)
        paras.append(_make_para(len(paras) + 1, text, style_level=style_level, num_level=num_level, label=label, bold=bold, in_table=in_table))

    for child in doc.element.body.iterchildren():
        if child.tag == qn("w:p"):
            add(Paragraph(child, doc), False)
        elif child.tag == qn("w:tbl"):
            seen = set()
            for row in Table(child, doc).rows:
                for cell in row.cells:
                    if id(cell._tc) in seen:
                        continue
                    seen.add(id(cell._tc))
                    for p in cell.paragraphs:
                        add(p, True)
    return paras


def parse_pdf(data: bytes) -> list[dict]:
    try:
        import fitz  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise HTTPException(status_code=400, detail="PDF parsing requires PyMuPDF to be installed.") from exc

    paras: list[dict] = []
    with fitz.open(stream=data, filetype="pdf") as pdf:
        for page in pdf:
            for block in page.get_text("dict")["blocks"]:
                if block.get("type") != 0:
                    continue
                parts, bold = [], True
                for line in block["lines"]:
                    for span in line["spans"]:
                        if span["text"].strip() and not (span["flags"] & 16):
                            bold = False
                    parts.append("".join(s["text"] for s in line["spans"]))
                text = " ".join(parts).strip()
                if text:
                    paras.append(_make_para(len(paras) + 1, text, bold=bold))
    return paras


def parse_text(data: bytes) -> list[dict]:
    raw = data.decode("utf-8", errors="replace")
    chunks = [c.strip() for c in re.split(r"\n\s*\n", raw) if c.strip()]
    return [_make_para(i + 1, c) for i, c in enumerate(chunks)]


def parse_document(filename: str, data: bytes) -> list[dict]:
    ext = os.path.splitext(filename.lower())[1]
    if ext == ".docx":
        paras = parse_docx(data)
    elif ext == ".pdf":
        paras = parse_pdf(data)
    elif ext in (".txt", ".md"):
        paras = parse_text(data)
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported file type '{ext}'. Use docx, pdf, txt or md.")
    if not paras:
        raise HTTPException(status_code=422, detail="No extractable text found (scanned PDFs need OCR first).")
    return paras


def paras_from_json(items: list) -> tuple[list[dict], list[str], list[str]]:
    paras: list[dict] = []
    skipped: list[str] = []
    all_ids: list[str] = []
    seen: set[str] = set()
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            raise HTTPException(status_code=422, detail=f"textinformation[{i}] must be an object")
        pid = it.get("paraindetifier", it.get("paraidentifier"))
        text = it.get("text")
        if pid is None or not isinstance(text, str):
            raise HTTPException(status_code=422, detail=f'textinformation[{i}] needs "text" (string) and "paraindetifier"')
        pid = str(pid)
        if pid in seen:
            raise HTTPException(status_code=422, detail=f"Duplicate paraindetifier '{pid}'")
        seen.add(pid)
        all_ids.append(pid)
        text = text.strip()
        if not text:
            skipped.append(pid)
            continue
        p = _make_para(len(paras) + 1, text)
        p["id"] = pid
        paras.append(p)
    if not paras:
        raise HTTPException(status_code=422, detail="textinformation has no non-empty paragraphs")
    return paras, skipped, all_ids


def id_gaps(ids: list[str]) -> Optional[list[str]]:
    ms = [re.fullmatch(r"(\D*)(\d+)", i) for i in ids]
    if not ms or not all(ms) or len({m.group(1) for m in ms}) != 1:
        return None
    prefix, width = ms[0].group(1), len(ms[0].group(2))
    present = {int(m.group(2)) for m in ms}
    return [f"{prefix}{n:0{width}d}" for n in range(min(present), max(present) + 1) if n not in present]


_SMALL_WORDS = {"a", "an", "and", "of", "the", "for", "to", "in", "on", "or", "by", "with", "at", "from", "under", "per"}
_LEADIN_RE = re.compile(r"^\s*([^\s.:;][^.:;]{0,70}?)[.:]\s+\S")


def _leadin_heading(text: str) -> bool:
    m = _LEADIN_RE.match(text)
    if not m:
        return False
    words = m.group(1).split()
    if not 1 <= len(words) <= 8:
        return False
    return all(w[0].isupper() or w.lower() in _SMALL_WORDS or not w[0].isalpha() for w in words)


def _text_level(text: str) -> Optional[int]:
    m = re.match(r"^\s*(\d+(?:\.\d+)+|\d+[.)])\s+\S", text)
    if m:
        return m.group(1).rstrip(".)").count(".")
    if re.match(r"^\s*\(?[A-Z]{1,3}[.)]\s+\S", text):
        return 1
    if re.match(r"^\s*\(\s*[a-zA-Z0-9]{1,4}\s*\)\s+\S", text):
        return 4
    return None


def _heading_like(p: dict) -> bool:
    words = len(p["text"].split())
    return (
        not p["in_table"]
        and words <= 12
        and not p["text"].rstrip().endswith((".", ";", ","))
        and (p["bold"] or p["caps"])
    )


def assign_levels(paras: list[dict], leadin: bool = False) -> None:
    numbered_headings = any(p["style_level"] is not None and p["num_level"] is not None for p in paras)
    style_levels = [p["style_level"] for p in paras if p["style_level"] is not None]
    offset = 0 if numbered_headings else ((max(style_levels) + 1) if style_levels else 0)
    for p in paras:
        if p["in_table"]:
            continue
        if numbered_headings and p["num_level"] is not None:
            p["level"] = p["num_level"]
        elif p["style_level"] is not None:
            p["level"] = p["style_level"]
        elif p["num_level"] is not None:
            p["level"] = p["num_level"] + offset
        else:
            tl = _text_level(p["text"])
            p["level"] = tl + offset if tl is not None else None
    if leadin and sum(1 for p in paras if p["level"] is not None) < MIN_SEGMENTS:
        for p in paras:
            if p["level"] is None and not p["in_table"] and _leadin_heading(p["text"]):
                p["level"] = 0
    if not any(p["level"] is not None for p in paras):
        for p in paras:
            if _heading_like(p):
                p["level"] = 0


def choose_boundary_level(paras: list[dict]) -> Optional[int]:
    levels = sorted({p["level"] for p in paras if p["level"] is not None})
    for L in levels:
        if sum(1 for p in paras if p["level"] is not None and p["level"] <= L) >= MIN_SEGMENTS:
            return L
    return levels[-1] if levels else None


def structural_segments(paras: list[dict]) -> list[list[str]]:
    L = choose_boundary_level(paras)
    groups: list[list[str]] = []
    for p in paras:
        starts = L is not None and p["level"] is not None and p["level"] <= L
        if starts or not groups:
            groups.append([])
        groups[-1].append(p["id"])
    return groups


async def ask(
    response_model: Type[ResponseModel],
    context: dict[str, Any],
    session_id: str,
    sem: asyncio.Semaphore,
    prompt: str = _DOCUMENT_REVIEW_PROMPT,
) -> ResponseModel:
    async with sem:
        for attempt in range(RETRIES + 1):
            try:
                llm_model: BaseLLMModel = get_bedrock_model()
                response = await llm_model.generate(
                    prompt=prompt,
                    context=context,
                    response_model=response_model,
                    session_id=session_id,
                )
                return cast(ResponseModel, response)
            except Exception as exc:  # pragma: no cover - purely network/LLM failure
                logger.warning("document review LLM call failed", attempt=attempt + 1, error=str(exc), session_id=session_id)
                if attempt == RETRIES:
                    raise
                await asyncio.sleep(1.5 * (attempt + 1))


async def llm_starts(region: list[dict], sem: asyncio.Semaphore, session_id: str) -> set[str]:
    starts: set[str] = set()
    for i in range(0, len(region), BOUNDARY_WINDOW):
        window = region[i : i + BOUNDARY_WINDOW]
        listing = "\n".join(f"[{p['id']}] {p['text'][:300]}" for p in window)
        out = await ask(
            BoundaryResponse,
            {"paragraphs": listing},
            session_id,
            sem,
            prompt=_SEGMENTATION_PROMPT,
        )
        valid = {p["id"] for p in window}
        starts |= {x for x in out.starts if x in valid}
    return starts


async def llm_split(region: list[dict], sem: asyncio.Semaphore, session_id: str) -> list[list[str]]:
    starts = await llm_starts(region, sem, session_id)
    starts.add(region[0]["id"])
    groups: list[list[str]] = []
    for p in region:
        if p["id"] in starts or not groups:
            groups.append([])
        groups[-1].append(p["id"])
    return groups


async def split_tail(g: list[str], by_id: dict, sem: asyncio.Semaphore, session_id: str) -> list[list[str]]:
    lv = [n for n, i in enumerate(g) if by_id[i]["level"] is not None]
    if not lv:
        return [g]
    k = lv[-1]
    tail = g[k + 1 :]
    if len(tail) < TAIL_MIN_PARAS:
        return [g]
    starts = await llm_starts([by_id[g[k]]] + [by_id[i] for i in tail], sem, session_id)
    out = [g[: k + 1]]
    for pid in tail:
        if pid in starts:
            out.append([pid])
        else:
            out[-1].append(pid)
    return out


def sub_split(g: list[str], by_id: dict) -> Optional[list[list[str]]]:
    first = by_id[g[0]]["level"]
    deeper = [by_id[i]["level"] for i in g[1:] if by_id[i]["level"] is not None and (first is None or by_id[i]["level"] > first)]
    if not deeper:
        return None
    nxt = min(deeper)
    blocks: list[list[str]] = []
    cur: list[str] = []
    for pid in g:
        if by_id[pid]["level"] == nxt and cur:
            blocks.append(cur)
            cur = []
        cur.append(pid)
    blocks.append(cur)
    parts: list[list[str]] = []
    cur, cur_size = [], 0
    for b in blocks:
        size = sum(len(by_id[i]["text"]) for i in b)
        if cur and cur_size + size > MAX_SEGMENT_CHARS:
            parts.append(cur)
            cur, cur_size = [], 0
        cur += b
        cur_size += size
    parts.append(cur)
    return parts if len(parts) > 1 else None


async def build_segments(paras: list[dict], sem: asyncio.Semaphore, use_llm: bool, session_id: str, leadin: bool = False) -> list[dict]:
    assign_levels(paras, leadin=leadin)
    by_id = {p["id"]: p for p in paras}
    groups = structural_segments(paras)
    weak = len(groups) < MIN_SEGMENTS

    if use_llm and groups:
        groups[-1:] = await split_tail(groups[-1], by_id, sem, session_id)

    refined: list[tuple[list[str], Optional[dict]]] = []
    for g in groups:
        size = sum(len(by_id[i]["text"]) for i in g)
        parts = sub_split(g, by_id) if size > MAX_SEGMENT_CHARS and len(g) > 1 else None
        if parts:
            parent = by_id[g[0]]["text"][:120]
            refined.extend((part, {"clause": parent, "part": k, "parts": len(parts)}) for k, part in enumerate(parts, 1))
        elif use_llm and len(g) > 1 and (weak or size > MAX_SEGMENT_CHARS):
            refined.extend((x, None) for x in await llm_split([by_id[i] for i in g], sem, session_id))
        else:
            refined.append((g, None))

    segments = []
    for n, (g, meta) in enumerate(refined, 1):
        first = by_id[g[0]]
        seg = {
            "segment_id": f"S{n}",
            "label": first["label"],
            "heading": first["text"][:120],
            "paragraph_ids": g,
            "text": "\n".join(by_id[i]["text"] for i in g),
        }
        if meta:
            seg.update(meta)
        segments.append(seg)
    return segments


def completeness_check(paras: list[dict], segments: list[dict]) -> dict:
    all_ids = [p["id"] for p in paras]
    seg_ids = [i for s in segments for i in s["paragraph_ids"]]
    return {
        "ok": all_ids == seg_ids,
        "total_paragraphs": len(all_ids),
        "covered_paragraphs": len(set(seg_ids)),
        "orphaned": sorted(set(all_ids) - set(seg_ids)),
        "duplicated": sorted({i for i in seg_ids if seg_ids.count(i) > 1}),
        "oversized_segments": [s["segment_id"] for s in segments if len(s["text"]) > MAX_SEGMENT_CHARS],
    }


def _seg_name(seg: dict) -> str:
    name = seg.get("title") or seg["heading"]
    if seg.get("clause"):
        name += f" (part {seg['part']}/{seg['parts']} of clause: {seg['clause']})"
    return name


def _fmt_segment(seg: dict, by_id: dict) -> str:
    body = "\n".join(f"({i}) {by_id[i]['text']}" for i in seg["paragraph_ids"])
    return f"[{seg['segment_id']}] {_seg_name(seg)}\n{body}"


def _index(segs: list[dict]) -> str:
    return "\n".join(f"{s['segment_id']} | {_seg_name(s)} | {s.get('topic', '')} | {s.get('summary', '')}" for s in segs)


def _extra(perspective: Optional[str], instructions: Optional[str]) -> str:
    bits = []
    if perspective:
        bits.append(f"Review from the perspective of: {perspective}.")
    if instructions:
        bits.append(f"Additional instructions: {instructions}")
    return "\n".join(bits)


async def profile_document(paras: list[dict], segs: list[dict], sem: asyncio.Semaphore, session_id: str) -> DocumentProfile:
    head = "\n".join(p["text"] for p in paras)[:PROFILE_CHARS]
    outline = "\n".join(f"{s['segment_id']}: {s['heading']}" for s in segs)
    return await ask(
        DocumentProfile,
        {"profile_document": True, "document_start": head, "outline": outline},
        session_id,
        sem,
    )


async def annotate_segment(seg: dict, sem: asyncio.Semaphore, session_id: str) -> dict:
    annotation = await ask(SegmentAnnotation, {"annotate_segment": True, "section_text": seg["text"]}, session_id, sem)
    seg.update(annotation.model_dump())
    return seg


async def route_rule(rule: dict, segs: list[dict], sem: asyncio.Semaphore, session_id: str) -> list[str]:
    result = await ask(
        RuleRoutingResponse,
        {"route_rule": True, "rule": rule["rule"], "section_index": _index(segs)},
        session_id,
        sem,
    )
    valid = {s["segment_id"] for s in segs}
    return [segment_id for segment_id in result.segment_ids if segment_id in valid]


async def evaluate_rule(
    rule: dict,
    segs: list[dict],
    profile: DocumentProfile,
    by_id: dict,
    ctx: tuple[Optional[str], Optional[str]],
    sem: asyncio.Semaphore,
    session_id: str,
) -> dict:
    ids = await route_rule(rule, segs, sem, session_id)
    if not ids:
        return {**rule, "status": "not_found", "segments": [], "evidence_quotes": [], "explanation": "No section of the document addresses this rule."}
    chosen = [s for s in segs if s["segment_id"] in ids]
    context = [s for s in segs if s["is_context"] and s["segment_id"] not in ids]
    evaluation = await ask(
        RuleEvaluationResponse,
        {
            "evaluate_rule": True,
            "review_context": _extra(*ctx),
            "document_profile": profile.model_dump_json(),
            "rule": rule["rule"],
            "relevant_sections": "\n\n".join(_fmt_segment(s, by_id) for s in chosen),
            "background_sections": "\n\n".join(_fmt_segment(s, by_id) for s in context),
            "has_background_sections": bool(context),
        },
        session_id,
        sem,
    )
    return {**rule, **evaluation.model_dump(), "segments": ids}


async def generate_rules(
    seg: dict,
    profile: DocumentProfile,
    by_id: dict,
    ctx: tuple[Optional[str], Optional[str]],
    segs: list[dict],
    sem: asyncio.Semaphore,
    session_id: str,
) -> dict:
    context = [s for s in segs if s["is_context"] and s["segment_id"] != seg["segment_id"]]
    result = await ask(
        GeneratedRulesResponse,
        {
            "generate_rules": True,
            "review_context": _extra(*ctx),
            "document_profile": profile.model_dump_json(),
            "section": _fmt_segment(seg, by_id),
            "background_sections": "\n\n".join(_fmt_segment(s, by_id) for s in context),
            "has_background_sections": bool(context),
        },
        session_id,
        sem,
    )
    return {"segment_id": seg["segment_id"], "rules": [rule.model_dump() for rule in result.rules]}


async def generate_rule_for_segment(
    segment: dict,
    sem: asyncio.Semaphore,
    session_id: str,
) -> GeneratedSegmentRules:
    segment_context = {
        "segment_id": segment["segment_id"],
        "text": segment["text"],
        "references": segment.get("references", []),
        "connected_clauses": segment.get("connected_clauses", []),
    }
    response = await ask(
        GeneratedRuleSet,
        {
            "segment": json.dumps(
                segment_context,
                ensure_ascii=False,
            )
        },
        session_id,
        sem,
        prompt=_RULE_GENERATION_PROMPT,
    )
    heading = segment.get("heading") or segment.get("title") or ""
    return GeneratedSegmentRules(
        segment_id=segment["segment_id"],
        rules=[
            GeneratedRuleFields(rule_title=heading, **rule.model_dump())
            for rule in response.rules
        ],
        clause_type=segment.get("clause_type"),
        sub_type=segment.get("sub_type"),
        heading=segment.get("heading"),
    )


async def gap_analysis(
    profile: DocumentProfile,
    segs: list[dict],
    ctx: tuple[Optional[str], Optional[str]],
    sem: asyncio.Semaphore,
    session_id: str,
) -> list[dict]:
    result = await ask(
        GapAnalysisResponse,
        {
            "gap_analysis": True,
            "review_context": _extra(*ctx),
            "document_profile": profile.model_dump_json(),
            "section_index": _index(segs),
        },
        session_id,
        sem,
    )
    return [topic.model_dump() for topic in result.missing]


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def ground(item: dict, norm_paras: dict) -> dict:
    order = {pid: n for n, pid in enumerate(norm_paras)}
    quotes = item.pop("evidence_quotes", None) or []
    found, missing = set(), []
    for q in quotes:
        nq = _norm(str(q))
        hits = [pid for pid, t in norm_paras.items() if nq and nq in t]
        if hits:
            found.update(hits)
        else:
            missing.append(q)
    item["evidence_paragraph_ids"] = sorted(found, key=lambda x: order[x])
    item["ungrounded_quotes"] = missing
    item["grounded"] = bool(found) and not missing
    return item


async def generate_rules_for_segments(segments: list[dict], session_id: str) -> list[GeneratedSegmentRules]:
    sem = asyncio.Semaphore(CONCURRENCY)
    return list(
        await asyncio.gather(
            *(generate_rule_for_segment(segment, sem, session_id) for segment in segments)
        )
    )


async def generate_rules_for_docx(file: UploadFile, session_id: str) -> list[GeneratedSegmentRules]:
    filename = file.filename or ""
    if not filename.lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="Only .docx files are supported")

    content = await file.read()
    if len(content) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"File exceeds {MAX_UPLOAD_MB} MB")

    try:
        response = await asyncio.to_thread(
            requests.post,
            DOCX_EXTRACTION_URL,
            params={
                "ignore_word_numbering": "false",
                "include_steps": "false",
                "classify": "false",
                "steps": "titles,search",
                "search_backend": "tfidf",
            },
            files={
                "file": (
                    filename,
                    content,
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
            timeout=120,
        )
    except requests.Timeout as exc:
        logger.exception("DOCX extraction service request timed out")
        raise HTTPException(
            status_code=504,
            detail="Timed out waiting for the DOCX extraction service; check its availability and DOCX_EXTRACTION_URL",
        ) from exc
    except requests.ConnectionError as exc:
        logger.exception("Could not connect to DOCX extraction service")
        raise HTTPException(
            status_code=502,
            detail="Could not connect to the DOCX extraction service from the backend runtime; check DOCX_EXTRACTION_URL and network reachability",
        ) from exc
    except requests.RequestException as exc:
        logger.exception("DOCX extraction service request failed")
        raise HTTPException(
            status_code=502,
            detail=f"DOCX extraction request failed ({type(exc).__name__})",
        ) from exc

    if not response.ok:
        raise HTTPException(status_code=502, detail=f"DOCX extraction service returned HTTP {response.status_code}")
    try:
        extraction = response.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="DOCX extraction service returned invalid JSON") from exc

    clauses = extraction.get("clauses") if isinstance(extraction, dict) else None
    if not isinstance(clauses, list):
        raise HTTPException(status_code=502, detail='DOCX extraction response must contain a "clauses" array')

    clauses_to_generate: list[dict] = []
    seen_unit_ids: set[str] = set()
    for index, clause in enumerate(clauses):
        if not isinstance(clause, dict) or not isinstance(clause.get("unit_id"), str) or not isinstance(clause.get("text"), str):
            raise HTTPException(status_code=502, detail=f"DOCX extraction returned an invalid clause at index {index}")
        if clause["unit_id"] in seen_unit_ids:
            raise HTTPException(status_code=502, detail=f'DOCX extraction returned duplicate clause unit_id "{clause["unit_id"]}"')
        seen_unit_ids.add(clause["unit_id"])
        references = clause.get("references", [])
        if not isinstance(references, list) or any(not isinstance(reference, dict) for reference in references):
            raise HTTPException(status_code=502, detail=f'DOCX extraction returned invalid "references" for clause {clause["unit_id"]}')
        for field in ("clause_type", "sub_type"):
            value = clause.get(field)
            if value is not None and not isinstance(value, str):
                raise HTTPException(
                    status_code=502,
                    detail=f'DOCX extraction returned invalid "{field}" for clause {clause["unit_id"]}',
                )
        heading_path = clause.get("heading_path")
        if heading_path is not None and (
            not isinstance(heading_path, list) or any(not isinstance(heading, str) for heading in heading_path)
        ):
            raise HTTPException(
                status_code=502,
                detail=f'DOCX extraction returned invalid "heading_path" for clause {clause["unit_id"]}',
            )
        clauses_to_generate.append(clause)

    if not clauses_to_generate:
        raise HTTPException(status_code=422, detail="No clauses were extracted from the DOCX")
    segments = clauses_with_reference_context(clauses_to_generate)
    return await generate_rules_for_segments(segments, session_id)


async def run_segment(paras: list[dict], use_llm: bool, session_id: str, leadin: bool = False) -> dict:
    sem = asyncio.Semaphore(CONCURRENCY)
    segs = await build_segments(paras, sem, use_llm, session_id, leadin=leadin)
    return {"paragraphs": paras, "segments": segs, "completeness": completeness_check(paras, segs)}


async def run_review(
    paras: list[dict],
    rules: list[dict],
    perspective: Optional[str],
    instructions: Optional[str],
    check_gaps: bool,
    session_id: str,
    leadin: bool = False,
) -> dict:
    sem = asyncio.Semaphore(CONCURRENCY)
    ctx = (perspective, instructions)
    segs = await build_segments(paras, sem, use_llm=True, session_id=session_id, leadin=leadin)
    check = completeness_check(paras, segs)
    by_id = {p["id"]: p for p in paras}
    norm_paras = {p["id"]: _norm(p["text"]) for p in paras}

    segs_out, profile = await asyncio.gather(
        asyncio.gather(*(annotate_segment(s, sem, session_id) for s in segs)),
        profile_document(paras, segs, sem, session_id),
    )
    segs = list(segs_out)

    if rules:
        results = await asyncio.gather(*(evaluate_rule(r, segs, profile, by_id, ctx, sem, session_id) for r in rules))
        findings = [ground(r, norm_paras) for r in results]
        mode = "playbook"
    else:
        per_seg = await asyncio.gather(*(generate_rules(s, profile, by_id, ctx, segs, sem, session_id) for s in segs))
        findings = []
        for ps in per_seg:
            ps["rules"] = [ground(r, norm_paras) for r in ps["rules"]]
            findings.append(ps)
        mode = "generated"

    suggestions = await gap_analysis(profile, segs, ctx, sem, session_id) if check_gaps and not rules else []
    return {
        "mode": mode,
        "document_profile": profile,
        "completeness": check,
        "segments": segs,
        "findings": findings,
        "possible_missing_topics": suggestions,
    }


async def load(file: UploadFile) -> list[dict]:
    data = await file.read()
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"File exceeds {MAX_UPLOAD_MB} MB")
    return await asyncio.to_thread(parse_document, file.filename or "", data)


def normalize_playbook(data: Any) -> list[dict]:
    if not data:
        return []
    try:
        if isinstance(data, dict):
            data = data.get("rules", [])
        rules = []
        for i, r in enumerate(data, 1):
            if isinstance(r, str):
                rules.append({"id": f"R{i}", "rule": r})
            else:
                rules.append({"id": r.get("id", f"R{i}"), "rule": r["rule"], **({"name": r["name"]} if "name" in r else {})})
        return rules
    except (KeyError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail='playbook must be ["rule", ...] or [{"id","name","rule"}]')


def parse_playbook(raw: Optional[str]) -> list[dict]:
    if not raw:
        return []
    try:
        return normalize_playbook(json.loads(raw))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail='playbook must be JSON: ["rule", ...] or [{"id","name","rule"}]') from exc


def _rules_from_request(req: ParagraphsRequest) -> list[dict]:
    raw = [r if isinstance(r, str) else r.model_dump(exclude_none=True) for r in (req.playbook or [])]
    return normalize_playbook(raw)


def _items(items: list[ParagraphIn]) -> list[dict]:
    return [p.model_dump() for p in items]


def _paragraph_completeness(result: dict, skipped: list[str], all_ids: list[str]) -> dict:
    result["completeness"]["skipped_empty"] = skipped
    result["completeness"]["id_gaps"] = id_gaps(all_ids)
    return result
