"""知识库影响对照实验 A/B/C：同一问题，改资料看结论与依据怎么变。

A 原始资料 → 推荐团泊小馆并引用门店档案；
B 删除团泊小馆门店档案 → 该店从候选中消失，旧引用失效；
C 恢复资料并把人均由 42 元改为 50 元 → 仍在预算内，但依据数值与引用版本同步变化。

运行：python tools/ab_experiment.py
输出：evaluation/ab_experiment.md 与 evaluation/ab_experiment.json
"""
import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from agent import config, decision, kb, retriever  # noqa: E402

QUESTION = "6 个人聚餐，人均 60，3 公里内，晚上去"


def snapshot(conn, session, label, note):
    result = decision.run_turn(conn, session, QUESTION)
    evidence = [{
        "evidence_id": item["evidence_id"], "doc_id": item["doc_id"],
        "version": item["version"], "location": item["location"],
    } for item in result["evidence"]]
    return {
        "stage": label,
        "note": note,
        "status": result["status"],
        "answer": result["answer"],
        "cards": [(c["id"], c["name"], c["avg_price"]) for c in result.get("cards", [])],
        "evidence": evidence,
        "kb_version": result["kb"]["version"],
    }


def main():
    db_path = config.BASE_DIR / "runtime" / "ab_experiment.db"
    for suffix in ("", "-wal", "-shm"):
        target = Path(str(db_path) + suffix)
        if target.exists():
            target.unlink()
    conn = kb.connect(db_path)
    kb.seed(conn)

    stage_a = snapshot(conn, "ab-a", "A 原资料", "团泊小馆人均 42 元，营业 10:30—21:00")

    old_chunk = next((item["chunk_id"] for item in decision.run_turn(
        conn, "ab-a2", QUESTION)["evidence"] if item["doc_id"] == "DOC-R01"), None)
    kb.delete_document(conn, "DOC-R01", "对照实验 B：删除门店档案")
    stage_b = snapshot(conn, "ab-b", "B 删除门店档案", "DOC-R01 软删除，门店从知识库移除")
    invalid = retriever.fetch_chunk(conn, old_chunk) if old_chunk else {}

    kb.restore_document(conn, "DOC-R01")
    kb.update_restaurant(conn, "R01", avg_price=50)
    stage_c = snapshot(conn, "ab-c", "C 恢复并改为 50 元", "同一门店人均 42→50 元，仍在 60 元预算内")

    # 复原种子数据，避免污染演示库
    kb.update_restaurant(conn, "R01", avg_price=42)

    lines = [
        "# 知识库影响对照实验",
        "",
        f"固定问题：{QUESTION}",
        "",
        "| 阶段 | 资料状态 | 知识库版本 | 推荐结果 | 状态 |",
        "|---|---|---|---|---|",
    ]
    for stage in (stage_a, stage_b, stage_c):
        cards = "、".join(f"{name}（{price:.0f} 元）" for _, name, price in stage["cards"]) or "无"
        lines.append(f"| {stage['stage']} | {stage['note']} | {stage['kb_version']} | {cards} | {stage['status']} |")
    lines += ["", "## 三阶段完整回答", ""]
    for stage in (stage_a, stage_b, stage_c):
        lines += [f"### {stage['stage']}｜{stage['note']}", "", "```", stage["answer"], "```", ""]
    if invalid:
        lines += ["## 旧引用回查", "",
                  f"B 阶段用 A 阶段片段（chunk {invalid.get('chunk_id')}）回查，返回状态：**{invalid.get('status')}**，"
                  f"提示：{invalid.get('message')}", ""]

    out = config.BASE_DIR / "evaluation"
    out.mkdir(exist_ok=True)
    (out / "ab_experiment.md").write_text("\n".join(lines), encoding="utf-8")
    (out / "ab_experiment.json").write_text(json.dumps(
        {"question": QUESTION, "stages": [stage_a, stage_b, stage_c],
         "old_reference": invalid}, ensure_ascii=False, indent=2), encoding="utf-8")

    for stage in (stage_a, stage_b, stage_c):
        print(f"\n=== {stage['stage']} | {stage['kb_version']} | {stage['status']}")
        print(stage["answer"])
    print(f"\n已写入 {out / 'ab_experiment.md'}")
    conn.close()


if __name__ == "__main__":
    main()