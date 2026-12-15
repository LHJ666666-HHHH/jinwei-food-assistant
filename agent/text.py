"""中文文本处理：归一化、二元切分、FTS5 查询构造。

本模块不依赖任何第三方分词库。中文按字符二元组（bigram）切分，
在 FTS5 中以空格分隔的 token 形式建立倒排索引，兼顾召回与实现成本。
"""
import re

CJK = r"\u4e00-\u9fff"
ASCII_WORD = r"[a-zA-Z0-9_.%]+"
TOKEN_RE = re.compile(f"[{CJK}]+|{ASCII_WORD}")

# 只由功能词组成的二元组不进入索引查询，降低无意义匹配
STOP_CHARS = set("的了是在和与或吗呢啊吧呀哦嗯这那有没么怎哪我你他她们个些就都也很还又着过把被给对从到为以于及等")
STOP_BIGRAMS = {
    "怎么", "什么", "哪个", "哪些", "我们", "你们", "他们", "可以", "一下", "一个",
    "这个", "那个", "就是", "还是", "但是", "因为", "所以", "如果", "然后", "已经",
    "附近", "左右", "大概", "比较", "有点", "一些", "不太", "不是", "没有",
}

FULLWIDTH = {ord(c): ord(c) - 0xFEE0 for c in "０１２３４５６７８９"}
FULLWIDTH.update({ord("％"): ord("%"), ord("～"): ord("~"), ord("　"): ord(" ")})


def normalize(text: str) -> str:
    """全角转半角、去控制字符、压缩空白。用户输入与知识原文都会经过这里。"""
    if not text:
        return ""
    text = str(text).translate(FULLWIDTH)
    text = "".join(ch for ch in text if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    return re.sub(r"[ \t\u00a0]+", " ", text).strip()


def tokenize(text: str):
    """返回 token 列表：中文二元组 + 英文/数字整词。"""
    tokens = []
    for match in TOKEN_RE.finditer(normalize(text).lower()):
        piece = match.group(0)
        if re.fullmatch(ASCII_WORD, piece):
            tokens.append(piece)
            continue
        if len(piece) == 1:
            tokens.append(piece)
        else:
            tokens.extend(piece[i:i + 2] for i in range(len(piece) - 1))
    return tokens


def index_tokens(text: str) -> str:
    """写入 FTS5 tokens 列的字符串形式。"""
    return " ".join(tokenize(text))


def query_tokens(text: str, limit: int = 40):
    """查询用 token：去停用词、去重、限量，避免 MATCH 表达式过长。"""
    seen, result = set(), []
    for token in tokenize(text):
        if token in seen:
            continue
        if len(token) == 2 and (token in STOP_BIGRAMS or set(token) <= STOP_CHARS):
            continue
        if len(token) == 1 and token in STOP_CHARS:
            continue
        seen.add(token)
        result.append(token)
        if len(result) >= limit:
            break
    return result


def match_query(text: str) -> str:
    """构造 FTS5 MATCH 表达式；每个 token 加引号，避免特殊字符被当作语法。"""
    tokens = query_tokens(text)
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"' for t in tokens)


def split_long(text: str, size: int, overlap: int):
    """按语义边界优先切分长文本：段落 → 句号 → 硬切。"""
    text = normalize(text)
    if len(text) <= size:
        return [text] if text else []
    paragraphs = [p.strip() for p in re.split(r"\n{2,}|\n", text) if p.strip()]
    chunks, buffer = [], ""
    for para in paragraphs:
        if len(buffer) + len(para) + 1 <= size:
            buffer = f"{buffer}\n{para}" if buffer else para
            continue
        if buffer:
            chunks.append(buffer)
            buffer = ""
        if len(para) <= size:
            buffer = para
            continue
        sentences = re.split(r"(?<=[。！？；!?;])", para)
        piece = ""
        for sentence in sentences:
            if len(piece) + len(sentence) <= size:
                piece += sentence
            else:
                if piece:
                    chunks.append(piece)
                piece = sentence[:size] if len(sentence) > size else sentence
                while len(piece) >= size:
                    chunks.append(piece[:size])
                    piece = piece[size - overlap:] if overlap else piece[size:]
        if piece:
            buffer = piece
    if buffer:
        chunks.append(buffer)
    return [c.strip() for c in chunks if c.strip()]


def keyword_overlap(question: str, text: str) -> float:
    """问题与片段的关键词覆盖比例，用于 bm25 之后的轻量重排。"""
    q = set(query_tokens(question))
    if not q:
        return 0.0
    body = set(tokenize(text))
    return len(q & body) / len(q)


def find_numbers(text: str):
    return [int(n) for n in re.findall(r"\d+", normalize(text))]


def clean_evidence_text(text: str, limit: int = 260) -> str:
    """回到前端的原文做最小化清洗：去零宽字符、统一空白、截断。"""
    text = normalize(text).replace("\u200b", "").replace("\ufeff", "")
    return text[:limit] + ("…" if len(text) > limit else "")