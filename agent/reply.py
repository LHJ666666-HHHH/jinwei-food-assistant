"""答案组织：把结构化候选、证据与校验结果拼成"结论—依据—限制"。

引用编号由后端统一分配并校验：模型只能引用真实存在的 E 编号，
出现不存在的编号会被剔除，避免"看起来有依据"的伪引用。
"""
import re

from . import prompts


def merge_evidence(*groups):
    """按 chunk_id 去重并重新编号，保证一次回答内 E 编号连续且唯一。"""
    seen, merged = set(), []
    for group in groups:
        for item in group or []:
            if item["chunk_id"] in seen:
                continue
            seen.add(item["chunk_id"])
            merged.append(dict(item))
    for index, item in enumerate(merged, 1):
        item["evidence_id"] = f"E{index}"
    return merged


TYPE_PRIORITY = {"restaurant": 0, "menu": 1, "review": 2, "policy": 3}


def citations_for(evidence, rid, limit=2, types=None):
    """按资料类型优先级取引用：门店档案 > 菜单 > 评价 > 规则。"""
    items = [item for item in evidence if item.get("restaurant_id") == rid]
    if types:
        items = [item for item in items if item["doc_type"] in types]
    items.sort(key=lambda item: TYPE_PRIORITY.get(item["doc_type"], 9))
    return "".join(f"[{item['evidence_id']}]" for item in items[:limit])


def policy_citations(evidence, keywords, limit=1):
    ids = []
    for item in evidence:
        if item.get("doc_type") == "policy" and any(k in item["text"] for k in keywords):
            ids.append(item["evidence_id"])
    return "".join(f"[{i}]" for i in ids[:limit])


def validate_citations(text, evidence):
    """剔除不存在的引用编号，返回（修正后文本，非法编号列表）。"""
    valid = {item["evidence_id"] for item in evidence}
    found = re.findall(r"\[(E\d+)\]", text)
    illegal = [i for i in found if i not in valid]
    for bad in set(illegal):
        text = text.replace(f"[{bad}]", "")
    return text, sorted(set(illegal))


def kb_footer(kb_info):
    return (f"说明｜依据知识库 {kb_info['version']}（{kb_info['documents']} 个文档 / "
            f"{kb_info['chunks']} 个片段），资料为课程模拟数据，价格与营业时间以门店当日为准。")


def ask(gaps):
    labels = {"people": "一共几个人", "budget": "人均预算大概多少"}
    body = "；".join(labels.get(g, g) for g in gaps)
    head = "还需要确认一个关键条件。" if len(gaps) == 1 else "还差两个关键条件，补齐后就能直接给出门店和理由。"
    return (
        f"结论｜{head}\n"
        f"需要确认｜{body}。\n"
        "示例｜“6 人聚餐，人均 60，学校附近，晚上去”。"
    )


def out_of_scope():
    return (f"结论｜{prompts.OUT_OF_SCOPE}\n"
            "可以问我｜“6 人聚餐人均 60 去哪家”“团泊小馆几点关门”“有没有包间”“人均 30 能吃啥”。")


def recommend(state, candidates, evidence, feasibility, kb_info, scene_note=""):
    top = candidates[:2]
    names = "、".join(f"{c['name']}" for c in top)
    head = (f"按「{state.get('people')} 人 · 人均 {state.get('budget'):.0f} 元 · "
            f"{state.get('max_km'):g} 公里内」条件，推荐 {names}。")
    lines = ["结论｜" + head, "依据｜"]
    for index, item in enumerate(top, 1):
        cite = citations_for(evidence, item["id"])
        lines.append(f"{index}. {item['name']}（{item['category']}）｜人均 {item['avg_price']:.0f} 元，"
                     f"距学校 {item['distance_km']} 公里，可容纳 {item['capacity']} 人，"
                     f"营业 {item['open_hour']}—{item['close_hour']} {cite}")
        dishes = [d for d in item.get("signature_dishes", [])][:2]
        if dishes:
            dish_cite = citations_for(evidence, item["id"], limit=1, types=["menu"]) or cite
            lines.append(f"   · 招牌菜：{'、'.join(dishes)} {dish_cite}")
        if item.get("reasons"):
            lines.append("   · " + "；".join(item["reasons"][:3]))
        checks = (feasibility or {}).get(item["id"], {})
        for note in checks.get("notes", [])[:1]:
            lines.append(f"   · {note} {policy_citations(evidence, ['预订', '包间', '优惠', '检修'], 1)}")
        for warning in checks.get("warnings", [])[:1]:
            lines.append(f"   · 注意：{warning} {policy_citations(evidence, ['包间', '最低消费'], 1)}")
    limit_text = (f"价格与营业时间是 2026-11 的快照，人均会随点菜浮动；"
                  f"6 人及以上建议提前 1 天预订 {policy_citations(evidence, ['预订'], 1)}。"
                  if state.get("people", 0) >= 6 else
                  f"价格与营业时间是 2026-11 的快照，人均会随点菜浮动 "
                  f"{policy_citations(evidence, ['价格'], 1)}。")
    lines.append("限制｜" + limit_text.replace(" 。", "。").replace("  ", " "))
    if scene_note:
        lines.append("补充｜" + scene_note)
    lines.append(kb_footer(kb_info))
    return "\n".join(lines)


def no_match(state, result, evidence, kb_info):
    crit = result.get("criteria", {})
    crit_text = f"{crit.get('people')} 人、人均 {crit.get('budget') or 0:.0f} 元、{crit.get('max_km'):g} 公里内"
    excluded = result.get("excluded", [])
    near = [e for e in excluded if e.get("near_miss")][:2]
    lines = [
        f"结论｜在「{crit_text}」条件下没有完全匹配的门店，共检查 {crit.get('checked', 12)} 家，全部被硬条件排除。",
        "最接近的选项｜",
    ]
    if near:
        for index, item in enumerate(near, 1):
            lines.append(f"{index}. {item['name']}（人均 {item['avg_price']:.0f} 元，距学校 {item['distance_km']} 公里）——"
                         f"{item['detail']}，只能作为放宽条件后的备选。")
    else:
        lines.append("（没有接近条件的门店，需要调整预算或距离。）")
    lines.append("可调整｜" + _suggestions(excluded, crit))
    lines.append(kb_footer(kb_info))
    return "\n".join(lines)


def _suggestions(excluded, crit):
    """按被排除的具体原因给调整建议，而不是笼统地说"放宽条件"。"""
    from .tools import TASTE_ALIASES

    tastes = crit.get("tastes") or []

    def taste_ok(item):
        haystack = (item.get("category") or "") + "," + ",".join(item.get("tags") or [])
        return any(alias in haystack for taste in tastes
                   for alias in TASTE_ALIASES.get(taste, (taste,)))

    tips = []
    over_budget = [e for e in excluded if "预算" in e["detail"]]
    if over_budget:
        pool = [e for e in over_budget if taste_ok(e)] if tastes else over_budget
        if pool:
            pick = min(pool, key=lambda e: e["avg_price"])
            tips.append(f"人均预算放宽到 {pick['avg_price']:.0f} 元可纳入「{pick['name']}」"
                        f"（{pick.get('category') or '餐饮'}，{pick['distance_km']:g} 公里）")
        else:
            pick = min(over_budget, key=lambda e: e["avg_price"])
            tips.append(f"同价位没有对口的{'/'.join(tastes)}味门店，"
                        f"先把口味放宽才能纳入人均 {pick['avg_price']:.0f} 元的「{pick['name']}」")
    too_far = [e for e in excluded if "公里" in e["detail"]]
    if too_far:
        nearest = min(too_far, key=lambda e: e["distance_km"])
        tips.append(f"距离放宽到 {nearest['distance_km']:g} 公里可纳入「{nearest['name']}」")
    other_taste = [e for e in excluded if "口味" in e["detail"] or "品类" in e["detail"]]
    if other_taste and not over_budget and not too_far:
        names = "、".join(e["name"] for e in other_taste[:2])
        tips.append(f"去掉口味限制后还有 {names} 可选")
    closed = [e for e in excluded if "营业时间" in e["detail"]]
    if closed:
        tips.append("部分门店只做早餐或午市，换到对应时段再查更准")
    if not tips:
        tips.append("先提高人均预算或扩大距离范围，我再按同一套硬条件重算")
    return "；".join(tips) + "。"


def stop(message, kb_info=None):
    text = f"结论｜{message}\n限制｜没有足够证据时我不会猜测门店信息。"
    if kb_info:
        text += "\n" + kb_footer(kb_info)
    return text


def lookup_restaurant(question, item, evidence, kb_info):
    """门店事实问答：只回答知识库里有字段，其余明确写"未收录"。"""
    name = item["name"]
    cite = citations_for(evidence, item["id"], limit=2)
    menu_cite = citations_for(evidence, item["id"], limit=1, types=["menu"])
    tags = item.get("tags", [])
    dishes = item.get("dishes", [])
    asks = {
        "hours": any(k in question for k in ("几点", "关门", "开门", "营业", "打烊", "时间")),
        "price": any(k in question for k in ("多少钱", "人均", "贵", "便宜", "价位", "预算")),
        "where": any(k in question for k in ("在哪", "地址", "怎么走", "位置", "远不远")),
        "menu": any(k in question for k in ("菜单", "招牌", "吃什么", "推荐菜", "有什么菜")),
        "private": any(k in question for k in ("包间", "包厢")),
        "discount": any(k in question for k in ("优惠", "学生", "折扣", "便宜点")),
    }
    if asks["hours"]:
        head = f"{name}的营业时间是 {item['open_hour']}—{item['close_hour']}（课程模拟数据快照）。"
    elif asks["price"]:
        head = f"{name}的人均约 {item['avg_price']:.0f} 元，是知识库里的门店快照值。"
    elif asks["where"]:
        head = f"{name} 位于{item['district']}{item['address']}，距学校约 {item['distance_km']} 公里。"
    elif asks["menu"]:
        head = f"{name}的招牌菜：" + ("、".join(dishes) if dishes else "菜单资料未覆盖") + "。"
    elif asks["private"]:
        head = (f"{name} 提供包间，包间需预订时确认。" if "包间" in tags
                else f"{name} 没有包间，只能坐大厅。")
    elif asks["discount"]:
        head = (f"{name} 有学生优惠：凭学生证周一至周四午市九折，酒水除外。" if item["id"] == "R01"
                else f"{name} 暂无学生优惠记录。")
    else:
        head = (f"{name}：人均 {item['avg_price']:.0f} 元，距学校 {item['distance_km']} 公里，"
                f"营业 {item['open_hour']}—{item['close_hour']}。")
    lines = [f"结论｜{head}", "依据｜",
             f"1. 门店档案：{item['category']}，{item['address']}，可容纳 {item['capacity']} 人，"
             f"标签 {('、'.join(tags) or '无')} {cite}"]
    if dishes:
        lines.append(f"2. 菜单价格：{'、'.join(dishes)} {menu_cite}")
    extras = []
    if item["capacity"] >= 6:
        extras.append("6 人及以上建议提前 1 天预订 " + policy_citations(evidence, ["预订"]))
    if "包间" in tags:
        least = {"R01": 300, "R04": 500, "R06": 600, "R10": 400}.get(item["id"])
        if least:
            extras.append(f"包间最低消费 {least} 元/桌 " + policy_citations(evidence, ["最低消费"]))
    if extras:
        lines.append("补充｜" + "；".join(extras) + "。")
    lines.append(f"限制｜资料快照 {item['updated_at']}，节假日营业时间以门店公告为准；"
                 "知识库未收录电话与实时排队情况。")
    lines.append(kb_footer(kb_info))
    return "\n".join(lines)


def lookup_general(question, evidence, kb_info, matches):
    """没有指定门店时的常识型问答，例如"哪家有包间""谁家人均最低"。"""
    if matches:
        names = "、".join(f"{m['name']}（人均 {m['avg_price']:.0f} 元）" for m in matches[:4])
        head = f"知识库中符合这条线索的门店有 {len(matches)} 家：{names}。"
    else:
        head = "知识库没有找到与这条线索直接对应的门店记录。"
    lines = [f"结论｜{head}", "依据｜"]
    for index, item in enumerate(evidence[:3], 1):
        lines.append(f"{index}. {item['title']}｜{item['location']}：{item['text'][:80]}… [{item['evidence_id']}]")
    if not evidence:
        lines.append("（没有检索到可用片段，未作推断。）")
    lines.append("限制｜以上仅覆盖知识库收录的门店与规则，未收录的门店不在比较范围内。")
    lines.append(kb_footer(kb_info))
    return "\n".join(lines)
