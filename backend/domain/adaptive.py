"""自适应序贯诊断的领域层：参考样本、读数补正、幂等决定与会话状态。

关键约定（对应需求）：
- 补正读数和领下一步是两个动作，可以在同一次请求里一起提交，也可以分开。
- 同版读数只给一个决定：adaptive_decision 对 (session_id, reading_revision) 唯一，
  重试直接返回既有决定，不重新选择、不改原答复。
- 补正会提升 reading_revision，使旧决定停留在旧版本上（过期），新决定按新读数判。
- 每个决定都快照当时使用的读数与后验，可经接口回溯每次决定用过哪些读数。
"""

from hashlib import sha256
import json

from psycopg.types.json import Jsonb

from core.config import ADAPTIVE_CONFIDENCE, ADAPTIVE_MIN_GAIN
from core.errors import DomainError

from . import adaptive_engine as engine
from .adaptive_input import DecisionRequest
from .boards import load_board
from .patterns import test_patterns
from .reference_pack import LABELS
from .sweep_rules import checked_meter, sweep_applicable


def _reference_rows(conn):
    return conn.execute(
        """
        SELECT r.specimen,r.scan_group,r.label,p.name,p.expected_mask,p.current_target_ma,
               r.first_mask,r.second_mask,r.settle_ms,r.current_ma
        FROM reference_trace AS r JOIN lamp_pattern AS p ON p.name=r.pattern_name
        ORDER BY r.specimen, p.name
        """
    ).fetchall()


def _reference_model(conn):
    rows = _reference_rows(conn)
    labels = {row["label"] for row in rows}
    if labels != set(LABELS):
        raise DomainError(409, "reference pack must cover every fault label")
    signature = sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
    return engine.build_reference_model(rows, signature), signature


def _get_session(conn, session_id, *, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    row = conn.execute("SELECT * FROM adaptive_session WHERE id=%s" + suffix, (session_id,)).fetchone()
    if row is None:
        raise DomainError(404, "unknown adaptive diagnosis session")
    return row


def _readings(conn, session_id):
    rows = conn.execute(
        """
        SELECT a.pattern_name,p.expected_mask,p.current_target_ma,a.first_mask,a.second_mask,
               a.settle_ms,a.current_ma,a.corrected_count
        FROM adaptive_reading AS a JOIN lamp_pattern AS p ON p.name=a.pattern_name
        WHERE a.session_id=%s ORDER BY a.pattern_name
        """,
        (session_id,),
    ).fetchall()
    result = []
    for row in rows:
        result.append({
            "pattern": row["pattern_name"],
            "signature": engine.response_signature(
                row["expected_mask"], row["first_mask"], row["second_mask"],
                row["settle_ms"], row["current_ma"], row["current_target_ma"],
            ),
        })
    return result, rows


def _readings_snapshot(rows):
    return [
        {
            "pattern": row["pattern_name"],
            "first_mask": row["first_mask"],
            "second_mask": row["second_mask"],
            "settle_ms": row["settle_ms"],
            "current_ma": row["current_ma"],
            "corrected_count": row["corrected_count"],
        }
        for row in rows
    ]


def begin_session(conn, board_code, spec, operator):
    board = load_board(conn, board_code, lock=True)
    if board["harness_revision"] != spec.harness_revision:
        raise DomainError(409, "submitted harness revision is no longer installed")
    checked_meter(conn, spec.meter_code)
    sweep_applicable(board, "diagnosis")
    _, signature = _reference_model(conn)
    row = conn.execute(
        """
        INSERT INTO adaptive_session(board_code,harness_revision,meter_code,operator_name,reference_sha256)
        VALUES (%s,%s,%s,%s,%s) RETURNING *
        """,
        (board_code, spec.harness_revision, spec.meter_code, operator, signature),
    ).fetchone()
    return session_view(conn, row["id"])


def add_reading(conn, session_id, reading, operator):
    session = _get_session(conn, session_id, lock=True)
    if session["operator_name"] != operator:
        raise DomainError(403, "only the designated meter operator can feed this session")
    if session["status"] in {"decided", "handed_off", "closed"}:
        raise DomainError(409, "session is finalized; open a new session to scan again")
    if not conn.execute("SELECT 1 FROM lamp_pattern WHERE name=%s", (reading.pattern_name,)).fetchone():
        raise DomainError(409, "pattern does not belong to the lamp-test fixture")
    board = load_board(conn, session["board_code"])
    if board["harness_revision"] != session["harness_revision"]:
        raise DomainError(409, "board harness changed; this session is stale")

    conn.execute(
        """
        INSERT INTO adaptive_reading(session_id,pattern_name,first_mask,second_mask,settle_ms,current_ma)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (session_id,pattern_name) DO UPDATE SET
          first_mask=excluded.first_mask, second_mask=excluded.second_mask,
          settle_ms=excluded.settle_ms, current_ma=excluded.current_ma,
          corrected_count=adaptive_reading.corrected_count+1, updated_at=now()
        """,
        (session_id, reading.pattern_name, reading.first_mask, reading.second_mask,
         reading.settle_ms, reading.current_ma),
    )
    conn.execute(
        "UPDATE adaptive_session SET reading_revision=reading_revision+1 WHERE id=%s RETURNING *",
        (session_id,),
    )
    return session_view(conn, session_id)


def request_decision(conn, session_id, spec, operator):
    session = _get_session(conn, session_id, lock=True)
    if session["operator_name"] != operator:
        raise DomainError(403, "only the designated meter operator can request a decision")
    if session["status"] == "closed":
        raise DomainError(409, "session is closed")
    if spec.reading_revision != session["reading_revision"]:
        raise DomainError(409, "reading revision is stale; resubmit against the current readings")

    # 幂等：同版读数只给一个决定，重试不重新选择、不改原答复。
    existing = conn.execute(
        "SELECT * FROM adaptive_decision WHERE session_id=%s AND reading_revision=%s",
        (session_id, spec.reading_revision),
    ).fetchone()
    if existing:
        return _decision_view(conn, existing)

    readings, rows = _readings(conn, session_id)
    if not readings:
        raise DomainError(409, "record at least one pattern reading before requesting a decision")

    model, _ = _reference_model(conn)
    if model.signature != session["reference_sha256"]:
        raise DomainError(409, "reference pack changed after session start; open a new session")
    all_patterns = [row["name"] for row in test_patterns(conn)]
    outcome = engine.decide(
        model, readings, all_patterns,
        confidence=ADAPTIVE_CONFIDENCE, min_gain=ADAPTIVE_MIN_GAIN,
    )
    rationale = _rationale(outcome)
    stored = conn.execute(
        """
        INSERT INTO adaptive_decision
          (session_id,reading_revision,kind,next_pattern,label,posterior,expected_gain,readings_snapshot,rationale)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
        """,
        (
            session_id, spec.reading_revision, outcome["kind"], outcome["next_pattern"],
            outcome["label"], Jsonb(outcome["posterior"]), Jsonb(outcome["expected_gain"]),
            Jsonb(_readings_snapshot(rows)), rationale,
        ),
    ).fetchone()

    if outcome["kind"] == "diagnose":
        conn.execute(
            "UPDATE adaptive_session SET status='decided', decided_label=%s WHERE id=%s",
            (outcome["label"], session_id),
        )
    elif outcome["kind"] == "hand_off":
        conn.execute("UPDATE adaptive_session SET status='handed_off' WHERE id=%s", (session_id,))
    return _decision_view(conn, stored)


def _rationale(outcome):
    posterior = outcome["posterior"]
    ordered = ", ".join(f"{name}={posterior[name]:.3f}" for name in LABELS)
    if outcome["kind"] == "diagnose":
        return f"posterior {ordered}; top label reached confidence threshold"
    if outcome["kind"] == "hand_off":
        return f"posterior {ordered}; remaining patterns cannot separate the candidate faults"
    gains = outcome["expected_gain"]
    gain = gains.get(outcome["next_pattern"], 0.0)
    return f"posterior {ordered}; {outcome['next_pattern']} has the largest expected gain {gain:.4f} nats"


def session_view(conn, session_id):
    session = _get_session(conn, session_id)
    readings, rows = _readings(conn, session_id)
    decisions = conn.execute(
        "SELECT id FROM adaptive_decision WHERE session_id=%s ORDER BY id", (session_id,)
    ).fetchall()
    return {
        **session,
        "readings": _readings_snapshot(rows),
        "decision_ids": [row["id"] for row in decisions],
    }


def _decision_view(conn, decision):
    session = _get_session(conn, decision["session_id"])
    return {
        **decision,
        "session_status": session["status"],
        "board_code": session["board_code"],
        "reference_sha256": session["reference_sha256"],
    }


def list_decisions(conn, session_id):
    _get_session(conn, session_id)
    rows = conn.execute(
        "SELECT * FROM adaptive_decision WHERE session_id=%s ORDER BY id", (session_id,)
    ).fetchall()
    return [_decision_view(conn, row) for row in rows]


def submit_reading_and_decide(conn, session_id, reading, operator):
    """补正读数与领下一步在同一事务内完成：读数先落定，再按最新版本决定。"""
    add_reading(conn, session_id, reading, operator)
    session = _get_session(conn, session_id)
    return request_decision(conn, session_id, DecisionRequest(
        reading_revision=session["reading_revision"]), operator)


def close_session(conn, session_id, operator):
    session = _get_session(conn, session_id, lock=True)
    if session["operator_name"] != operator:
        raise DomainError(403, "only the designated meter operator can close this session")
    if session["status"] == "closed":
        return session_view(conn, session_id)
    conn.execute(
        "UPDATE adaptive_session SET status='closed', closed_at=now() WHERE id=%s", (session_id,)
    )
    return session_view(conn, session_id)
