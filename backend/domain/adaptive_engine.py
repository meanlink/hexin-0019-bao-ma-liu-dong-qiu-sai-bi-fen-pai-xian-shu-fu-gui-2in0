"""自适应序贯诊断的纯函数核心。

只用标准库，输入是已经从数据库取出的普通 dict/序列，便于在没有 PostgreSQL
的环境下做单元测试。领域层（adaptive.py）负责取参考样本与持久化，这里负责：

1. 把单个图案的一次读数离散成可与参考样本比对的“响应签名”；
2. 依据带标签的参考读数，逐图案估计 P(响应 | 故障) 似然（拉普拉斯平滑）；
3. 用现场已扫图案做贝叶斯后验更新；
4. 对未扫图案计算期望信息增益（后验的期望 KL 散度）选下一项；
5. 按置信阈值给出 diagnose / next_pattern / hand_off 决定。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

LABELS = ("normal", "contact_drift", "mapping_shift")
# 与 config 默认值呼应；引擎本身允许调用方覆盖。
DEFAULT_CONFIDENCE = 0.85
DEFAULT_MIN_GAIN = 0.02
_EPS = 1e-12


def response_signature(expected, first_mask, second_mask, settle_ms, current_ma, current_target):
    """把一次图案读数压成离散签名，作为似然表的键。

    参考样本和现场读数走完全相同的离散化，保证两者可直接比对。掩码差异按
    位计数，电流按目标 10%（至少 5mA）容差分桶，稳定时间按板子上限分桶。
    """
    first_err = first_mask ^ expected
    second_err = second_mask ^ expected
    current_tolerance = max(5, int(round(current_target * 0.1)))
    return (
        (expected & ~first_mask).bit_count(),       # 预期未亮
        (first_mask & ~expected).bit_count(),       # 意外点亮
        (first_mask ^ second_mask).bit_count(),     # 重复扫描翻转
        (first_err & second_err).bit_count(),       # 两次重复错位
        (first_err & 0x7F).bit_count(),             # 左排错误
        (first_err >> 7).bit_count(),               # 右排错误
        0 if settle_ms <= 18 else (1 if settle_ms <= 40 else 2),
        max(0, (abs(current_ma - current_target) - 1) // (current_tolerance + 1)),
    )


def _normalize(weights):
    total = sum(weights.values())
    if total <= 0:
        return {label: 1.0 / len(LABELS) for label in LABELS}
    return {label: weights[label] / total for label in LABELS}


def _kl(updated, baseline):
    return sum(p * math.log((p + _EPS) / (baseline[label] + _EPS)) for label, p in updated.items())


@dataclass(frozen=True)
class ReferenceModel:
    """逐图案、逐标签的响应签名计数，外加先验。"""

    priors: dict
    counts: dict      # counts[pattern][label][signature] -> n
    signature: str

    def likelihood(self, pattern, signature):
        """拉普拉斯平滑后的 P(signature | pattern, label)。"""
        table = self.counts.get(pattern, {})
        result = {}
        for label in LABELS:
            buckets = table.get(label, {})
            seen = sum(buckets.values())
            distinct = max(1, len(buckets))
            result[label] = (buckets.get(signature, 0) + 1.0) / (seen + distinct)
        return result


def build_reference_model(reference_rows, signature):
    """reference_rows 为 reference_trace 联表 lamp_pattern 后的字典序列。"""
    counts: dict = {}
    label_counts = {label: 0 for label in LABELS}
    for row in reference_rows:
        pattern = row["name"]
        label = row["label"]
        sig = response_signature(
            row["expected_mask"], row["first_mask"], row["second_mask"],
            row["settle_ms"], row["current_ma"], row["current_target_ma"],
        )
        pattern_table = counts.setdefault(pattern, {}).setdefault(label, {})
        pattern_table[sig] = pattern_table.get(sig, 0) + 1
        label_counts[label] += 1
    total = sum(label_counts.values()) or len(LABELS)
    priors = {label: (label_counts[label] + 1.0) / (total + len(LABELS)) for label in LABELS}
    return ReferenceModel(priors=priors, counts=counts, signature=signature)


def posterior_over(model, readings):
    """readings: [{pattern, signature, ...}]，按已扫图案连乘似然后归一。"""
    weights = dict(model.priors)
    for reading in readings:
        likelihood = model.likelihood(reading["pattern"], reading["signature"])
        for label in LABELS:
            weights[label] *= likelihood[label]
    return _normalize({label: weights[label] for label in LABELS})


def expected_gain(model, posterior, pattern):
    """在当前后验下，补扫 pattern 后后验熵的期望下降（即期望 KL）。"""
    # 收集该图案在参考库里出现过的签名及其边缘概率 P(sig)=Σ P(sig|label)P(label)。
    signatures = set()
    for label in LABELS:
        signatures.update(model.counts.get(pattern, {}).get(label, {}).keys())
    if not signatures:
        return 0.0
    gain = 0.0
    for sig in signatures:
        likelihood = model.likelihood(pattern, sig)
        marginal = sum(posterior[label] * likelihood[label] for label in LABELS)
        if marginal <= 0:
            continue
        updated = _normalize({
            label: posterior[label] * likelihood[label] for label in LABELS
        })
        gain += marginal * _kl(updated, posterior)
    return gain


def decide(model, readings, all_patterns, *, confidence=DEFAULT_CONFIDENCE, min_gain=DEFAULT_MIN_GAIN):
    """返回纯数据决定字典，不含任何持久化副作用。"""
    scanned = {reading["pattern"] for reading in readings}
    remaining = [pattern for pattern in all_patterns if pattern not in scanned]
    posterior = posterior_over(model, readings)
    # 并列时按标签名稳定取值，保证同输入永远得到同一个顶标签。
    top_label = sorted(LABELS, key=lambda label: (-posterior[label], label))[0]
    top_prob = posterior[top_label]

    gains = {
        pattern: round(expected_gain(model, posterior, pattern), 6) for pattern in remaining
    }

    # 把握够了：即使还有图案也直接给诊断建议。
    if top_prob >= confidence:
        return {
            "kind": "diagnose",
            "label": top_label,
            "next_pattern": None,
            "posterior": {k: round(v, 6) for k, v in posterior.items()},
            "expected_gain": gains,
        }

    # 还没扫完：推荐最能分开候选故障的下一项（信息增益最大；并列按图案名稳定排序）。
    if remaining:
        best = sorted(remaining, key=lambda pattern: (-gains[pattern], pattern))[0]
        # 再扫任何图案都几乎无法改变后验：继续排队扫测没有意义，提前交人工。
        if gains[best] < min_gain:
            return {
                "kind": "hand_off",
                "label": None,
                "next_pattern": None,
                "posterior": {k: round(v, 6) for k, v in posterior.items()},
                "expected_gain": gains,
            }
        return {
            "kind": "next_pattern",
            "label": None,
            "next_pattern": best,
            "posterior": {k: round(v, 6) for k, v in posterior.items()},
            "expected_gain": gains,
        }

    # 扫完所有图案仍达不到置信度：交人工。
    return {
        "kind": "hand_off",
        "label": None,
        "next_pattern": None,
        "posterior": {k: round(v, 6) for k, v in posterior.items()},
        "expected_gain": gains,
    }
