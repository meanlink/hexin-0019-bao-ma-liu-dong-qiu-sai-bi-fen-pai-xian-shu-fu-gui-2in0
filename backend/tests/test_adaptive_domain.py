"""adaptive 领域层的端到端测试，用内存假连接替代 PostgreSQL。

假连接复刻了领域层实际用到的表语义（adaptive_session/readings/decisions、
display_board、field_meter、lamp_pattern、reference_trace），包括
(session_id, reading_revision) 唯一决定与读数 UPSERT 自增，从而在没有数据库
的环境下验证：序贯推荐、同版幂等、补正后重判、组合提交以及决定可回溯。
"""

import os
import sys
from random import Random

from psycopg.types.json import Jsonb

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


def _plain(value):
    # 假连接里 Jsonb 只是包装；存储前还原成普通 Python 容器，便于断言。
    return value.obj if isinstance(value, Jsonb) else value

from domain import adaptive  # noqa: E402
from domain.adaptive_input import AdaptiveSessionInput, DecisionRequest  # noqa: E402
from domain.demo_bench import PATTERNS  # noqa: E402
from domain.demo_reference import make_specimen  # noqa: E402
from domain.reference_pack import LABELS  # noqa: E402
from domain.signal_input import LampReading  # noqa: E402
from core.errors import DomainError  # noqa: E402


class Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self):
        self.sessions = {}
        self.readings = {}
        self.decisions = {}
        self.session_seq = 0
        self.decision_seq = 0
        self.patterns = {name: {"name": name, "expected_mask": mask,
                                "current_target_ma": target} for name, mask, target in PATTERNS}
        self.board = {"code": "FOX-07", "harness_revision": 1,
                      "release_state": "check_due", "settle_limit_ms": 18}
        self.meter = {"code": "MTR-N7", "verified": True}
        rng = Random(18031)
        self.reference = []
        for group in range(1, 13):
            for label in LABELS:
                for trial in range(3):
                    for specimen, g, lab, name, first, second, settle, current in make_specimen(
                        group, label, trial, rng
                    ):
                        target = self.patterns[name]["current_target_ma"]
                        expected = self.patterns[name]["expected_mask"]
                        self.reference.append({
                            "specimen": specimen, "scan_group": g, "label": lab, "name": name,
                            "expected_mask": expected, "current_target_ma": target,
                            "first_mask": first, "second_mask": second,
                            "settle_ms": settle, "current_ma": current,
                        })

    def execute(self, sql, params=None):
        params = params or ()
        s = " ".join(sql.split())

        if "FROM reference_trace" in s:
            return Result(list(self.reference))
        if "FROM lamp_pattern" in s and "SELECT name,expected_mask" in s:
            return Result(sorted(self.patterns.values(), key=lambda r: r["name"]))
        if "FROM lamp_pattern WHERE name" in s:
            return Result([{"one": 1}] if params[0] in self.patterns else [])
        if "FROM display_board" in s:
            return Result([dict(self.board)])
        if "FROM field_meter" in s:
            return Result([dict(self.meter)] if self.meter["verified"] else [])

        if "INSERT INTO adaptive_session" in s:
            self.session_seq += 1
            sid = self.session_seq
            self.sessions[sid] = {
                "id": sid, "board_code": params[0], "harness_revision": params[1],
                "meter_code": params[2], "operator_name": params[3],
                "status": "collecting", "reading_revision": 0,
                "decided_label": None, "reference_sha256": params[4],
                "closed_at": None,
            }
            return Result([dict(self.sessions[sid])])

        if "FROM adaptive_session WHERE id" in s:
            row = self.sessions.get(params[0])
            return Result([dict(row)] if row else [])

        if "INSERT INTO adaptive_reading" in s:
            sid, name = params[0], params[1]
            key = (sid, name)
            if key in self.readings:
                old = self.readings[key]
                self.readings[key] = {**old, "first_mask": params[2], "second_mask": params[3],
                                      "settle_ms": params[4], "current_ma": params[5],
                                      "corrected_count": old["corrected_count"] + 1}
            else:
                self.readings[key] = {
                    "session_id": sid, "pattern_name": name, "first_mask": params[2],
                    "second_mask": params[3], "settle_ms": params[4], "current_ma": params[5],
                    "corrected_count": 0,
                }
            return Result([])

        if "UPDATE adaptive_session SET reading_revision=reading_revision+1" in s:
            sess = self.sessions[params[0]]
            sess["reading_revision"] += 1
            return Result([dict(sess)])

        if "FROM adaptive_reading AS a JOIN lamp_pattern" in s:
            sid = params[0]
            rows = []
            for key, r in sorted(self.readings.items()):
                if key[0] != sid:
                    continue
                p = self.patterns[r["pattern_name"]]
                rows.append({**r, "expected_mask": p["expected_mask"],
                             "current_target_ma": p["current_target_ma"]})
            return Result(rows)

        if "FROM adaptive_decision WHERE session_id=%s AND reading_revision" in s:
            match = [d for d in self.decisions.values()
                     if d["session_id"] == params[0] and d["reading_revision"] == params[1]]
            return Result([dict(match[0])] if match else [])

        if "INSERT INTO adaptive_decision" in s:
            # 复刻 UNIQUE(session_id, reading_revision)。
            for d in self.decisions.values():
                if d["session_id"] == params[0] and d["reading_revision"] == params[1]:
                    raise RuntimeError("duplicate decision for the same reading revision")
            self.decision_seq += 1
            did = self.decision_seq
            record = {
                "id": did, "session_id": params[0], "reading_revision": params[1],
                "kind": params[2], "next_pattern": params[3], "label": params[4],
                "posterior": _plain(params[5]), "expected_gain": _plain(params[6]),
                "readings_snapshot": _plain(params[7]), "rationale": params[8],
            }
            self.decisions[did] = record
            return Result([dict(record)])

        if "UPDATE adaptive_session SET status='decided'" in s:
            sess = self.sessions[params[1]]
            sess["status"] = "decided"
            sess["decided_label"] = params[0]
            return Result([])
        if "UPDATE adaptive_session SET status='handed_off'" in s:
            self.sessions[params[0]]["status"] = "handed_off"
            return Result([])
        if "UPDATE adaptive_session SET status='closed'" in s:
            sess = self.sessions[params[0]]
            sess["status"] = "closed"
            return Result([])

        if "SELECT id FROM adaptive_decision" in s:
            rows = [{"id": d["id"]} for d in self.decisions.values()
                    if d["session_id"] == params[0]]
            return Result(sorted(rows, key=lambda r: r["id"]))
        if "SELECT * FROM adaptive_decision" in s:
            rows = [dict(d) for d in self.decisions.values() if d["session_id"] == params[0]]
            return Result(sorted(rows, key=lambda r: r["id"]))

        raise AssertionError(f"unhandled SQL: {s}")


def _reading_for(name, label):
    mask, target = next((m, t) for n, m, t in PATTERNS if n == name)
    for _specimen, _g, _lab, pat, first, second, settle, current in make_specimen(7, label, 0, Random(7)):
        if pat == name:
            return LampReading(pattern_name=name, first_mask=first, second_mask=second,
                               settle_ms=settle, current_ma=current)
    raise AssertionError(name)


def _start():
    conn = FakeConn()
    spec = AdaptiveSessionInput(harness_revision=1, meter_code="MTR-N7")
    view = adaptive.begin_session(conn, 1, spec, "operator")
    return conn, view["id"]


def test_full_sequential_flow_reaches_diagnosis_and_is_idempotent():
    conn, sid = _start()
    seen_kinds = []
    decision_ids = []
    for name, _m, _t in PATTERNS:
        adaptive.add_reading(conn, sid, _reading_for(name, "mapping_shift"), "operator")
        revision = conn.sessions[sid]["reading_revision"]
        outcome = adaptive.request_decision(conn, sid, DecisionRequest(reading_revision=revision), "operator")
        # 立刻用同版重试：必须返回同一个决定，不新增记录。
        retry = adaptive.request_decision(conn, sid, DecisionRequest(reading_revision=revision), "operator")
        assert retry["id"] == outcome["id"]
        seen_kinds.append(outcome["kind"])
        decision_ids.append(outcome["id"])
        if outcome["kind"] == "diagnose":
            break
    assert "next_pattern" in seen_kinds  # 中途确实靠信息增益领过下一步
    assert seen_kinds[-1] == "diagnose"
    assert conn.sessions[sid]["status"] == "decided"
    assert conn.sessions[sid]["decided_label"] == "mapping_shift"
    # 每个版本仅一个决定，且决定号与“提交次数”一致（重试不产生新决定）。
    assert len(set(decision_ids)) == len(decision_ids)
    assert len(conn.decisions) == len(decision_ids)


def test_stale_revision_rejected():
    conn, sid = _start()
    adaptive.add_reading(conn, sid, _reading_for("blank", "normal"), "operator")
    try:
        adaptive.request_decision(conn, sid, DecisionRequest(reading_revision=0), "operator")
    except DomainError as exc:
        assert exc.status == 409 and "stale" in exc.detail
    else:
        raise AssertionError("stale revision must be rejected")


def test_correction_increments_revision_and_rejudges_on_new_reading():
    conn, sid = _start()
    first = _reading_for("blank", "normal")
    adaptive.add_reading(conn, sid, first, "operator")
    d1 = adaptive.request_decision(
        conn, sid, DecisionRequest(reading_revision=conn.sessions[sid]["reading_revision"]), "operator")
    assert d1["reading_revision"] == 1
    # 同图案补正：读数修订计数 +1，版本推进，产生新决定。
    corrected = _reading_for("blank", "mapping_shift")
    adaptive.add_reading(conn, sid, corrected, "operator")
    key = (sid, "blank")
    assert conn.readings[key]["corrected_count"] == 1
    assert conn.sessions[sid]["reading_revision"] == 2
    d2 = adaptive.request_decision(
        conn, sid, DecisionRequest(reading_revision=2), "operator")
    assert d2["id"] != d1["id"] and d2["reading_revision"] == 2
    # 旧决定仍可回溯，且快照保留的是当时那一版读数。
    history = adaptive.list_decisions(conn, sid)
    assert [d["id"] for d in history] == [d1["id"], d2["id"]]
    assert history[0]["readings_snapshot"][0]["first_mask"] == first.first_mask
    assert history[1]["readings_snapshot"][0]["first_mask"] == corrected.first_mask


def test_combined_submit_lands_reading_before_decision():
    conn, sid = _start()
    outcome = adaptive.submit_reading_and_decide(
        conn, sid, _reading_for("all-on", "mapping_shift"), "operator")
    # 读数已落定（版本 1），决定基于该版本，且快照里能查到这次读数。
    assert outcome["reading_revision"] == 1
    assert outcome["readings_snapshot"][0]["pattern"] == "all-on"
    # 再补正同一图案走组合提交，应直接得到版本 2 的新决定。
    outcome2 = adaptive.submit_reading_and_decide(
        conn, sid, _reading_for("all-on", "contact_drift"), "operator")
    assert outcome2["reading_revision"] == 2 and outcome2["id"] != outcome["id"]


def test_other_operator_is_forbidden():
    conn, sid = _start()
    try:
        adaptive.add_reading(conn, sid, _reading_for("blank", "normal"), "someone-else")
    except DomainError as exc:
        assert exc.status == 403
    else:
        raise AssertionError("only the designated operator may feed the session")


def test_hand_off_when_all_patterns_remain_ambiguous(monkeypatch):
    import domain.adaptive as adaptive_module

    # 把置信阈值抬到几乎不可达，所有图案扫完仍不达标，只能交人工。
    monkeypatch.setattr(adaptive_module, "ADAPTIVE_CONFIDENCE", 0.999999)
    monkeypatch.setattr(adaptive_module, "ADAPTIVE_MIN_GAIN", 0.0)
    conn, sid = _start()
    for name, _m, _t in PATTERNS:
        adaptive.add_reading(conn, sid, _reading_for(name, "normal"), "operator")
    outcome = adaptive.request_decision(
        conn, sid,
        DecisionRequest(reading_revision=conn.sessions[sid]["reading_revision"]),
        "operator")
    assert outcome["kind"] == "hand_off"
    assert outcome["label"] is None and outcome["next_pattern"] is None
    assert conn.sessions[sid]["status"] == "handed_off"
    # 交人工后不再接受新读数。
    try:
        adaptive.add_reading(conn, sid, _reading_for("blank", "normal"), "operator")
    except DomainError as exc:
        assert exc.status == 409
    else:
        raise AssertionError("handed-off session must reject further readings")


def test_decisions_record_every_reading_used():
    conn, sid = _start()
    kinds = []
    for name, _m, _t in PATTERNS:
        if conn.sessions[sid]["status"] != "collecting":
            break
        adaptive.add_reading(conn, sid, _reading_for(name, "normal"), "operator")
        decision = adaptive.request_decision(
            conn, sid,
            DecisionRequest(reading_revision=conn.sessions[sid]["reading_revision"]),
            "operator")
        kinds.append(decision["kind"])
    # 至少经历过若干次“领下一步”，之后才允许在把握够时定档。
    assert kinds[0] == "next_pattern"
    assert kinds.count("next_pattern") >= 1
    history = adaptive.list_decisions(conn, sid)
    # 第 k 个决定的快照应恰好包含截至当时已扫的 k 项读数。
    for index, decision in enumerate(history, start=1):
        assert len(decision["readings_snapshot"]) == index
        assert set(decision["posterior"]) == set(LABELS)
