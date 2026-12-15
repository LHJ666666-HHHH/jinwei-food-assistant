"""知识库：建表、导入、分块、索引、版本管理与资料维护。

设计要点
1. 原文、片段、索引三层分开存放，任何片段都能回溯到文档与定位信息；
2. 文档级版本号 + 全局知识库版本号，资料变更后旧引用立即失效；
3. 导入按内容哈希幂等，重复导入不产生重复片段。
"""
import csv
import hashlib
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from . import config
from .text import index_tokens, normalize, split_long

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    restaurant_id TEXT,
    source TEXT,
    location TEXT,
    updated_at TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    valid INTEGER NOT NULL DEFAULT 1,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    text TEXT NOT NULL,
    tokens TEXT NOT NULL,
    meta TEXT NOT NULL,
    valid INTEGER NOT NULL DEFAULT 1,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    tokens, content='chunks', content_rowid='id', tokenize='unicode61'
);
CREATE TABLE IF NOT EXISTS restaurants (
    id TEXT PRIMARY KEY, name TEXT, category TEXT, district TEXT, address TEXT,
    distance_km REAL, avg_price REAL, capacity INTEGER, open_hour TEXT,
    close_hour TEXT, tags TEXT, rating REAL, updated_at TEXT, source TEXT,
    valid INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS menu (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    restaurant_id TEXT NOT NULL, dish TEXT NOT NULL, price REAL,
    is_signature INTEGER DEFAULT 0, note TEXT
);
CREATE TABLE IF NOT EXISTS kb_meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS kb_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, action TEXT,
    doc_id TEXT, detail TEXT, version INTEGER
);
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY, state TEXT, ask_rounds INTEGER DEFAULT 0,
    turns INTEGER DEFAULT 0, updated_at TEXT
);
"""


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def connect(db_path=None) -> sqlite3.Connection:
    path = Path(db_path or config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn):
    conn.executescript(SCHEMA)
    conn.execute("INSERT OR IGNORE INTO kb_meta(key, value) VALUES('kb_version', '0')")
    conn.execute("INSERT OR IGNORE INTO kb_meta(key, value) VALUES('built_at', '')")
    conn.commit()


def kb_version(conn) -> int:
    row = conn.execute("SELECT value FROM kb_meta WHERE key='kb_version'").fetchone()
    return int(row["value"]) if row else 0


def version_label(conn) -> str:
    return f"v{kb_version(conn)}"


def bump_version(conn, action, doc_id=None, detail=""):
    version = kb_version(conn) + 1
    conn.execute("UPDATE kb_meta SET value=? WHERE key='kb_version'", (str(version),))
    conn.execute("UPDATE kb_meta SET value=? WHERE key='built_at'", (now(),))
    conn.execute(
        "INSERT INTO kb_events(ts, action, doc_id, detail, version) VALUES(?,?,?,?,?)",
        (now(), action, doc_id, detail, version),
    )
    return version


def content_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------
# 文档构造：把结构化资料转成"可回溯的原文"
# --------------------------------------------------------------------------
def restaurant_doc(row, dish_names) -> str:
    sign = "、".join(dish_names) if dish_names else "暂无招牌菜记录"
    distance = float(row["distance_km"])
    price = float(row["avg_price"])
    return (
        f"门店：{row['name']}（{row['id']}）\n"
        f"品类：{row['category']}　　所在区：{row['district']}\n"
        f"地址：{row['address']}\n"
        f"距学校：{distance} 公里（步行约 {max(1, round(distance * 12))} 分钟，按 5 公里/小时估算）\n"
        f"人均：{price:.0f} 元/人　　可容纳：{row['capacity']} 人\n"
        f"营业时间：{row['open_hour']}—{row['close_hour']}\n"
        f"标签：{row['tags']}\n"
        f"评分：{row['rating']}（模拟点评样本，仅代表样本内主观体验）\n"
        f"招牌菜：{sign}\n"
        f"数据快照：{row['updated_at']}　　来源：{row['source']}"
    )


def menu_doc(row, dishes) -> str:
    lines = [f"{row['name']}（{row['id']}）菜单，价格单位：元"]
    for dish in dishes:
        mark = "（招牌）" if str(dish["is_signature"]) == "1" else ""
        note = f"，{dish['note']}" if dish["note"] else ""
        lines.append(f"{dish['dish']}：{float(dish['price']):.0f} 元{mark}{note}")
    return "\n".join(lines)


def review_doc(row, items) -> str:
    lines = [f"{row['name']}（{row['id']}）评价摘录，共 {len(items)} 条模拟样本"]
    lines.extend(items)
    return "\n".join(lines)


SOURCE_LABELS = {
    "restaurant": "门店档案",
    "menu": "菜单价格",
    "review": "评价摘录",
    "policy": "门店规则",
}


def make_document(doc_id, title, doc_type, rid, source, location, updated_at, content):
    return {
        "doc_id": doc_id,
        "title": title,
        "doc_type": doc_type,
        "restaurant_id": rid,
        "source": source,
        "location": location,
        "updated_at": updated_at,
        "content": normalize(content),
        "content_hash": content_hash(normalize(content)),
    }


def parse_reviews(path: Path):
    """把 reviews.md 解析成 {restaurant_id: [评价行]}。"""
    groups, current = {}, None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("## "):
            current = line[3:].split(" ")[0].strip()
            groups[current] = []
        elif line.startswith("- ") and current:
            groups[current].append(line[2:].strip())
    return groups


def parse_policies(path: Path):
    """把 policies.md 解析成 [(编号, 标题, 正文)]。"""
    text = path.read_text(encoding="utf-8")
    parts = re.split(r"\n## ", text)
    result = []
    for part in parts[1:]:
        head, _, body = part.partition("\n")
        head = head.strip()
        pid = head.split(" ")[0].strip()
        title = head[len(pid):].strip() or pid
        result.append((pid, title, body.strip()))
    return result


def build_chunks(doc, doc_version):
    """按资料类型选择分块策略：结构化记录整条成块，长文本按语义切分。"""
    content = doc["content"]
    chunks = []
    if doc["doc_type"] in ("restaurant", "menu", "policy"):
        # 结构化资料以"一条记录/一个条款"为单位，不做跨记录切分
        pieces = split_long(content, config.MAX_TOKENS_PER_CHUNK, config.CHUNK_OVERLAP)
        for piece in pieces:
            chunks.append(piece)
    else:
        # 评价：按行聚合成块，避免把不同评价混在一条证据里
        lines = [line for line in content.split("\n") if line.strip()]
        head, rows = lines[0], lines[1:]
        buffer = ""
        for row in rows:
            if len(buffer) + len(row) + 1 <= config.MAX_TOKENS_PER_CHUNK:
                buffer = f"{buffer}\n{row}" if buffer else row
            else:
                chunks.append(f"{head}\n{buffer}" if len(chunks) == 0 else buffer)
                buffer = row
        if buffer:
            chunks.append(f"{head}\n{buffer}" if len(chunks) == 0 else buffer)
        if not chunks:
            chunks.append(head)
    return chunks


def _chunk_meta(doc, seq, text):
    return json.dumps(
        {
            "type": doc["doc_type"],
            "type_label": SOURCE_LABELS.get(doc["doc_type"], doc["doc_type"]),
            "restaurant_id": doc["restaurant_id"],
            "location": f"{doc['location']}/第{seq + 1}段",
            "seq": seq + 1,
        },
        ensure_ascii=False,
    )


def _write_chunks(conn, doc, version):
    """写入片段：尽量复用同一 doc 的既有行，保持片段 ID 稳定（旧引用可追溯到新版本）。"""
    pieces = build_chunks(doc, version)
    existing = {row["seq"]: row for row in conn.execute(
        "SELECT id, seq, tokens FROM chunks WHERE doc_id=? ORDER BY seq", (doc["doc_id"],))}
    for seq, piece in enumerate(pieces):
        tokens = index_tokens(piece)
        meta = _chunk_meta(doc, seq, piece)
        row = existing.pop(seq, None)
        if row:
            conn.execute(
                "INSERT INTO chunks_fts(chunks_fts, rowid, tokens) VALUES('delete', ?, ?)",
                (row["id"], row["tokens"]))
            conn.execute(
                "UPDATE chunks SET text=?, tokens=?, meta=?, valid=1, version=?, updated_at=? WHERE id=?",
                (piece, tokens, meta, version, doc["updated_at"], row["id"]))
            conn.execute("INSERT INTO chunks_fts(rowid, tokens) VALUES(?,?)", (row["id"], tokens))
        else:
            cur = conn.execute(
                "INSERT INTO chunks(doc_id, seq, text, tokens, meta, valid, version, updated_at) "
                "VALUES(?,?,?,?,?,1,?,?)",
                (doc["doc_id"], seq, piece, tokens, meta, version, doc["updated_at"]))
            conn.execute("INSERT INTO chunks_fts(rowid, tokens) VALUES(?,?)",
                         (cur.lastrowid, tokens))
    for row in existing.values():
        conn.execute("INSERT INTO chunks_fts(chunks_fts, rowid, tokens) VALUES('delete', ?, ?)",
                     (row["id"], row["tokens"]))
        conn.execute("DELETE FROM chunks WHERE id=?", (row["id"],))


def upsert_document(conn, doc, force=False):
    """写入或更新文档；内容未变化时不做任何改动（幂等）。"""
    row = conn.execute("SELECT version, content_hash, valid FROM documents WHERE doc_id=?",
                       (doc["doc_id"],)).fetchone()
    if row and row["content_hash"] == doc["content_hash"] and row["valid"] == 1 and not force:
        return "unchanged"
    version = (row["version"] + 1) if row else 1
    conn.execute(
        "INSERT INTO documents(doc_id, title, doc_type, restaurant_id, source, location, "
        "updated_at, version, valid, content, content_hash) VALUES(?,?,?,?,?,?,?,?,1,?,?) "
        "ON CONFLICT(doc_id) DO UPDATE SET title=excluded.title, doc_type=excluded.doc_type, "
        "restaurant_id=excluded.restaurant_id, source=excluded.source, location=excluded.location, "
        "updated_at=excluded.updated_at, version=excluded.version, valid=1, "
        "content=excluded.content, content_hash=excluded.content_hash",
        (doc["doc_id"], doc["title"], doc["doc_type"], doc["restaurant_id"], doc["source"],
         doc["location"], doc["updated_at"], version, doc["content"], doc["content_hash"]),
    )
    _write_chunks(conn, doc, version)
    return "updated" if row else "created"


def collect_documents(conn):
    """从 CSV / Markdown 生成全部文档对象。"""
    data = config.DATA_DIR
    docs = []
    with (data / "restaurants.csv").open(encoding="utf-8-sig", newline="") as fh:
        restaurants = list(csv.DictReader(fh))
    with (data / "menu.csv").open(encoding="utf-8-sig", newline="") as fh:
        menu_rows = list(csv.DictReader(fh))

    menu_by_rid = {}
    for item in menu_rows:
        menu_by_rid.setdefault(item["restaurant_id"], []).append(item)

    for row in restaurants:
        dishes = menu_by_rid.get(row["id"], [])
        sign = [d["dish"] for d in dishes if str(d.get("is_signature", "0")) == "1"]
        content = restaurant_doc(row, sign)
        docs.append(make_document(
            f"DOC-{row['id']}", f"{row['id']} {row['name']}｜门店档案", "restaurant",
            row["id"], row["source"], f"门店档案/{row['id']}", row["updated_at"], content))
        if dishes:
            docs.append(make_document(
                f"DOC-M-{row['id']}", f"{row['id']} {row['name']}｜菜单价格", "menu",
                row["id"], "课程模拟数据", f"菜单价格/{row['id']}", row["updated_at"],
                menu_doc(row, dishes)))

    with (data / "restaurants.csv").open(encoding="utf-8-sig", newline="") as fh:
        name_map = {r["id"]: r for r in csv.DictReader(fh)}
    for rid, items in parse_reviews(data / "reviews.md").items():
        row = name_map.get(rid, {"id": rid, "name": rid})
        docs.append(make_document(
            f"DOC-RV-{rid}", f"{rid} {row['name']}｜评价摘录", "review", rid,
            "模拟点评平台（课程数据）", f"评价摘录/{rid}", "2026-11-23",
            review_doc(row, items)))

    for pid, title, body in parse_policies(data / "policies.md"):
        docs.append(make_document(
            f"DOC-{pid}", f"{pid} {title}", "policy", None, "课程模拟规则",
            f"门店规则/{pid}", "2026-11-25", f"{title}\n{body}"))
    return docs


def import_restaurants(conn):
    """门店与菜单写入结构化表，供硬条件过滤直接查询。"""
    data = config.DATA_DIR
    with (data / "restaurants.csv").open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            conn.execute(
                "INSERT INTO restaurants(id,name,category,district,address,distance_km,avg_price,"
                "capacity,open_hour,close_hour,tags,rating,updated_at,source,valid) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,1) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name, category=excluded.category, "
                "district=excluded.district, address=excluded.address, distance_km=excluded.distance_km, "
                "avg_price=excluded.avg_price, capacity=excluded.capacity, open_hour=excluded.open_hour, "
                "close_hour=excluded.close_hour, tags=excluded.tags, rating=excluded.rating, "
                "updated_at=excluded.updated_at, source=excluded.source, valid=1",
                (row["id"], row["name"], row["category"], row["district"], row["address"],
                 float(row["distance_km"]), float(row["avg_price"]), int(row["capacity"]),
                 row["open_hour"], row["close_hour"], row["tags"], float(row["rating"]),
                 row["updated_at"], row["source"]),
            )
    with (data / "menu.csv").open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    conn.execute("DELETE FROM menu")
    for row in rows:
        conn.execute(
            "INSERT INTO menu(restaurant_id, dish, price, is_signature, note) VALUES(?,?,?,?,?)",
            (row["restaurant_id"], row["dish"], float(row["price"]),
             1 if str(row.get("is_signature", "0")) == "1" else 0, row.get("note", "")),
        )


def seed(conn, db_path=None):
    """完整初始化：建表 → 结构化数据 → 文档 → 片段索引。可重复执行。"""
    init_db(conn)
    import_restaurants(conn)
    docs = collect_documents(conn)
    changed = 0
    for doc in docs:
        if upsert_document(conn, doc) != "unchanged":
            changed += 1
    if changed:
        version = bump_version(conn, "seed", None, f"导入/更新 {changed} 个文档")
    conn.commit()
    return {"documents": len(docs), "changed": changed, "version": kb_version(conn)}


def rebuild_index(conn):
    """按 documents 中的原文重建全部片段与索引，不产生重复片段。"""
    docs = conn.execute("SELECT * FROM documents WHERE valid=1").fetchall()
    conn.execute("DELETE FROM chunks")
    conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
    for row in docs:
        doc = dict(row)
        doc["content"] = normalize(doc["content"])
        _write_chunks(conn, doc, doc["version"])
    version = bump_version(conn, "rebuild", None, f"重建 {len(docs)} 个文档的索引")
    conn.commit()
    return {"documents": len(docs), "version": version}


def stats(conn):
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM documents WHERE valid=1) AS docs, "
        "(SELECT COUNT(*) FROM chunks WHERE valid=1) AS chunks, "
        "(SELECT COUNT(*) FROM restaurants WHERE valid=1) AS restaurants, "
        "(SELECT COUNT(*) FROM kb_events) AS events").fetchone()
    by_type = {r["doc_type"]: r["n"] for r in conn.execute(
        "SELECT doc_type, COUNT(*) AS n FROM documents WHERE valid=1 GROUP BY doc_type")}
    return {
        "version": version_label(conn),
        "documents": row["docs"],
        "chunks": row["chunks"],
        "restaurants": row["restaurants"],
        "by_type": by_type,
        "events": row["events"],
        "built_at": conn.execute("SELECT value FROM kb_meta WHERE key='built_at'").fetchone()["value"],
    }


def list_documents(conn, doc_type=None):
    sql = ("SELECT doc_id, title, doc_type, restaurant_id, source, location, updated_at, "
           "version, valid FROM documents")
    args = []
    if doc_type:
        sql += " WHERE doc_type=?"
        args.append(doc_type)
    sql += " ORDER BY doc_type, doc_id"
    return [dict(row) for row in conn.execute(sql, args)]


def delete_document(conn, doc_id, reason="手动删除"):
    row = conn.execute("SELECT title, version FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
    if not row:
        return {"ok": False, "error": f"文档 {doc_id} 不存在"}
    conn.execute("UPDATE documents SET valid=0, version=version+1 WHERE doc_id=?", (doc_id,))
    conn.execute("UPDATE chunks SET valid=0 WHERE doc_id=?", (doc_id,))
    version = bump_version(conn, "delete", doc_id, reason)
    conn.commit()
    return {"ok": True, "doc_id": doc_id, "title": row["title"], "version": version}


def restore_document(conn, doc_id):
    row = conn.execute("SELECT title FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
    if not row:
        return {"ok": False, "error": f"文档 {doc_id} 不存在"}
    conn.execute("UPDATE documents SET valid=1, version=version+1 WHERE doc_id=?", (doc_id,))
    conn.execute("UPDATE chunks SET valid=1 WHERE doc_id=?", (doc_id,))
    version = bump_version(conn, "restore", doc_id, "恢复资料")
    conn.commit()
    return {"ok": True, "doc_id": doc_id, "title": row["title"], "version": version}


def update_restaurant(conn, rid, **fields):
    """更新门店结构化字段，并同步重写门店档案原文与索引。"""
    allowed = {"avg_price", "capacity", "open_hour", "close_hour", "distance_km", "tags", "rating"}
    data = {k: v for k, v in fields.items() if k in allowed}
    if not data:
        return {"ok": False, "error": "没有可更新字段"}
    sets = ", ".join(f"{k}=?" for k in data)
    conn.execute(f"UPDATE restaurants SET {sets}, updated_at=? WHERE id=?",
                 (*data.values(), now()[:10], rid))
    row = conn.execute("SELECT * FROM restaurants WHERE id=?", (rid,)).fetchone()
    if not row:
        return {"ok": False, "error": f"门店 {rid} 不存在"}
    sign = [r["dish"] for r in conn.execute(
        "SELECT dish FROM menu WHERE restaurant_id=? AND is_signature=1", (rid,))]
    doc = make_document(f"DOC-{rid}", f"{rid} {row['name']}｜门店档案", "restaurant", rid,
                        row["source"], f"门店档案/{rid}", row["updated_at"],
                        restaurant_doc(dict(row), sign))
    upsert_document(conn, doc, force=True)
    version = bump_version(conn, "update", doc["doc_id"], f"更新字段 {','.join(data)}")
    conn.commit()
    return {"ok": True, "doc_id": doc["doc_id"], "version": version, "fields": data}


def log_event(conn, action, detail, doc_id=None):
    version = bump_version(conn, action, doc_id, detail)
    conn.commit()
    return version