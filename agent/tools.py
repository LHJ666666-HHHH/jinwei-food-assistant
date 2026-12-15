"""工具层：模型（或本地决策引擎）可以调用的确定性工具。

每个工具只做一件事，返回结构化结果；参数非法时返回 ok=False，
由决策模块决定"追问、重试还是停止"，而不是让模型凭空编造。
"""
from . import config, kb, retriever

MEAL_WINDOWS = {
    "breakfast": ("06:00", "10:30", "早餐"),
    "lunch": ("11:00", "14:00", "午餐"),
    "dinner": ("17:00", "21:00", "晚餐"),
    "nightsnack": ("21:00", "01:00", "夜宵"),
}

TASTE_ALIASES = {
    "辣": ("辣", "川菜", "火锅", "烧烤", "烤鱼"),
    "不辣": ("清淡", "粤菜", "粥", "简餐", "家常菜"),
    "清淡": ("清淡", "粤菜", "粥", "素食", "简餐", "家常菜"),
    "甜": ("甜", "融合菜", "粤菜"),
    "面食": ("面食", "面馆"),
    "烧烤": ("烧烤",),
    "火锅": ("火锅",),
    "海鲜": ("海鲜", "粤菜", "融合菜", "烤鱼"),
    "素食": ("素食", "清淡", "沙拉"),
    "咖啡": ("咖啡",),
    "家常菜": ("家常菜",),
}


def to_minutes(hhmm: str) -> int:
    try:
        hour, minute = hhmm.strip().split(":")
        return int(hour) * 60 + int(minute)
    except (ValueError, AttributeError):
        return 0


def open_window(open_hour, close_hour):
    start, end = to_minutes(open_hour), to_minutes(close_hour)
    if end <= start:
        end += 24 * 60
    return start, end


def overlap_minutes(open_hour, close_hour, meal):
    start, end, _ = MEAL_WINDOWS.get(meal, MEAL_WINDOWS["dinner"])
    shop_start, shop_end = open_window(open_hour, close_hour)
    meal_start = to_minutes(start)
    meal_end = to_minutes(end)
    if meal_end <= meal_start:
        meal_end += 24 * 60
    latest = 0
    for shift in (0, 24 * 60):
        latest = max(latest, min(shop_end, meal_end + shift) - max(shop_start, meal_start + shift))
        latest = max(latest, min(shop_end + 24 * 60, meal_end) - max(shop_start + 24 * 60, meal_start))
    return max(0, latest)


def row_to_restaurant(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "category": row["category"],
        "district": row["district"],
        "address": row["address"],
        "distance_km": row["distance_km"],
        "avg_price": row["avg_price"],
        "capacity": row["capacity"],
        "open_hour": row["open_hour"],
        "close_hour": row["close_hour"],
        "tags": [t for t in (row["tags"] or "").split(",") if t],
        "rating": row["rating"],
        "updated_at": row["updated_at"],
        "source": row["source"],
    }


def get_restaurant(conn, rid):
    row = conn.execute("SELECT * FROM restaurants WHERE id=? AND valid=1", (rid,)).fetchone()
    return row_to_restaurant(row) if row else None


def taste_hits(restaurant, tastes):
    hits = []
    haystack = " ".join(restaurant["tags"] + [restaurant["category"]])
    for taste in tastes or []:
        aliases = TASTE_ALIASES.get(taste, (taste,))
        if any(alias in haystack for alias in aliases):
            hits.append(taste)
    return hits


SCENE_FIT = {
    "聚餐": {"咖啡简餐": -1.8, "早餐": -1.5, "粥铺": -1.2, "面食": -0.9},
    "请客": {"粤菜": 1.0, "融合菜": 0.8, "天津菜": 0.5, "早餐": -1.6, "面食": -1.0, "粥铺": -1.2},
    "约会": {"融合菜": 0.9, "粤菜": 0.5, "咖啡简餐": 0.4, "烧烤": -0.8, "早餐": -1.2},
    "一人食": {"面食": 0.9, "粥铺": 0.7, "咖啡简餐": 0.5, "天津菜": -0.3},
    "自习": {"咖啡简餐": 1.2, "面食": -0.2},
}


def filter_restaurants(conn, args):
    """硬条件过滤：人数容量、人均预算、距离、营业时段、口味；返回匹配与排除原因。"""
    people = int(args.get("people") or 2)
    budget = float(args.get("budget") or 0) or None
    max_km = float(args.get("max_km") or config.DEFAULT_KM)
    meal = args.get("meal") or "dinner"
    tastes = args.get("tastes") or []
    exclude = set(args.get("exclude_ids") or [])
    want_private = bool(args.get("want_private"))
    scene = args.get("scene") or ""

    rows = conn.execute(
        "SELECT r.* FROM restaurants r WHERE r.valid=1 AND EXISTS("
        " SELECT 1 FROM documents d WHERE d.doc_id='DOC-'||r.id AND d.valid=1"
        " AND d.doc_type='restaurant')").fetchall()
    matched, excluded = [], []
    for row in rows:
        item = row_to_restaurant(row)
        if item["id"] in exclude:
            excluded.append({**item, "reason": "已排除", "detail": "上一轮已推荐或用户已排除"})
            continue
        hits = taste_hits(item, tastes)
        problems = []
        if item["capacity"] < people:
            problems.append(f"最多容纳 {item['capacity']} 人，坐不下 {people} 人")
        if budget and item["avg_price"] > budget + 0.01:
            problems.append(f"人均 {item['avg_price']:.0f} 元，超出 {budget:.0f} 元预算")
        if item["distance_km"] > max_km + 0.01:
            problems.append(f"距学校 {item['distance_km']} 公里，超出 {max_km:g} 公里范围")
        if overlap_minutes(item["open_hour"], item["close_hour"], meal) < 45:
            problems.append(f"营业时间 {item['open_hour']}—{item['close_hour']} 与{MEAL_WINDOWS.get(meal, MEAL_WINDOWS['dinner'])[2]}时段不匹配")
        if tastes and not hits:
            problems.append("口味/品类与「" + "、".join(tastes) + "」不符")
        if want_private and "包间" not in (row["tags"] or ""):
            problems.append("该店没有包间，与「需要包间」的硬条件不符")
        if problems:
            near = (budget and item["avg_price"] <= budget * 1.15) or item["distance_km"] <= max_km * 1.5
            excluded.append({**item, "reason": "硬条件不满足", "detail": problems[0],
                             "all": problems, "near_miss": bool(near)})
            continue

        score = 0.0
        score += 2.0 * len(hits)
        score += 0.8 * item["rating"]
        score += 1.2 * (1 - min(item["distance_km"], max_km) / max_km)
        if budget:
            score += 0.9 * (1 - abs(budget - item["avg_price"]) / budget)
        score += SCENE_FIT.get(scene, {}).get(item["category"], 0.0)
        if item["capacity"] < people * 1.5:
            score -= 0.4
        score -= 0.15 * max(0, item["capacity"] - 2 * people) / max(people, 1)
        reasons = [
            f"可容纳 {item['capacity']} 人，满足 {people} 人聚餐",
            f"人均 {item['avg_price']:.0f} 元，在 {budget:.0f} 元预算内" if budget else f"人均 {item['avg_price']:.0f} 元",
            f"距学校 {item['distance_km']} 公里",
            f"营业时间 {item['open_hour']}—{item['close_hour']} 覆盖{MEAL_WINDOWS.get(meal, MEAL_WINDOWS['dinner'])[2]}",
        ]
        if hits:
            reasons.append("口味匹配：" + "、".join(hits))
        if want_private and "包间" in (row["tags"] or ""):
            reasons.append("提供包间")
        matched.append({**item, "score": round(score, 2), "reasons": reasons, "taste_hits": hits})

    matched.sort(key=lambda x: x["score"], reverse=True)
    excluded.sort(key=lambda x: (not x.get("near_miss"), x["distance_km"]))
    return {
        "ok": True,
        "count": len(matched),
        "candidates": matched[:5],
        "excluded": [
            {"id": e["id"], "name": e["name"], "detail": e["detail"],
             "avg_price": e["avg_price"], "distance_km": e["distance_km"],
             "capacity": e["capacity"], "near_miss": e.get("near_miss", False),
             "tags": e.get("tags", []), "category": e.get("category", "")}
            for e in excluded[:6]
        ],
        "criteria": {"people": people, "budget": budget, "max_km": max_km, "meal": meal,
                     "tastes": tastes, "want_private": want_private, "scene": scene},
    }


def search_kb(conn, args):
    """知识库检索（检索模块的唯一入口，返回可回溯证据）。"""
    query = (args.get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "检索词为空"}
    evidence = retriever.search(
        conn, query,
        top_k=int(args.get("top_k") or config.TOP_K_DEFAULT),
        doc_types=args.get("doc_types") or None,
        restaurant_ids=args.get("restaurant_ids") or None,
    )
    return {"ok": True, "count": len(evidence), "evidence": evidence}


def check_feasibility(conn, args):
    """规则校验：容量、预订、包间最低消费、优惠、过敏原与营业调整。"""
    rid = args.get("restaurant_id")
    people = int(args.get("people") or 2)
    budget = float(args.get("budget") or 0)
    want_private = bool(args.get("want_private"))
    meal = args.get("meal") or "dinner"
    avoid = args.get("avoid") or []
    item = get_restaurant(conn, rid)
    if not item:
        return {"ok": False, "error": f"门店 {rid} 不存在或资料已删除"}
    warnings, notes = [], []
    if people >= config.BOOKING_MIN_PEOPLE:
        notes.append(f"{people} 人聚餐，按规则需提前 1 天预订；周末建议提前 2 天。")
    if want_private:
        if "包间" in item["tags"]:
            least = config.PRIVATE_ROOM_MIN.get(rid)
            if least and budget and people * budget < least:
                warnings.append(f"包间最低消费 {least} 元/桌，当前预算合计 {people * budget:.0f} 元不足，可能需补差价。")
            else:
                notes.append("该店提供包间，包间需在预订时确认。")
        else:
            warnings.append("该店没有包间，需调整为大厅拼桌。")
    if rid == "R01" and meal == "lunch":
        notes.append("凭学生证周一至周四午市九折，酒水除外。")
    if rid == "R03":
        notes.append("每周一设备检修，17:00 开始营业。")
    if rid == "R12":
        notes.append("冬季 11 月至次年 2 月 16:00 开始营业。")
    menu_items = [r["dish"] for r in conn.execute(
        "SELECT dish FROM menu WHERE restaurant_id=?", (rid,))]
    for item_name in avoid:
        if any(item_name in dish for dish in menu_items):
            warnings.append(f"菜单含「{item_name}」相关菜品，点单前需向门店确认配料。")
    return {"ok": True, "restaurant": item, "warnings": warnings, "notes": notes,
            "menu": menu_items}


TOOL_SCHEMAS = [
    {
        "name": "filter_restaurants",
        "description": "按人数、人均预算、距离、营业时段、口味等硬条件过滤门店，返回候选与被排除原因。",
        "parameters": {
            "type": "object",
            "properties": {
                "people": {"type": "integer", "description": "用餐人数"},
                "budget": {"type": "number", "description": "人均预算（元）"},
                "max_km": {"type": "number", "description": "距学校最大公里数"},
                "meal": {"type": "string", "enum": list(MEAL_WINDOWS)},
                "tastes": {"type": "array", "items": {"type": "string"}},
                "want_private": {"type": "boolean"},
                "exclude_ids": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["people"],
        },
    },
    {
        "name": "search_kb",
        "description": "检索知识库，返回带来源、定位、版本的证据片段。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "top_k": {"type": "integer"},
                "doc_types": {"type": "array", "items": {"type": "string",
                                                         "enum": ["restaurant", "menu", "review", "policy"]}},
                "restaurant_ids": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["query"],
        },
    },
    {
        "name": "check_feasibility",
        "description": "校验单店可执行性：容量、预订、包间最低消费、优惠、过敏原与营业调整。",
        "parameters": {
            "type": "object",
            "properties": {
                "restaurant_id": {"type": "string"},
                "people": {"type": "integer"},
                "budget": {"type": "number"},
                "want_private": {"type": "boolean"},
                "meal": {"type": "string", "enum": list(MEAL_WINDOWS)},
                "avoid": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["restaurant_id"],
        },
    },
]

TOOL_MAP = {
    "filter_restaurants": filter_restaurants,
    "search_kb": search_kb,
    "check_feasibility": check_feasibility,
}


def run_tool(conn, name, args):
    func = TOOL_MAP.get(name)
    if not func:
        return {"ok": False, "error": f"未知工具 {name}"}
    try:
        return func(conn, args or {})
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": f"参数错误：{exc}"}