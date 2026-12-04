"""Structured plan/report contracts between the model and the host (validated with Pydantic)."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


class PlanStep(BaseModel):
    action: str = Field(min_length=3, max_length=400)
    files: list[str] = Field(default_factory=list, max_length=20)
    rationale: str = Field(default="", max_length=600)
    expected_effect: str = Field(default="", max_length=600)


class Plan(BaseModel):
    understanding: str = Field(min_length=5, max_length=1200)
    risk_assessment: Literal["low", "medium", "high"]       # advisory only
    risk_reason: str = Field(default="", max_length=800)
    needs_human_review: bool = False                         # advisory only
    steps: list[PlanStep] = Field(min_length=1, max_length=12)


class ReviewPlan(BaseModel):
    what: str = Field(max_length=1200)
    why_risky: str = Field(max_length=1200)
    affected: list[str] = Field(default_factory=list, max_length=40)
    impact: str = Field(default="", max_length=1500)
    steps: list[str] = Field(default_factory=list, max_length=20)
    rollback: str = Field(default="", max_length=1000)


class FinalReport(BaseModel):
    outcome: Literal["completed", "blocked_for_review", "needs_clarification", "no_change", "failed"]
    summary: str = Field(min_length=3, max_length=3000)
    clarifying_question: Optional[str] = Field(default=None, max_length=600)
    review_plan: Optional[ReviewPlan] = None


_STR = {"type": "string"}
_STR_LIST = {"type": "array", "items": {"type": "string"}}

SUBMIT_PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "understanding": {"type": "string", "description": "The goal as you understood it, in 1-3 sentences."},
        "risk_assessment": {"type": "string", "enum": ["low", "medium", "high"],
                            "description": "Your advisory risk estimate. The host policy decides."},
        "risk_reason": _STR,
        "needs_human_review": {"type": "boolean"},
        "steps": {"type": "array", "items": {"type": "object", "properties": {
            "action": _STR, "files": _STR_LIST, "rationale": _STR, "expected_effect": _STR},
            "required": ["action"]}},
    },
    "required": ["understanding", "risk_assessment", "steps"],
}

FINISH_SCHEMA = {
    "type": "object",
    "properties": {
        "outcome": {"type": "string",
                    "enum": ["completed", "blocked_for_review", "needs_clarification", "no_change", "failed"]},
        "summary": {"type": "string", "description": "What you did or found. Do not claim changes were applied."},
        "clarifying_question": {"type": "string"},
        "review_plan": {"type": "object", "description": "Required when outcome is blocked_for_review.",
                        "properties": {"what": _STR, "why_risky": _STR, "affected": _STR_LIST, "impact": _STR,
                                       "steps": _STR_LIST, "rollback": _STR},
                        "required": ["what", "why_risky"]},
    },
    "required": ["outcome", "summary"],
}
