"""对话状态与约束抽取：把口语化的说法转成可过滤的结构化条件。

"学生党、聚餐、离学校近" → 人均预算、人数、距离上限；
缺失关键条件时由决策模块追问，而不是用默认值硬猜。
"""
import json
import re

from .text import normalize

TASTE_WORDS = {
    "辣": ("辣", "川菜", "火锅", "麻辣", "水煮"),
    "清淡": ("清淡", "不辣", "少油", "粥"),
    "甜": ("甜", "甜品"),
    "面食": ("面", "面馆", "板面"),
    "烧烤": ("烧烤", "串"),
    "火锅": ("火锅",),
    "海鲜": ("海鲜", "鱼", "虾"),
    "素食": ("素", "吃草", "沙拉"),
    "咖啡": ("咖啡", "自习"),
    "家常菜": ("家常", "炒菜"),
}

AVOID_WORDS = ("花生", "坚果", "海鲜", "香菜", "辣", "牛肉", "猪肉", "酒")

SCENE_WORDS = {
    "聚餐": ("聚餐", "聚会", "社团", "宿舍", "班级", "一起", "团建"),
    "请客": ("请客", "招待", "商务", "有面子"),
    "约会": ("约会", "对象", "女朋友", "男朋友", "安静"),
    "一人食": ("一个人", "一人", "自己吃", "单人"),
    "自习": ("自习", "学习", "写作业", "看书"),
}

MEAL_WORDS = {
    "breakfast": ("早饭", "早餐", "早上"),
    "lunch": ("中午", "午饭", "午餐", "午市"),
    "dinner": ("晚上", "晚饭", "晚餐", "今晚"),
    "nightsnack": ("夜宵", "宵夜", "半夜"),
}


def _first_int(pattern, text):
    match = re.search(pattern, text)
    return int(match.group(1)) if match else None


CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
             "六": 6, "七": 7, "八": 8, "九": 9}


def cn_to_int(text):
    """把"两/六/十二/二十"等中文数字转成整数，支持 1—99。"""
    if not text:
        return None
    if "十" in text:
        left, _, right = text.partition("十")
        tens = CN_DIGITS.get(left, 1) if left else 1
        ones = CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    return CN_DIGITS.get(text)


def _people_count(raw):
    """人数：优先阿拉伯数字，其次中文数字（"两个人""六位"）。"""
    match = re.search(r"(\d+)\s*(?:个|位|名)?\s*(?:人|个人|同学)", raw)
    if match:
        return int(match.group(1))
    match = re.search(r"([一二两三四五六七八九十]{1,2})\s*(?:个|位|名)?\s*(?:人|个人|同学)", raw)
    if match:
        return cn_to_int(match.group(1))
    return None


def extract(text, state=None):
    """从一句话里抽取约束，返回 (新约束字典, 命中的原文片段)。"""
    raw = normalize(text)
    found, hits = {}, []

    people = _people_count(raw)
    if people and 1 <= people <= 200:
        found["people"] = people
        hits.append(f"人数={people}")

    budget = None
    total_hint = any(word in raw for word in ("总预算", "一共", "总共", "合计"))
    per_person = re.search(r"(?:人均|每人|每个人|AA)\s*(\d+)", raw)
    money = re.search(r"(\d+)\s*(?:元|块钱|块)", raw)
    if per_person:
        budget = int(per_person.group(1))
    elif money:
        budget = int(money.group(1))
        if total_hint and people:
            budget = max(1, round(budget / people))
        elif total_hint and not people:
            found["_total_budget"] = budget
            budget = None
    elif "预算" in raw:
        loose = re.search(r"预算\s*(?:在|大概|差不多)?\s*(\d+)", raw)
        if loose:
            budget = int(loose.group(1))
    if budget and 5 <= budget <= 5000:
        found["budget"] = float(budget)
        hits.append(f"人均预算={budget}")

    distance = None
    km = re.search(r"(\d+(?:\.\d+)?)\s*(?:公里|km|千米)", raw)
    if km:
        distance = float(km.group(1))
    elif any(word in raw for word in ("寝室", "宿舍楼下", "校门口", "学校附近", "学校周边", "附近", "走路", "步行")):
        distance = 1.5
    elif "骑车" in raw or "单车" in raw:
        distance = 3.0
    elif any(word in raw for word in ("市区", "和平区", "南开区", "河西区", "滨江道")):
        distance = 35.0
    if distance:
        found["max_km"] = distance
        hits.append(f"距离≤{distance:g}公里")

    tastes = [name for name, words in TASTE_WORDS.items() if any(w in raw for w in words)]
    tastes = [t for t in tastes if not (t == "辣" and "不辣" in raw)]
    if tastes:
        found["tastes"] = tastes
        hits.append("口味=" + "/".join(tastes))

    if any(word in raw for word in ("包间", "包厢", "独立", "安静")):
        found["want_private"] = True
        hits.append("需要包间/安静")

    scene = next((name for name, words in SCENE_WORDS.items() if any(w in raw for w in words)), None)
    if scene:
        found["scene"] = scene
        hits.append(f"场景={scene}")

    meal = next((name for name, words in MEAL_WORDS.items() if any(w in raw for w in words)), None)
    if meal:
        found["meal"] = meal
        hits.append(f"时段={meal}")

    avoid = [w for w in AVOID_WORDS if re.search(rf"(?:不吃|忌口|过敏|不能吃)[^，。]{0,6}{w}", raw)]
    if avoid:
        found["avoid"] = avoid
        hits.append("忌口=" + "/".join(avoid))

    return found, hits


def new_state():
    return {
        "people": None,
        "budget": None,
        "max_km": None,
        "tastes": [],
        "scene": None,
        "meal": "dinner",
        "want_private": False,
        "avoid": [],
        "asked": [],
        "notes": [],
    }


def merge(state, found):
    state = dict(state or new_state())
    state.setdefault("tastes", [])
    state.setdefault("avoid", [])
    state.setdefault("asked", [])
    state.setdefault("notes", [])
    for key, value in found.items():
        if key.startswith("_"):
            continue
        if key == "tastes":
            merged = list(dict.fromkeys(state.get("tastes", []) + value))
            state["tastes"] = merged
        elif key == "avoid":
            state["avoid"] = list(dict.fromkeys(state.get("avoid", []) + value))
        elif value not in (None, "", []):
            state[key] = value
    if state.get("max_km") is None:
        state["max_km"] = 3.0
    return state


def missing(state):
    """返回仍缺失的关键条件（只追问真正影响硬过滤的字段）。"""
    gaps = []
    if not state.get("people"):
        gaps.append("people")
    if not state.get("budget"):
        gaps.append("budget")
    return gaps


def ask_text(state, gaps):
    labels = {"people": "一共几个人", "budget": "人均预算大概多少"}
    parts = [f"{labels[g]}？" for g in gaps if g in labels]
    if "budget" in gaps and "people" in gaps:
        return "为了给出可直接执行的推荐，还需要确认两件事：" + "".join(parts) + "（比如“6人，人均60”）"
    return "还需要确认一下：" + "".join(parts)


def summary(state):
    """把状态转成一句人话，前端用于展示"已确认条件"。"""
    bits = []
    if state.get("people"):
        bits.append(f"{state['people']} 人")
    if state.get("budget"):
        bits.append(f"人均 {state['budget']:.0f} 元")
    if state.get("max_km"):
        bits.append(f"{state['max_km']:g} 公里内")
    if state.get("meal"):
        bits.append({"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐",
                     "nightsnack": "夜宵"}.get(state["meal"], "晚餐"))
    if state.get("tastes"):
        bits.append("口味 " + "、".join(state["tastes"]))
    if state.get("want_private"):
        bits.append("要包间")
    return "｜".join(bits)


def load(conn, session_id):
    row = conn.execute("SELECT state, ask_rounds, turns FROM sessions WHERE session_id=?",
                       (session_id,)).fetchone()
    if not row:
        return new_state(), 0, 0
    try:
        state = json.loads(row["state"])
    except (ValueError, TypeError):
        state = new_state()
    return state, row["ask_rounds"], row["turns"]


def save(conn, session_id, state, ask_rounds, turns):
    conn.execute(
        "INSERT INTO sessions(session_id, state, ask_rounds, turns, updated_at) VALUES(?,?,?,?,datetime('now','localtime')) "
        "ON CONFLICT(session_id) DO UPDATE SET state=excluded.state, ask_rounds=excluded.ask_rounds, "
        "turns=excluded.turns, updated_at=excluded.updated_at",
        (session_id, json.dumps(state, ensure_ascii=False), ask_rounds, turns))
    conn.commit()