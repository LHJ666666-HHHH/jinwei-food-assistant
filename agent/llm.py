"""模型适配器：OpenAI 兼容接口（默认智谱 GLM-4-Flash）。

未配置 GLM_API_KEY 时不发起任何网络请求，直接由本地规则决策引擎接管，
前端会显式显示"未配置模型"状态，避免把规则逻辑伪装成模型输出。
"""
import json
import socket
import time
from urllib import error, request

from . import config, prompts


class LLMError(Exception):
    def __init__(self, message, status=502):
        self.status = status
        super().__init__(message)


def available():
    return bool(config.LLM_KEY)


def status():
    return {
        "configured": available(),
        "model": config.LLM_MODEL if available() else None,
        "provider": "OpenAI 兼容接口" if available() else "本地规则决策引擎",
        "hint": "" if available() else "后端未配置 GLM_API_KEY，当前由本地规则决策引擎完成同一套工具调用流程。",
    }


def chat(messages, temperature=0.2, max_tokens=700):
    if not available():
        raise LLMError("未配置模型密钥", 503)
    body = json.dumps({
        "model": config.LLM_MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }).encode("utf-8")
    req = request.Request(config.LLM_BASE, data=body, method="POST", headers={
        "Authorization": "Bearer " + config.LLM_KEY,
        "Content-Type": "application/json",
    })
    try:
        with request.urlopen(req, timeout=config.LLM_TIMEOUT) as response:
            raw = response.read(262145)
        data = json.loads(raw)
        content = data["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise LLMError("模型返回空内容")
        return content.strip()[:6000]
    except error.HTTPError as exc:
        if exc.code == 401:
            raise LLMError("模型认证失败（401），请检查后端密钥", 502) from None
        if exc.code == 429:
            raise LLMError("模型限流或额度不足（429），请稍后重试", 503) from None
        raise LLMError(f"模型上游 HTTP {exc.code}", 502) from None
    except (TimeoutError, socket.timeout):
        raise LLMError("模型请求超时", 504) from None
    except error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise LLMError("模型请求超时", 504) from None
        raise LLMError("无法连接模型服务", 502) from None
    except (ValueError, KeyError, IndexError, TypeError):
        raise LLMError("模型返回格式异常") from None


def parse_json(text):
    """从模型输出中提取 JSON；容忍 ```json 包裹与前后缀说明。"""
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("未找到 JSON 对象")
    return json.loads(text[start:end + 1])


def decide(state, question, tool_history):
    """R1：让模型输出下一步动作，失败时抛 LLMError 由调用方降级。"""
    history_text = "\n".join(
        f"- 第{item['step']}步 {item['tool']}：{item['summary']}" for item in tool_history) or "（尚未调用工具）"
    messages = [
        {"role": "system", "content": prompts.R1_PLANNER},
        {"role": "user", "content": (
            f"<会话状态>{json.dumps(state, ensure_ascii=False)}</会话状态>\n"
            f"<已调用工具>{history_text}</已调用工具>\n"
            f"<用户问题>{question}</用户问题>")},
    ]
    raw = chat(messages, temperature=0.1, max_tokens=400)
    try:
        data = parse_json(raw)
    except ValueError:
        raw = chat([{"role": "system", "content": prompts.R3_REPAIR},
                    {"role": "user", "content": raw}], temperature=0, max_tokens=300)
        data = parse_json(raw)
    if not isinstance(data, dict) or data.get("action") not in ("ask", "tool", "answer", "stop"):
        raise LLMError("模型决策字段不合法")
    if data["action"] == "tool" and data.get("tool") not in (
            "filter_restaurants", "search_kb", "check_feasibility"):
        raise LLMError("模型选择了不存在的工具")
    return data


def polish_answer(question, state, evidence, draft):
    """R2：让模型在给定证据内润色答案；失败时返回 None 由后端兜底。"""
    evidence_text = "\n".join(
        f"[{item['evidence_id']}] {item['title']}｜{item['location']}｜v{item['version'].lstrip('v')}"
        f"｜{item['text'][:220]}" for item in evidence) or "（无可用证据）"
    messages = [
        {"role": "system", "content": prompts.R2_ANSWER},
        {"role": "user", "content": (
            f"<会话状态>{json.dumps(state, ensure_ascii=False)}</会话状态>\n"
            f"<证据>\n{evidence_text}\n</证据>\n"
            f"<参考草稿>{draft}</参考草稿>\n"
            f"<用户问题>{question}</用户问题>")},
    ]
    return chat(messages, temperature=0.3, max_tokens=600)


def timed(fn, *args, **kwargs):
    start = time.perf_counter()
    result = fn(*args, **kwargs)
    return result, round((time.perf_counter() - start) * 1000, 1)