# src/core/error_classifier.py
"""统一的错误分类模块。所有层引用同一个分类器。"""

from enum import Enum
from typing import Tuple, Optional


class ResponseCategory(Enum):
    CONTENT = "content"
    SESSION_KICKED = "session_kicked"
    RATE_LIMITED = "rate_limited"
    NETWORK_ERROR = "network_error"
    QUOTA_EXCEEDED = "quota_exceeded"
    UNKNOWN_ERROR = "unknown_error"


# ── 单一来源关键词列表 ──

KICKED_KEYWORDS = [
    "其他地方登录",
    "号池重进",
    "登录态异常",
    "重新登录",
    "session expired",
]

RETRYABLE_KEYWORDS = [
    "请求过于频繁",
    "请求数量已达上限",
    "稍后刷新页面重试",
    "稍后重试",
]
# 注意：不包含"重试"——太宽泛，正常内容会误命中

NETWORK_KEYWORDS = [
    "网络异常",
    "网络连接",
    "network error",
]

ALL_ERROR_KEYWORDS = KICKED_KEYWORDS + RETRYABLE_KEYWORDS + NETWORK_KEYWORDS


def classify_response(text: str) -> Tuple[ResponseCategory, Optional[str], float]:
    """统一分类入口。返回 (类别, 命中关键词, 置信度 0~1)。

    置信度逻辑：
    - 短文本（<500 字）命中 → 0.9
    - 中等文本（500~2000 字）命中 → 0.6
    - 长文本（>2000 字）单关键词 → 0.3，2+ 关键词 → 0.7
    """
    if not text:
        return ResponseCategory.UNKNOWN_ERROR, None, 1.0

    text_lower = text.lower()

    # 按类型收集命中
    kicked_hits = []
    retryable_hits = []
    network_hits = []

    for kw in KICKED_KEYWORDS:
        if kw in text or kw.lower() in text_lower:
            kicked_hits.append(kw)
    for kw in RETRYABLE_KEYWORDS:
        if kw in text or kw.lower() in text_lower:
            retryable_hits.append(kw)
    for kw in NETWORK_KEYWORDS:
        if kw in text or kw.lower() in text_lower:
            network_hits.append(kw)

    total_hits = len(kicked_hits) + len(retryable_hits) + len(network_hits)
    if total_hits == 0:
        return ResponseCategory.CONTENT, None, 1.0

    # 置信度
    text_len = len(text)
    if text_len < 500:
        confidence = 0.9
    elif text_len < 2000:
        confidence = 0.6
    else:
        confidence = 0.7 if total_hits >= 2 else 0.3

    # 按类型分组判断，优先级：kicked > network > retryable
    if kicked_hits:
        return ResponseCategory.SESSION_KICKED, kicked_hits[0], confidence
    if network_hits:
        return ResponseCategory.NETWORK_ERROR, network_hits[0], confidence
    if retryable_hits:
        return ResponseCategory.RATE_LIMITED, retryable_hits[0], confidence

    return ResponseCategory.UNKNOWN_ERROR, None, confidence


# ── 快捷方法 ──


def is_error_response(text: str, confidence_threshold: float = 0.5) -> bool:
    """是否是错误响应（置信度高于阈值）。"""
    cat, _, conf = classify_response(text)
    return cat != ResponseCategory.CONTENT and conf >= confidence_threshold


def is_kicked(text: str) -> bool:
    """是否被踢。"""
    cat, _, _ = classify_response(text)
    return cat == ResponseCategory.SESSION_KICKED


def is_retryable(text: str) -> bool:
    """是否可等待重试。"""
    cat, _, _ = classify_response(text)
    return cat == ResponseCategory.RATE_LIMITED
