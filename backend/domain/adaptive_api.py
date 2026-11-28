from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction

from . import adaptive
from .adaptive_input import AdaptiveSessionInput, DecisionRequest, ReadingAndDecision
from .signal_input import LampReading

router = APIRouter(prefix="/adaptive", tags=["Adaptive sequential diagnosis"])


@router.post("/boards/{code}/sessions")
def start(code: str, spec: AdaptiveSessionInput, actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return adaptive.begin_session(conn, code, spec, actor["username"])


@router.get("/sessions/{session_id}")
def session(session_id: int, actor=Depends(allow("admin", "operator", "viewer"))):
    with transaction() as conn:
        return adaptive.session_view(conn, session_id)


@router.post("/sessions/{session_id}/readings")
def reading(session_id: int, spec: LampReading, actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return adaptive.add_reading(conn, session_id, spec, actor["username"])


@router.post("/sessions/{session_id}/decisions")
def decision(session_id: int, spec: DecisionRequest, actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return adaptive.request_decision(conn, session_id, spec, actor["username"])


@router.post("/sessions/{session_id}/reading-decision")
def reading_then_decision(session_id: int, spec: ReadingAndDecision,
                          actor=Depends(allow("admin", "operator"))):
    """同一事务：先落读数（补正先落定），再按最新读数版本给决定。"""
    with transaction() as conn:
        return adaptive.submit_reading_and_decide(
            conn, session_id, spec.reading, actor["username"])


@router.get("/sessions/{session_id}/decisions")
def decisions(session_id: int, actor=Depends(allow("admin", "operator", "viewer"))):
    """回溯该会话每次决定，以及每个决定当时使用的读数快照。"""
    with transaction() as conn:
        return adaptive.list_decisions(conn, session_id)


@router.post("/sessions/{session_id}/close")
def close(session_id: int, actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return adaptive.close_session(conn, session_id, actor["username"])
