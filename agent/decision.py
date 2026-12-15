"""决策模块：任务判断 → 工具调用 → 观察结果 → 再决策 → 作答。

两种执行方式共用同一套工具与校验：
- LLM 模式：模型输出 JSON 动作（R1），后端执行工具并把结果回灌；
- 规则模式：未配置模型时，用同样的工具序列完成决策，保证可离线演示。
两条链路的答案都由后端统一组织引用，模型不能绕过证据直接编造。
"""
import json
import time

from . import config, kb, llm, prompts, reply, retriever, state as state_mod, tools

FOOD_WORDS = (
    "吃", "饭", "餐", "店", "馆", "菜", "面", "粉", "粥", "烧烤", "火锅", "烤鱼", "咖啡",
    "人均", "预算", "聚餐", "包间", "营业", "关门", "开门", "菜单", "招牌", "学生", "优惠",
    "外卖", "夜宵", "早饭", "午饭", "晚饭", "食堂", "好饿", "饿了", "推荐", "聚餐",
)

LOOKUP_PATTERNS = (
    "几点", "营业时间", "打烊", "关门", "开门", "地址", "在哪", "怎么走", "电话", "停车",
    "过敏", "优惠", "折扣", "有没有包间", "有包间吗", "包间最低", "菜单", "招牌菜",
    "推荐菜", "有什么菜", "人均多少", "多少钱", "贵不贵", "哪个近", "谁家", "哪家",
)


def is_food_related(text):
    return any(word in text for word in FOOD_WORDS)


def is_lookup(text, conn):
    """判断是不是"查门店事实"而不是"要推荐"：查事实不应强制追问预算。"""
    if any(pattern in text for pattern in LOOKUP_PATTERNS):
        return True
    return _match_restaurant(text, conn) is not None


def _match_restaurant(text, conn):
    rows = conn.execute("SELECT * FROM restaurants WHERE valid=1").fetchall()
    for row in rows:
        if row["name"] in text:
            return row
    for row in rows:
        core = row["name"].replace("小馆", "").replace("铺", "").replace("店", "")
        if len(core) >= 2 and core in text:
            return row
    return None


def _signature_dishes(conn, rid, limit=2):
    rows = conn.execute(
        "SELECT dish, price FROM menu WHERE restaurant_id=? AND is_signature=1 LIMIT ?",
        (rid, limit)).fetchall()
    return [f"{row['dish']} {row['price']:.0f} 元" for row in rows]


def _candidate_view(conn, candidates, limit=3):
    """给候选补上招牌菜，供回答里的"依据"使用。"""
    view = []
    for item in candidates[:limit]:
        row = dict(item)
        row["signature_dishes"] = _signature_dishes(conn, item["id"])
        view.append(row)
    return view


def _record(trace, step, tool_name, args, summary, started):
    trace.append({
        "step": step,
        "tool": tool_name,
        "args": args,
        "summary": summary,
        "ms": round((time.perf_counter() - started) * 1000, 1),
    })


def _cards(candidates, feasibility, evidence, limit=3):
    """前端推荐卡片：字段与证据编号一一对应，方便点击回看原文。"""
    cards = []
    for item in candidates[:limit]:
        checks = (feasibility or {}).get(item["id"], {})
        cards.append({
            "id": item["id"],
            "name": item["name"],
            "category": item["category"],
            "district": item["district"],
            "avg_price": item["avg_price"],
            "distance_km": item["distance_km"],
            "capacity": item["capacity"],
            "open_hour": item["open_hour"],
            "close_hour": item["close_hour"],
            "tags": item.get("tags", []),
            "rating": item.get("rating"),
            "updated_at": item.get("updated_at"),
            "dishes": item.get("signature_dishes", [])[:3],
            "reasons": item.get("reasons", [])[:3],
            "warnings": checks.get("warnings", [])[:2],
            "notes": checks.get("notes", [])[:2],
            "citations": [e["evidence_id"] for e in evidence if e.get("restaurant_id") == item["id"]][:3],
        })
    return cards


def _filter_summary(result):
    if not result.get("ok"):
        return f"工具失败：{result.get('error')}"
    return (f"{result['count']} 家匹配；排除 {len(result.get('excluded', []))} 家"
            f"（示例：{result.get('excluded', [{}])[0].get('detail', '无')}）")


def _search_summary(result):
    if not result.get("ok"):
        return f"检索失败：{result.get('error')}"
    return f"命中 {result['count']} 条证据"


def run_turn(conn, session_id, message, planner="auto"):
    started_all = time.perf_counter()
    message = (message or "").strip()
    state, ask_rounds, turns = state_mod.load(conn, session_id)
    found, _ = state_mod.extract(message, state)
    state = state_mod.merge(state, found)
    trace = []
    modes = llm.status()

    def finish(answer, status, evidence=None, citations=None, notice="", cards=None):
        state_mod.save(conn, session_id, state, ask_rounds, turns + 1)
        answer, illegal = reply.validate_citations(answer, evidence or [])
        return {
            "answer": answer,
            "status": status,
            "cards": cards or [],
            "evidence": evidence or [],
            "trace": trace,
            "state": state,
            "state_summary": state_mod.summary(state),
            "kb": kb.stats(conn),
            "planner": {"mode": "llm" if modes["configured"] and planner != "rule" else "rule",
                        "notice": notice or modes["hint"]},
            "citations": {"total": len([c for c in (evidence or []) if c]),
                          "illegal": illegal or (citations or [])},
            "elapsed_ms": round((time.perf_counter() - started_all) * 1000, 1),
        }

    if not message:
        return finish(reply.stop("请输入问题，例如：6 人聚餐，人均 60，学校附近。"), "stop")

    if not is_food_related(message) and not found and not state.get("people"):
        return finish(reply.out_of_scope(), "out_of_scope")

    gaps = state_mod.missing(state)
    if gaps and is_lookup(message, conn):
        return _lookup(conn, message, state, trace, finish)
    if gaps and ask_rounds < config.MAX_ASK_ROUNDS:
        ask_rounds += 1
        trace.append({"step": 0, "tool": "ask", "args": {"gaps": gaps},
                      "summary": "缺少关键条件，先追问", "ms": 0})
        return finish(reply.ask(gaps), "ask")
    if gaps:
        if not state.get("people"):
            state["people"] = config.DEFAULT_PEOPLE
            state["notes"].append("人数未确认，按 2 人估算")
        if not state.get("budget"):
            state["budget"] = 70.0
            state["notes"].append("预算未确认，按人均 70 元估算")
        trace.append({"step": 0, "tool": "default", "args": {"gaps": gaps},
                      "summary": "追问两次仍未补齐，使用保守默认值并明确标注", "ms": 0})

    if planner == "llm" and not modes["configured"]:
        planner = "rule"
    if planner in ("auto", "llm") and modes["configured"]:
        return _llm_loop(conn, state, message, trace, finish, ask_rounds, turns)
    return _rule_loop(conn, state, message, trace, finish, ask_rounds, turns)


def _lookup(conn, message, state, trace, finish):
    """门店事实问答：不追问预算，直接回答知识库里有的字段。"""
    row = _match_restaurant(message, conn)
    query = message + " 营业时间 人均 地址 包间 预订 优惠 菜单 招牌菜"
    started = time.perf_counter()
    ev = tools.run_tool(conn, "search_kb", {
        "query": query, "restaurant_ids": [row["id"]] if row else None, "top_k": 6})
    _record(trace, 1, "search_kb", {"query": query, "restaurant_ids": [row["id"]] if row else None},
            _search_summary(ev), started)
    policy_started = time.perf_counter()
    pol = tools.run_tool(conn, "search_kb", {
        "query": "预订 包间 最低消费 学生优惠 营业时间 过敏原",
        "doc_types": ["policy"], "top_k": 3})
    _record(trace, 2, "search_kb", {"doc_types": ["policy"]}, _search_summary(pol), policy_started)
    evidence = reply.merge_evidence(ev.get("evidence"), pol.get("evidence"))
    if not evidence:
        return finish(reply.stop("知识库里没有找到相关记录，我不作猜测。", kb.stats(conn)), "stop")

    if row:
        item = tools.get_restaurant(conn, row["id"])
        item["dishes"] = _signature_dishes(conn, item["id"], 3)
        answer = reply.lookup_restaurant(message, item, evidence, kb.stats(conn))
        card = _cards([{**item, "reasons": [f"人均 {item['avg_price']:.0f} 元",
                                            f"距学校 {item['distance_km']} 公里"],
                        "signature_dishes": item["dishes"], "tags": item["tags"]}], {}, evidence, 1)
        return finish(answer, "lookup", evidence, cards=card)

    rows = conn.execute("SELECT * FROM restaurants WHERE valid=1 ORDER BY avg_price").fetchall()
    items = [tools.row_to_restaurant(r) for r in rows]
    if "包间" in message or "包厢" in message:
        matches = [i for i in items if "包间" in i["tags"]]
    elif any(k in message for k in ("便宜", "最低", "省钱", "学生")):
        matches = [i for i in items if i["avg_price"] <= 40]
    elif any(k in message for k in ("近", "附近")):
        matches = [i for i in items if i["distance_km"] <= 3]
    else:
        matches = items[:4]
    answer = reply.lookup_general(message, evidence, kb.stats(conn), matches)
    return finish(answer, "lookup", evidence, cards=_cards(matches, {}, evidence, 2))


def _rule_loop(conn, state, message, trace, finish, ask_rounds, turns):
    args = {
        "people": state["people"], "budget": state["budget"], "max_km": state["max_km"],
        "meal": state.get("meal") or "dinner", "tastes": state.get("tastes", []),
        "want_private": state.get("want_private", False), "scene": state.get("scene"),
    }
    started = time.perf_counter()
    result = tools.run_tool(conn, "filter_restaurants", args)
    _record(trace, 1, "filter_restaurants", args, _filter_summary(result), started)

    policy_started = time.perf_counter()
    policy = tools.run_tool(conn, "search_kb", {
        "query": "预订 包间 最低消费 学生优惠 营业时间 过敏原",
        "doc_types": ["policy"], "top_k": 3})
    _record(trace, 2, "search_kb", {"doc_types": ["policy"]}, _search_summary(policy), policy_started)

    if not result.get("count"):
        result["criteria"]["checked"] = conn.execute(
            "SELECT COUNT(*) AS n FROM restaurants WHERE valid=1").fetchone()["n"]
        evidence = reply.merge_evidence(policy.get("evidence", []))
        return finish(reply.no_match(state, result, evidence, kb.stats(conn)), "no_match", evidence)
    if result.get("count") == 1 and state.get("people", 0) >= 12:
        state["notes"].append("大桌选择只有一家，建议同时准备一个备选")

    candidates = _candidate_view(conn, result["candidates"])
    ids = [c["id"] for c in candidates]
    query = " ".join(filter(None, [message, " ".join(c["name"] for c in candidates),
                                   "人均 营业时间 招牌菜 评价"]))
    search_started = time.perf_counter()
    detail = tools.run_tool(conn, "search_kb", {
        "query": query, "restaurant_ids": ids, "top_k": 12})
    _record(trace, 3, "search_kb", {"restaurant_ids": ids, "top_k": 12},
            _search_summary(detail), search_started)

    feasibility, feas_started = {}, time.perf_counter()
    for item in candidates[:2]:
        feasibility[item["id"]] = tools.run_tool(conn, "check_feasibility", {
            "restaurant_id": item["id"], "people": state["people"], "budget": state["budget"],
            "want_private": state.get("want_private", False), "meal": state.get("meal"),
            "avoid": state.get("avoid", [])})
    _record(trace, 4, "check_feasibility", {"restaurant_ids": [c["id"] for c in candidates[:2]]},
            f"校验 {len(feasibility)} 家，告警 {sum(len(v.get('warnings', [])) for v in feasibility.values())} 条",
            feas_started)

    evidence = reply.merge_evidence(detail.get("evidence"), policy.get("evidence"))
    answer = reply.recommend(state, candidates, evidence, feasibility, kb.stats(conn))
    return finish(answer, "recommend", evidence, cards=_cards(candidates, feasibility, evidence))


def _llm_loop(conn, state, message, trace, finish, ask_rounds, turns):
    """模型决策循环：模型选工具，后端执行并回灌，最多 4 次工具调用。"""
    history, result, evidence = [], None, []
    candidates, feasibility = [], {}
    notice = ""
    for step in range(1, config.MAX_TOOL_CALLS + 1):
        try:
            decision = llm.decide(state, message, history)
        except llm.LLMError as exc:
            notice = f"模型不可用（{exc}），已切换本地规则决策引擎。"
            trace.append({"step": step, "tool": "llm", "args": {}, "summary": notice, "ms": 0})
            return _rule_loop(conn, state, message, trace, finish, ask_rounds, turns)
        action = decision.get("action")
        if action == "ask":
            trace.append({"step": step, "tool": "ask", "args": {}, "summary": "模型判断缺少条件",
                          "ms": 0})
            return finish(reply.ask(state_mod.missing(state) or ["people"]), "ask")
        if action in ("answer", "stop"):
            trace.append({"step": step, "tool": action, "args": decision.get("arguments", {}),
                          "summary": decision.get("reason", "模型判断可以作答"), "ms": 0})
            break
        name = decision.get("tool")
        args = decision.get("arguments") or {}
        started = time.perf_counter()
        tool_result = tools.run_tool(conn, name, args)
        if name == "filter_restaurants":
            summary = _filter_summary(tool_result)
            result = tool_result
            candidates = _candidate_view(conn, tool_result.get("candidates", []))
        elif name == "search_kb":
            summary = _search_summary(tool_result)
            evidence = reply.merge_evidence(evidence, tool_result.get("evidence", []))
        else:
            summary = "校验完成" if tool_result.get("ok") else f"校验失败：{tool_result.get('error')}"
            if args.get("restaurant_id"):
                feasibility[args["restaurant_id"]] = tool_result
        _record(trace, step, name, args, summary, started)
        history.append({"step": step, "tool": name, "summary": summary})

    if result is None:
        fallback = tools.run_tool(conn, "filter_restaurants", {
            "people": state["people"], "budget": state["budget"], "max_km": state["max_km"],
            "meal": state.get("meal"), "tastes": state.get("tastes", []),
            "want_private": state.get("want_private", False), "scene": state.get("scene")})
        result = fallback
        candidates = _candidate_view(conn, fallback.get("candidates", []))
        trace.append({"step": len(trace) + 1, "tool": "filter_restaurants",
                      "args": {}, "summary": "模型未调用过滤工具，由后端补齐硬条件过滤", "ms": 0})

    if not candidates:
        result.setdefault("criteria", {})
        result["criteria"]["checked"] = conn.execute(
            "SELECT COUNT(*) AS n FROM restaurants WHERE valid=1").fetchone()["n"]
        return finish(reply.no_match(state, result, evidence, kb.stats(conn)), "no_match", evidence)

    if not evidence:
        ev = tools.run_tool(conn, "search_kb", {
            "query": message + " 人均 营业时间 招牌菜", "restaurant_ids": [c["id"] for c in candidates],
            "top_k": 8})
        evidence = reply.merge_evidence(ev.get("evidence", []))
    draft = reply.recommend(state, candidates, evidence, feasibility, kb.stats(conn))
    try:
        polished = llm.polish_answer(message, state, evidence, draft)
        polished, illegal = reply.validate_citations(polished, evidence)
        if "[E1]" in polished or not evidence:
            return finish(polished, "recommend", evidence, illegal,
                          cards=_cards(candidates, feasibility, evidence))
    except llm.LLMError as exc:
        notice = f"模型作答失败（{exc}），已使用后端模板作答。"
    return finish(draft, "recommend", evidence, notice=notice or "模型决策 + 后端模板作答",
                  cards=_cards(candidates, feasibility, evidence))