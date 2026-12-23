from typing import Optional

from fastapi import APIRouter, Depends, File, Form, UploadFile

from src.core.auth import get_session_id
from src.schemas.document_review import (
    ParagraphsRequest,
    GeneratedSegmentRules,
    ReviewRequestResponse,
    SegmentParagraphsRequest,
    SegmentParagraphsResponse,
    SegmentRequestResponse,
)
from src.services.document_review import (
    _items,
    _paragraph_completeness,
    _rules_from_request,
    generate_rules_for_docx,
    generate_rules_for_segments,
    load,
    paras_from_json,
    parse_playbook,
    run_review,
    run_segment,
)

router = APIRouter(tags=["Generate Playbook"], prefix="/playbook/generate")


@router.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@router.post("/segment", response_model=SegmentRequestResponse)
async def segment_endpoint(
    file: UploadFile = File(...),
    use_llm: bool = Form(True),
    session_id: str = Depends(get_session_id),
) -> SegmentRequestResponse:
    paras = await load(file)
    return await run_segment(paras, use_llm, session_id)


@router.post("/review", response_model=ReviewRequestResponse)
async def review_endpoint(
    file: UploadFile = File(...),
    playbook: Optional[str] = Form(None),
    perspective: Optional[str] = Form(None),
    instructions: Optional[str] = Form(None),
    check_gaps: bool = Form(True),
    session_id: str = Depends(get_session_id),
) -> ReviewRequestResponse:
    rules = parse_playbook(playbook)
    paras = await load(file)
    return await run_review(paras, rules, perspective, instructions, check_gaps, session_id)


@router.post("/segment/paragraphs", response_model=SegmentParagraphsResponse)
async def segment_paragraphs_endpoint(req: SegmentParagraphsRequest, session_id: str = Depends(get_session_id)) -> SegmentParagraphsResponse:
    paras, _, _ = paras_from_json(_items(req.textinformation))
    result = await run_segment(paras, True, session_id, leadin=True)
    return SegmentParagraphsResponse(
        segments=[{"para_ids": segment["paragraph_ids"], "text": segment["text"]} for segment in result["segments"]]
    )


@router.post("/rules", response_model=list[GeneratedSegmentRules])
async def generate_rules_endpoint(file: UploadFile = File(...), session_id: str = Depends(get_session_id)) -> list[GeneratedSegmentRules]:
    return await generate_rules_for_docx(file, session_id)


@router.post("/rules/paragraphs", response_model=list[GeneratedSegmentRules])
async def generate_rules_from_paragraphs_endpoint(
    req: SegmentParagraphsRequest, session_id: str = Depends(get_session_id)
) -> list[GeneratedSegmentRules]:
    paras, _, _ = paras_from_json(_items(req.textinformation))
    result = await run_segment(paras, True, session_id, leadin=True)
    return await generate_rules_for_segments(result["segments"], session_id)


@router.post("/review/paragraphs", response_model=ReviewRequestResponse)
async def review_paragraphs_endpoint(req: ParagraphsRequest, session_id: str = Depends(get_session_id)) -> ReviewRequestResponse:
    rules = _rules_from_request(req)
    paras, skipped, all_ids = paras_from_json(_items(req.textinformation))
    result = await run_review(paras, rules, req.perspective, req.instructions, req.check_gaps, session_id, leadin=True)
    return _paragraph_completeness(result, skipped, all_ids)
