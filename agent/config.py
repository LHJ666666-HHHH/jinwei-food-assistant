"""项目级配置：路径、检索与决策参数集中管理。

所有模块只从这里读取常量，避免散落的魔法数字。
"""
from pathlib import Path
import os

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
STATIC_DIR = BASE_DIR / "static"
DB_PATH = Path(os.environ.get("FOOD_AGENT_DB", BASE_DIR / "runtime" / "food_agent.db"))

# 检索参数
TOP_K_DEFAULT = 6          # 单次检索返回证据条数（与报告 2.1 一致）
MAX_TOKENS_PER_CHUNK = 240  # 分块字符上限
CHUNK_OVERLAP = 30          # 长文本分块重叠字符

# 决策参数
MAX_TOOL_CALLS = 4          # 单轮最多工具调用次数
MAX_ASK_ROUNDS = 2          # 连续追问上限，超过则给出默认建议
DEFAULT_KM = 3.0            # 未说明距离时，默认学校周边 3 公里
DEFAULT_PEOPLE = 2          # 未说明人数且不再追问时的兜底
LLM_TIMEOUT = 20

# 模型适配器（未配置密钥时自动降级为本地规则决策引擎）
LLM_BASE = os.environ.get("GLM_BASE", "https://open.bigmodel.cn/api/paas/v4/chat/completions")
LLM_KEY = os.environ.get("GLM_API_KEY", "").strip()
LLM_MODEL = os.environ.get("GLM_MODEL", "glm-4-flash").strip() or "glm-4-flash"

# 业务规则（同时写入知识库 policies 文档，二者保持一致）
BOOKING_MIN_PEOPLE = 6      # 6 人及以上建议预订
PRIVATE_ROOM_MIN = {"R01": 300, "R04": 500, "R06": 600, "R10": 400}

APP_NAME = "津味小助手"
APP_SUBTITLE = "本地美食推荐与问答系统"