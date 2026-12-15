"""检索模块：FTS5 关键词召回 + 元数据过滤 + 轻量重排。

流程：查询归一化 → 中文二元切分 → 过滤（类型/门店/有效状态) → bm25 召回
→ 关键词覆盖率与资料新鲜度重排 → 返回带来源、定位、版本的证据片段。
"""
import json

from . import config
from .text import keyword_overlap, match_query


def _row_to_evidence(row, rank, score):
    meta = json.loads(row["meta"]) if row["meta"] else {}
    return {
        "evidence_id": f"E{rank}",
        "chunk_id": row["id"],
        "doc_id": row["doc_id"],
        "title": row["title"],
        "doc_type": row["doc_type"],
        "type_label": meta.get("type_label", row["doc_type"]),
        "restaurant_id": row["restaurant_id"],
        "source": row["source"],
        "location": meta.get("location", row["location"]),
        "version": f"v{row['version']}",
        "updated_at": row["updated_at"],
        "text": row["text"],
        "score": round(score, 4),
        "bm25": round(-row["bm"], 4),
    }


def search(conn, query, top_k=None, doc_types=None, restaurant_ids=None,
           include_invalid=False, min_overlap=0.0):
    top_k = top_k or config.TOP_K_DEFAULT
    match = match_query(query)
    if not match:
        return []
    sql = [
        "SELECT c.id, c.doc_id, c.text, c.meta, c.version, c.updated_at,",
        "d.title, d.doc_type, d.source, d.location, d.restaurant_id,",
        "bm25(chunks_fts) AS bm",
        "FROM chunks_fts",
        "JOIN chunks c ON c.id = chunks_fts.rowid",
        "JOIN documents d ON d.doc_id = c.doc_id",
        "WHERE chunks_fts MATCH ?",
    ]
    args = [match]
    if not include_invalid:
        sql.append("AND c.valid = 1 AND d.valid = 1")
    if doc_types:
        sql.append("AND d.doc_type IN (%s)" % ",".join("?" * len(doc_types)))
        args.extend(doc_types)
    if restaurant_ids:
        sql.append("AND d.restaurant_id IN (%s)" % ",".join("?" * len(restaurant_ids)))
        args.extend(restaurant_ids)
    sql.append("ORDER BY bm LIMIT ?")
    args.append(max(top_k * 4, 12))
    rows = conn.execute(" ".join(sql), args).fetchall()
    if not rows:
        return []

    raw = [(row, -row["bm"]) for row in rows]
    best, worst = max(s for _, s in raw), min(s for _, s in raw)
    span = (best - worst) or 1.0
    scored = []
    for row, bm in raw:
        overlap = keyword_overlap(query, row["text"] + " " + row["title"])
        freshness = 1.0 if (row["updated_at"] or "") >= "2026-11-15" else 0.6
        score = 0.62 * ((bm - worst) / span) + 0.3 * overlap + 0.08 * freshness
        scored.append((row, score, overlap))
    scored.sort(key=lambda item: item[1], reverse=True)
    result = []
    for rank, (row, score, overlap) in enumerate(scored[:top_k], 1):
        if overlap < min_overlap:
            continue
        result.append(_row_to_evidence(row, rank, score))
    return result


def search_for_restaurants(conn, query, restaurant_ids, top_k=4):
    """为候选门店取证据：优先门店档案 + 菜单 + 规则。"""
    evidence = search(conn, query, top_k=top_k * len(restaurant_ids),
                      restaurant_ids=restaurant_ids)
    return evidence


def fetch_chunk(conn, chunk_id):
    """按片段 ID 取当前有效原文；资料被删除时明确返回失效。"""
    row = conn.execute(
        "SELECT c.id, c.text, c.valid AS chunk_valid, c.version, c.updated_at, c.meta,"
        " d.doc_id, d.title, d.doc_type, d.source, d.location, d.restaurant_id, d.valid AS doc_valid"
        " FROM chunks c JOIN documents d ON d.doc_id = c.doc_id WHERE c.id = ?", (chunk_id,)).fetchone()
    if not row:
        return {"ok": False, "status": "missing", "message": "该证据片段不存在。"}
    meta = json.loads(row["meta"]) if row["meta"] else {}
    valid = bool(row["chunk_valid"] and row["doc_valid"])
    return {
        "ok": valid,
        "status": "valid" if valid else "invalid",
        "message": "当前有效资料" if valid else "该资料已被删除或更新，旧引用不可继续作为依据。",
        "chunk_id": row["id"],
        "doc_id": row["doc_id"],
        "title": row["title"],
        "doc_type": row["doc_type"],
        "source": row["source"],
        "location": meta.get("location", row["location"]),
        "version": f"v{row['version']}",
        "updated_at": row["updated_at"],
        "restaurant_id": row["restaurant_id"],
        "text": row["text"],
    }


def policy_evidence(conn, query, top_k=2):
    return search(conn, query, top_k=top_k, doc_types=["policy"])