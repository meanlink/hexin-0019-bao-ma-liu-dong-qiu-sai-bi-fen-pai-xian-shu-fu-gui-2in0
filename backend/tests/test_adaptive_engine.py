"""adaptive_engine 的纯函数测试，不依赖 PostgreSQL。

用 demo_reference 的造数规则在内存里生成带标签参考读数，验证序贯诊断的
核心行为：后验随证据收敛、信息增益选下一图案、置信诊断、扫完交人工，
以及同一批读数重复决定结果完全一致（同版只给一个决定的引擎层保证）。
"""

import os
import sys
from random import Random

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from domain import adaptive_engine as engine  # noqa: E402
from domain.demo_bench import PATTERNS  # noqa: E402
from domain.demo_reference import make_specimen  # noqa: E402
from domain.reference_pack import LABELS  # noqa: E402


def _reference_rows():
    rng = Random(18031)
    rows = []
    for group in range(1, 13):
        for label in LABELS:
            for trial in range(3):
                for specimen, g, lab, name, first, second, settle, current in make_specimen(
                    group, label, trial, rng
                ):
                    expected = next(mask for pat, mask, _target in PATTERNS if pat == name)
                    target = next(t for pat, _m, t in PATTERNS if pat == name)
                    rows.append({
                        "specimen": specimen, "scan_group": g, "label": lab, "name": name,
                        "expected_mask": expected, "current_target_ma": target,
                        "first_mask": first, "second_mask": second,
                        "settle_ms": settle, "current_ma": current,
                    })
    return rows


def _model():
    return engine.build_reference_model(_reference_rows(), "test-signature")


def _pattern_index():
    return {name: (mask, target) for name, mask, target in PATTERNS}


def _reading(name, label, rng):
    mask, target = _pattern_index()[name]
    # 复刻单图案造数：直接用 make_specimen 取该图案那一条。
    for specimen, g, lab, pat, first, second, settle, current in make_specimen(7, label, 0, rng):
        if pat == name:
            return {
                "pattern": name,
                "signature": engine.response_signature(mask, first, second, settle, current, target),
            }
    raise AssertionError("pattern not generated")


def test_priors_are_distribution_and_normalizes():
    model = _model()
    assert set(model.priors) == set(engine.LABELS)
    assert abs(sum(model.priors.values()) - 1.0) < 1e-9
    posterior = engine.posterior_over(model, [])
    assert abs(sum(posterior.values()) - 1.0) < 1e-9


def test_posterior_converges_to_true_label_with_more_evidence():
    model = _model()
    rng = Random(99)
    readings = [_reading(name, "mapping_shift", rng) for name, _m, _t in PATTERNS]
    posterior = engine.posterior_over(model, readings)
    assert max(posterior, key=posterior.get) == "mapping_shift"
    assert posterior["mapping_shift"] > posterior["contact_drift"]
    assert posterior["mapping_shift"] > posterior["normal"]


def test_first_decision_recommends_a_remaining_pattern():
    model = _model()
    rng = Random(5)
    readings = [_reading("blank", "normal", rng)]
    outcome = engine.decide(model, readings, [name for name, _m, _t in PATTERNS])
    assert outcome["kind"] == "next_pattern"
    assert outcome["next_pattern"] not in {"blank"}
    # 推荐项必须是剩余图案里信息增益最高的（并列按名称排序）。
    best = sorted(
        (p for p in outcome["expected_gain"]),
        key=lambda p: (-outcome["expected_gain"][p], p),
    )[0]
    assert outcome["next_pattern"] == best


def test_confident_evidence_yields_diagnosis():
    model = _model()
    rng = Random(123)
    readings = [_reading(name, "mapping_shift", rng) for name, _m, _t in PATTERNS]
    outcome = engine.decide(model, readings, [name for name, _m, _t in PATTERNS], confidence=0.5)
    assert outcome["kind"] == "diagnose"
    assert outcome["label"] == "mapping_shift"


def test_all_patterns_without_confidence_hands_off():
    model = _model()
    # 每个图案都给参考库从未出现的签名，平滑后各标签似然近似相等，
    # 后验停在均匀分布；扫完仍达不到置信度，只能交人工。
    bogus = (99, 99, 99, 99, 99, 99, 9, 99)
    readings = [{"pattern": name, "signature": bogus} for name, _m, _t in PATTERNS]
    outcome = engine.decide(
        model, readings, [name for name, _m, _t in PATTERNS], confidence=0.8
    )
    assert outcome["kind"] == "hand_off"
    assert outcome["next_pattern"] is None and outcome["label"] is None


def test_low_gain_early_handoff():
    model = _model()
    # 无证据后验接近均匀；把 min_gain 设得极高，任何图案都“不值得扫”，提前交人工。
    outcome = engine.decide(model, [], [name for name, _m, _t in PATTERNS], min_gain=1e9)
    assert outcome["kind"] == "hand_off"


def test_decision_is_deterministic_for_same_readings():
    model = _model()
    rng = Random(21)
    readings = [_reading("all-on", "contact_drift", rng)]
    patterns = [name for name, _m, _t in PATTERNS]
    first = engine.decide(model, readings, patterns)
    second = engine.decide(model, readings, patterns)
    assert first == second


def test_likelihood_never_zero_and_sums_are_finite():
    model = _model()
    bogus = (99, 99, 99, 99, 99, 99, 9, 99)
    likelihood = model.likelihood("blank", bogus)
    assert all(value > 0 for value in likelihood.values())
    posterior = engine.posterior_over(
        model, [{"pattern": "blank", "signature": bogus}]
    )
    assert all(0.0 <= p <= 1.0 for p in posterior.values())
    assert abs(sum(posterior.values()) - 1.0) < 1e-9
