"""开发期冒烟脚本：导入种子资料 → 跑几条典型问题，打印答案与证据。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import decision, kb

QUESTIONS = [
    "6 人聚餐，人均 60，学校附近，晚上去",
    "人均 30，两个人，想吃面",
    "人均 25，3 公里内，要辣的",
    "团泊小馆几点关门？",
    "6 个人，人均 70，有包间吗",
]


def main():
    conn = kb.connect()
    print("seed:", kb.seed(conn))
    print("stats:", kb.stats(conn))
    for index, question in enumerate(QUESTIONS, 1):
        result = decision.run_turn(conn, f"smoke-{index}", question)
        print("\n" + "=" * 70)
        print("Q:", question, "| status:", result["status"], "|", result["elapsed_ms"], "ms")
        print(result["answer"])
        print("evidence:", [(e["evidence_id"], e["doc_id"], e["version"]) for e in result["evidence"]])
        print("trace:", [(t["tool"], t["summary"][:40]) for t in result["trace"]])
        print("cards:", [(c["id"], c["name"], c["avg_price"]) for c in result.get("cards", [])])


if __name__ == "__main__":
    main()