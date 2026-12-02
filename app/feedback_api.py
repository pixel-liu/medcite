"""Feedback is visible to staff only after its owner explicitly submits one turn."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.feedback import FeedbackConflict, FeedbackStore
from app.rag_api import Conversation
from app.security import API_AUTH, get_request_context

router = APIRouter(tags=["用户反馈与审核"], dependencies=API_AUTH)


class SubmitFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=64)
    message_id: str = Field(min_length=1, max_length=64)
    category: Literal["incorrect", "unclear", "citation", "other"]
    notes: str = Field(default="", max_length=2000)
    consent: Literal[True]


class ResolveFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1)
    decision: Literal["supported", "needs_correction", "insufficient_evidence"]
    reply: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


def require_reviewer():
    if not get_request_context().roles & {"admin", "reviewer"}:
        raise HTTPException(status_code=403, detail="仅医学审核员和管理员可以处理用户反馈。")


def _get(store, feedback_id, reviewer=False):
    try:
        return store.get(feedback_id, reviewer=reviewer)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="反馈不存在。") from exc


@router.post("/api/feedback", status_code=201)
def submit_feedback(payload: SubmitFeedback, conversations: Conversation):
    try:
        return FeedbackStore(conversations).submit(payload.conversation_id, payload.message_id, payload.category, payload.notes)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="会话或回答不存在。") from exc
    except FeedbackConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/api/feedback")
def my_feedback(conversations: Conversation, page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100)):
    return FeedbackStore(conversations).list(page=page, page_size=page_size)


@router.get("/api/feedback/{feedback_id}")
def feedback_detail(feedback_id: str, conversations: Conversation):
    return _get(FeedbackStore(conversations), feedback_id)


@router.get("/api/review-feedback", dependencies=[Depends(require_reviewer)])
def review_queue(conversations: Conversation, status: Literal["", "pending", "resolved"] = "pending",
                 page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100)):
    return FeedbackStore(conversations).list(reviewer=True, status=status, page=page, page_size=page_size)


@router.get("/api/review-feedback/{feedback_id}", dependencies=[Depends(require_reviewer)])
def review_detail(feedback_id: str, conversations: Conversation):
    return _get(FeedbackStore(conversations), feedback_id, True)


@router.post("/api/review-feedback/{feedback_id}/resolve", dependencies=[Depends(require_reviewer)])
def resolve_feedback(feedback_id: str, payload: ResolveFeedback, conversations: Conversation):
    context = get_request_context()
    try:
        return FeedbackStore(conversations).resolve(feedback_id, **payload.model_dump(), reviewer_id=context.actor_id,
                                                    reviewer_name=context.display_name or context.username or context.actor_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="反馈不存在。") from exc
    except FeedbackConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
