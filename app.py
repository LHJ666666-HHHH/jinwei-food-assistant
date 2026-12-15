"""HTTP 服务：仅标准库实现，默认只监听本机 127.0.0.1。

接口
GET  /                        前端页面
GET  /api/bootstrap           应用信息、知识库状态、模型状态
POST /api/chat                {"message": "...", "session_id": "..."}
POST /api/reset               清空当前会话状态
GET  /api/evidence?id=        按片段 ID 取当前有效原文
GET  /api/docs                资料列表
POST /api/admin/update        更新门店字段（价格/容量/营业时间）
POST /api/admin/delete        删除文档（软删除，旧引用立即失效）
POST /api/admin/restore       恢复文档
POST /api/admin/rebuild       重建索引
GET  /api/evaluation          验收用例结果
"""
import argparse
import json
import os
import socket
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from agent import config, decision, kb, llm, retriever

MAX_BODY = 64 * 1024
MAX_INPUT = 500
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/style.css": ("style.css", "text/css; charset=utf-8"),
}
EVAL_PATH = config.BASE_DIR / "evaluation" / "results.json"


class ApiError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message
        super().__init__(message)


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def bootstrap(conn):
    return {
        "app": {"name": config.APP_NAME, "subtitle": config.APP_SUBTITLE},
        "kb": kb.stats(conn),
        "planner": llm.status(),
        "samples": [
            "6 人聚餐，人均 60，学校附近，晚上去",
            "人均 30，两个人，想吃面",
            "有没有包间？6 个人，人均 70",
            "团泊小馆几点关门？",
            "人均 25，3 公里内，要辣的",
        ],
        "evaluation": load_evaluation(),
    }


def load_evaluation():
    if not EVAL_PATH.exists():
        return None
    try:
        return json.loads(EVAL_PATH.read_text(encoding="utf-8"))
    except ValueError:
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "FoodAgent/1.0"

    def log_message(self, fmt, *args):
        print("[%s] %s" % (self.log_date_time_string(), fmt % args), flush=True)

    # ---------------- 基础工具 ----------------
    def send_data(self, status, data, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, status, value):
        self.send_data(status, json_bytes(value), "application/json; charset=utf-8")

    def read_json(self):
        if self.headers.get_content_type() != "application/json":
            raise ApiError(415, "请使用 application/json 提交。")
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ApiError(400, "请求长度无效。")
        if not 0 < size <= MAX_BODY:
            raise ApiError(413, "请求体为空或超过 64 KiB。")
        self.connection.settimeout(10)
        try:
            return json.loads(self.rfile.read(size).decode("utf-8"))
        except (ValueError, UnicodeError):
            raise ApiError(400, "JSON 格式错误。")

    def db(self):
        conn = kb.connect()
        kb.init_db(conn)
        return conn

    # ---------------- GET ----------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in STATIC_FILES:
            name, mime = STATIC_FILES[path]
            target = config.STATIC_DIR / name
            if not target.exists():
                return self.send_json(404, {"error": "静态资源缺失"})
            return self.send_data(200, target.read_bytes(), mime)
        if path == "/favicon.ico":
            return self.send_data(204, b"", "image/x-icon")
        if path == "/api/health":
            return self.send_json(200, {"status": "ok"})
        if path == "/api/bootstrap":
            with self.db() as conn:
                return self.send_json(200, bootstrap(conn))
        if path == "/api/docs":
            with self.db() as conn:
                return self.send_json(200, {"documents": kb.list_documents(conn), "kb": kb.stats(conn)})
        if path == "/api/evaluation":
            return self.send_json(200, load_evaluation() or {"status": "未执行"})
        if path == "/api/evidence":
            query = parse_qs(parsed.query)
            try:
                chunk_id = int(query.get("id", ["0"])[0])
            except ValueError:
                return self.send_json(400, {"error": "片段 ID 无效"})
            with self.db() as conn:
                return self.send_json(200, retriever.fetch_chunk(conn, chunk_id))
        return self.send_json(404, {"error": "接口不存在"})

    # ---------------- POST ----------------
    def do_POST(self):
        path = urlparse(self.path).path
        if os.environ.get("READ_ONLY_ADMIN") == "1" and path.startswith("/api/admin/"):
            return self.send_json(403, {"error": "公开演示环境，资料管理为只读。"})
        try:
            payload = self.read_json()
            with self.db() as conn:
                if path == "/api/chat":
                    message = payload.get("message", "")
                    if not isinstance(message, str) or not message.strip():
                        raise ApiError(400, "请输入问题。")
                    if len(message) > MAX_INPUT:
                        raise ApiError(400, f"问题最多 {MAX_INPUT} 字。")
                    session_id = str(payload.get("session_id") or uuid.uuid4())
                    planner = payload.get("planner", "auto")
                    if planner not in ("auto", "rule", "llm"):
                        raise ApiError(400, "planner 仅支持 auto/rule/llm。")
                    result = decision.run_turn(conn, session_id, message.strip(), planner)
                    result["session_id"] = session_id
                    return self.send_json(200, result)
                if path == "/api/reset":
                    session_id = str(payload.get("session_id") or "")
                    conn.execute("DELETE FROM sessions WHERE session_id=?", (session_id,))
                    conn.commit()
                    return self.send_json(200, {"ok": True})
                if path == "/api/admin/update":
                    rid = payload.get("restaurant_id", "")
                    fields = payload.get("fields") or {}
                    result = kb.update_restaurant(conn, rid, **fields)
                    result["kb"] = kb.stats(conn)
                    return self.send_json(200 if result.get("ok") else 400, result)
                if path == "/api/admin/delete":
                    result = kb.delete_document(conn, payload.get("doc_id", ""),
                                                payload.get("reason", "课堂演示删除"))
                    result["kb"] = kb.stats(conn)
                    return self.send_json(200 if result.get("ok") else 400, result)
                if path == "/api/admin/restore":
                    result = kb.restore_document(conn, payload.get("doc_id", ""))
                    result["kb"] = kb.stats(conn)
                    return self.send_json(200 if result.get("ok") else 400, result)
                if path == "/api/admin/rebuild":
                    result = kb.rebuild_index(conn)
                    result["kb"] = kb.stats(conn)
                    return self.send_json(200, result)
                raise ApiError(404, "接口不存在")
        except ApiError as exc:
            return self.send_json(exc.status, {"error": exc.message})
        except (TimeoutError, socket.timeout):
            return self.send_json(408, {"error": "读取请求超时。"})
        except Exception as exc:  # 兜底，避免把堆栈暴露给前端
            print("[error]", repr(exc), flush=True)
            return self.send_json(500, {"error": "服务内部错误，请查看后端日志。"})


def main():
    parser = argparse.ArgumentParser(description="本地美食推荐与问答系统")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--seed", action="store_true", help="启动前重建并导入种子资料")
    args = parser.parse_args()
    if args.seed:
        with kb.connect() as conn:
            info = kb.seed(conn)
        print("知识库初始化：", info, flush=True)
    port = int(os.environ.get("PORT", args.port))
    host = os.environ.get("HOST") or ("0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"{config.APP_NAME} 已启动：http://{host}:{server.server_port}", flush=True)
    print("模型状态：", llm.status()["provider"], "｜Ctrl+C 停止", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()