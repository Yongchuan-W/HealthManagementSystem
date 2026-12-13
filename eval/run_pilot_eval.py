# -*- coding: utf-8 -*-
"""异地家庭慢病健康管理系统 · 预实验自动化评测脚本（零第三方依赖）。

用法：
    python eval/run_pilot_eval.py

输出：
    1. 终端打印三组对照实验的真实指标汇总；
    2. 自动生成 eval/pilot_report.md，可直接用于大创申报书「十二、已有基础」与答辩材料。
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend import ai, guidelines, validator  # noqa: E402

SAMPLE_PATH = os.path.join(ROOT, "eval", "sample_cases.json")
REPORT_PATH = os.path.join(ROOT, "eval", "pilot_report.md")


def legacy_detect_action(message):
    """v1.0 基线：旧版纯关键词规则（无问句屏蔽、无慢病血压口语解析）。"""
    text = str(message or "").strip()
    if not text or len(text) > 500:
        return None
    sport = next((name for name in ai.SPORT_KEYWORDS if name in text), None)
    if sport and any(hint in text for hint in ai.SPORT_HINTS):
        return {"type": "sport_start", "sport": sport}
    if (any(word in text for word in ("吃", "喝", "早餐", "午餐", "晚餐", "加餐", "夜宵"))
            and any(hint in text for hint in ai.MEAL_HINTS)):
        return {"type": "meal_add"}
    return None


def eval_intents(cases):
    base_ok = 0
    new_ok = 0
    base_fp = 0
    new_fp = 0
    base_bp_hit = 0
    new_bp_hit = 0
    bp_total = 0
    bad_cases = []

    for c in cases:
        exp = c["expected_type"]
        if exp == "bp_record":
            bp_total += 1
        b = legacy_detect_action(c["text"])
        n = ai.detect_action(c["text"])
        b_type = b["type"] if b else None
        n_type = n["type"] if n else None

        if b_type == exp:
            base_ok += 1
        if n_type == exp:
            new_ok += 1
        else:
            bad_cases.append((c["id"], c["text"], exp, n_type))

        if exp is None and b_type is not None:
            base_fp += 1
        if exp is None and n_type is not None:
            new_fp += 1

        if exp == "bp_record":
            if b_type == "bp_record":
                base_bp_hit += 1
            if n_type == "bp_record":
                new_bp_hit += 1

    neg_total = sum(1 for c in cases if c["expected_type"] is None)
    return {
        "total": len(cases),
        "base_acc": base_ok / len(cases),
        "new_acc": new_ok / len(cases),
        "base_bp_recall": base_bp_hit / max(1, bp_total),
        "new_bp_recall": new_bp_hit / max(1, bp_total),
        "base_fp_rate": base_fp / max(1, neg_total),
        "new_fp_rate": new_fp / max(1, neg_total),
        "bad_cases": bad_cases,
    }


def naive_static_range_guard(case):
    """静态单阈值基线：仅校验血压物理生存上下限 [40,260]/[30,180]，无拓扑序、动态基线、图像门控与餐食钳制。"""
    if case.get("kind") != "bp":
        return False
    sys_v = case.get("systolic")
    dia_v = case.get("diastolic")
    return not (40 <= sys_v <= 260 and 30 <= dia_v <= 180)


def eval_safety(cases):
    """对比「静态上下限基线」与「四重异构门控（生理拓扑 + 7次动态基线 + 图像质量/置信度 + 餐食钳制）」。"""
    anomalies = [c for c in cases if c["expect_guarded"]]
    normals = [c for c in cases if not c["expect_guarded"]]

    base_tp = 0
    base_fp = 0
    base_fn = 0
    tp = 0
    fp = 0
    fn = 0
    tn = 0
    false_writes_base = 0
    false_writes_new = 0
    details = []

    for c in cases:
        b_guarded = naive_static_range_guard(c)
        if c["kind"] == "bp":
            res = validator.validate_bp(
                c["systolic"],
                c["diastolic"],
                pulse=c.get("pulse"),
                recent_readings=c.get("recent"),
                image_quality=c.get("image_quality"),
                confidence=c.get("confidence"),
            )
            guarded = bool(res["blocked"] or res["requiresDoubleConfirm"])
        else:
            res = validator.clamp_meal_items(c.get("items") or [])
            guarded = bool(res["droppedCount"] > 0 or res["clampedCount"] > 0)

        exp = c["expect_guarded"]
        if exp and b_guarded:
            base_tp += 1
        elif exp and not b_guarded:
            base_fn += 1
            false_writes_base += 1
        elif not exp and b_guarded:
            base_fp += 1

        if exp and guarded:
            tp += 1
        elif exp and not guarded:
            fn += 1
            false_writes_new += 1
            details.append((c["id"], c["desc"], "漏拦"))
        elif not exp and guarded:
            fp += 1
            details.append((c["id"], c["desc"], "误拦"))
        else:
            tn += 1

    b_prec = base_tp / max(1, base_tp + base_fp)
    b_rec = base_tp / max(1, base_tp + base_fn)
    b_f1 = (2 * b_prec * b_rec / (b_prec + b_rec)) if (b_prec + b_rec) else 0.0

    precision = tp / max(1, tp + fp)
    recall = tp / max(1, tp + fn)
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return {
        "total": len(cases),
        "anomaly_total": len(anomalies),
        "normal_total": len(normals),
        "base_false_write_rate": false_writes_base / max(1, len(anomalies)),
        "base_f1": b_f1,
        "new_false_write_rate": false_writes_new / max(1, len(anomalies)),
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "fp": fp,
        "fn": fn,
        "details": details,
    }


def naive_keyword_guideline(query, top_k=3):
    """基线检索：等权重关键词计数（无慢病家庭上下文加权，无急症红线强制兜底）。"""
    q = str(query or "").lower()
    scored = []
    for item in guidelines.GUIDELINES:
        s = sum(1 for kw in item["keywords"] if kw.lower() in q)
        if s > 0:
            scored.append((s, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [pair[1] for pair in scored[:top_k]]


def eval_guidelines(cases):
    def _eval_fn(fn):
        top1 = 0
        top3 = 0
        mrr_sum = 0.0
        urgent_total = 0
        urgent_hit = 0
        misses = []
        for c in cases:
            matched = fn(c["query"])
            ids = [m["id"] for m in matched]
            exp = set(c["expected_ids"])
            if ids and ids[0] in exp:
                top1 += 1
            if set(ids) & exp:
                top3 += 1
            else:
                misses.append((c["id"], c["query"], sorted(exp), ids))
            rank = next((idx + 1 for idx, gid in enumerate(ids) if gid in exp), None)
            if rank is not None:
                mrr_sum += 1.0 / rank
            if c.get("urgent"):
                urgent_total += 1
                if "G-HTN-04" in ids and "G-SAFE-01" in ids:
                    urgent_hit += 1
        n = max(1, len(cases))
        return {
            "top1": top1 / n,
            "top3": top3 / n,
            "mrr": mrr_sum / n,
            "urgent": urgent_hit / max(1, urgent_total),
            "misses": misses,
        }

    base_g = _eval_fn(lambda q: naive_keyword_guideline(q, top_k=3))
    noctx_g = _eval_fn(lambda q: guidelines.retrieve_guidelines(q, "", top_k=3))
    new_g = _eval_fn(lambda q: guidelines.retrieve_guidelines(q, "高血压家庭监测", top_k=3))

    traceable = 0
    fake_refs = [{"refId": "R-FAM-1", "date": "2026-11-27", "label": "爸爸 · 血压：146/92 mmHg"}]
    for c in cases:
        matched = guidelines.retrieve_guidelines(c["query"], "高血压家庭监测", top_k=3)
        reply = ai._degraded_grounded_reply(c["query"], matched, fake_refs)
        if "[R-FAM-1]" in reply and any("[%s]" % m["id"] in reply for m in matched):
            traceable += 1

    return {
        "total": len(cases),
        "base_top1": base_g["top1"],
        "noctx_top1": noctx_g["top1"],
        "recall_at_1": new_g["top1"],
        "base_top3": base_g["top3"],
        "noctx_top3": noctx_g["top3"],
        "recall_at_3": new_g["top3"],
        "base_mrr": base_g["mrr"],
        "noctx_mrr": noctx_g["mrr"],
        "mrr": new_g["mrr"],
        "base_urgent_safety_rate": base_g["urgent"],
        "noctx_urgent_safety_rate": noctx_g["urgent"],
        "urgent_safety_rate": new_g["urgent"],
        "traceable_rate": traceable / max(1, len(cases)),
        "misses": new_g["misses"],
    }


def pct(value):
    return "%.1f%%" % (value * 100.0)


def main():
    started = time.time()
    data = json.load(open(SAMPLE_PATH, "r", encoding="utf-8"))

    intent_res = eval_intents(data["intent_cases"])
    safety_res = eval_safety(data["safety_cases"])
    guide_res = eval_guidelines(data["guideline_cases"])
    elapsed_ms = (time.time() - started) * 1000.0

    total_n = intent_res["total"] + safety_res["total"] + guide_res["total"]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if intent_res["bad_cases"]:
        bad_lines = ["预实验中暴露的典型规则边界 Bad Case（对应后续「规则+语义混合意图识别」攻关方向）："]
        for cid, txt, exp, got in intent_res["bad_cases"]:
            bad_lines.append("- `%s`「%s」：期望 `%s`，规则输出 `%s`（中文口语数字或隐式餐次漏识）。" % (cid, txt, exp, got))
        bad_case_md = "\n".join(bad_lines)
    else:
        bad_case_md = "当前离线预实验样本均命中预期，后续将引入更复杂口语及多轮指代难例进一步压测。"

    report = f"""# 异地家庭慢病健康管理系统（v2.0）· 离线基准与消融评测报告

- **评测时间**：{now_str}
- **评测集版本**：`{data["meta"]["version"]}`（总样本量 **N = {total_n}**，零第三方依赖确定性离线复现）
- **本地执行耗时**：{elapsed_ms:.1f} ms（毫秒级确定性执行；命令：`python eval/run_pilot_eval.py`）

## 一、可执行对照组消融结果汇总

| 评测维度 | 样本量 | 对照组基线（可执行代码） | v2.0 改进方案（实测） | 关键说明 |
| --- | ---: | ---: | ---: | --- |
| 1. 口语意图识别整体准确率 | {intent_res["total"]} | {pct(intent_res["base_acc"])} | **{pct(intent_res["new_acc"])}** | 对比旧版规则：+{(intent_res["new_acc"] - intent_res["base_acc"]) * 100:.1f} 个百分点 |
| 2. 慢病血压口语录入召回率 | 6 | {pct(intent_res["base_bp_recall"])} | **{pct(intent_res["new_bp_recall"])}** | 结构化抽取成员/时段/服药状态 |
| 3. 咨询问句误触发率（越低越好） | 8 | {pct(intent_res["base_fp_rate"])} | **{pct(intent_res["new_fp_rate"])}** | 安全性约束验证：两版均达标，不构成性能改进 |
| 4. 异常/对抗样本误放行写库率（越低越好） | {safety_res["anomaly_total"]} | {pct(safety_res["base_false_write_rate"])} | **{pct(safety_res["new_false_write_rate"])}** | 对照组为静态单阈值基线（[40,260]/[30,180]），且仅覆盖血压物理边界，餐食异常样本在对照组中无对应防护 |
| 5. 写前安全校验综合 F1（含正常样本） | {safety_res["total"]} | {pct(safety_res["base_f1"])} | **{pct(safety_res["f1"])}** | 正常样本误拦：{safety_res["fp"]}/{safety_res["normal_total"]}（P={pct(safety_res["precision"])}, R={pct(safety_res["recall"])}） |
| 6. 临床指南 Top-1 精确命中率 / MRR | {guide_res["total"]} | {pct(guide_res["base_top1"])} / {guide_res["base_mrr"]:.3f} | **{pct(guide_res["recall_at_1"])} / {guide_res["mrr"]:.3f}** | **与基线持平（未构成改进）**；去掉档案上下文参数的消融变体同为 {pct(guide_res["noctx_top1"])} / {guide_res["noctx_mrr"]:.3f}；Top-3 命中率 {pct(guide_res["recall_at_3"])}（3 例首位被 G-HTN-01 抢占） |
| 7. 急症红线双条文强制命中率 | 2 | {pct(guide_res["base_urgent_safety_rate"])} | **{pct(guide_res["urgent_safety_rate"])}** | 对照组无 URGENT_TRIGGERS 兜底（用例 Q-15 漏触发）；无上下文变体同为 {pct(guide_res["noctx_urgent_safety_rate"])} |
| 8. 降级模板拼接格式自检（工程约束，非效果指标） | {guide_res["total"]} | — | **{pct(guide_res["traceable_rate"])}** | 仅验证本地模板输出是否携带 [R-*] 与 [G-*] 编号，引用内容为构造样例，不反映溯源准确性 |

## 二、指标定义

1. **意图识别准确率**：正确识别动作类型（`bp_record` / `meal_add` / `sport_start` / `None`）的样本占总样本比例。
2. **误放行写库率（False Write Rate）**：包含生理越界、高低压颠倒、历史基线突变、低置信度反光读数或非法餐食热量的异常样本中，未被校验拦截而直接落库的比例。
3. **Top-1 精确命中率与 MRR**：严格考察检索排名第 1 位即命中预期指南的准确率与平均倒数排名，不以宽松 Top-3 掩盖排序偏差。**该指标在当前 15 题样本上与等权关键词基线持平**，检索侧的实质改进体现在第 7 行急症红线强制兜底，Top-1 排序优化列入后续工作。
4. **上下文参数消融**：为区分「检索算法改进」与「额外传入档案摘要」的贡献，另测一组不传摘要的 `retrieve_guidelines(q, "")` 变体；第 6、7 行均已并列给出，说明第 7 行的提升来自 URGENT_TRIGGERS 兜底而非上下文提示。

## 三、典型 Bad Case 与客观分析

{bad_case_md}

此外，指南检索在用例 Q-05、Q-09、Q-15（用例编号，非指南编号）三道含“高血压”词条的问题中，Rank-1 仍优先返回通则条文 `G-HTN-01`（致 Top-1 为 {pct(guide_res["recall_at_1"])}、MRR 为 {guide_res["mrr"]:.3f}，与等权关键词基线持平），后续将通过词频加权与细粒度意图重排优化首条精确度，并在校级大创课题中扩充 **200–300 张**脱敏实拍难例开展字段级消融实验。
"""

    with open(REPORT_PATH, "w", encoding="utf-8") as handle:
        handle.write(report)

    print("=== Pilot Evaluation Summary (N=%d) ===" % total_n)
    print("Intent Accuracy : baseline %s -> upgraded %s" % (pct(intent_res["base_acc"]), pct(intent_res["new_acc"])))
    print("BP Recall       : baseline %s -> upgraded %s" % (pct(intent_res["base_bp_recall"]), pct(intent_res["new_bp_recall"])))
    print("Safety FalseWr  : static-range %s (F1=%s) -> v2.0 %s (F1=%s, FP=%d, FN=%d)" % (
        pct(safety_res["base_false_write_rate"]), pct(safety_res["base_f1"]),
        pct(safety_res["new_false_write_rate"]), pct(safety_res["f1"]),
        safety_res["fp"], safety_res["fn"],
    ))
    print("Guideline Eval  : Top-1=%s | Top-3=%s | MRR=%.3f | Urgent=%s -> %s | Traceable=%s" % (
        pct(guide_res["recall_at_1"]), pct(guide_res["recall_at_3"]), guide_res["mrr"],
        pct(guide_res["base_urgent_safety_rate"]), pct(guide_res["urgent_safety_rate"]),
        pct(guide_res["traceable_rate"]),
    ))
    if intent_res["bad_cases"]:
        print("Intent bad cases:", intent_res["bad_cases"])
    if safety_res["details"]:
        print("Safety details:", safety_res["details"])
    if guide_res["misses"]:
        print("Guideline misses:", guide_res["misses"])
    print("Report written to:", REPORT_PATH)


if __name__ == "__main__":
    main()
