"""Token 估算与费用计算（粗估）。
若安装了 tiktoken 则使用其 cl100k_base 编码估算，否则按字符数粗算。
"""
from typing import List, Dict, Any

try:
    import tiktoken
    _enc = tiktoken.get_encoding("cl100k_base")
except Exception:
    _enc = None

# 单位：美元 / 1K tokens (input, output) — 粗略估值，仅用于教学统计
PRICING: Dict[str, tuple[float, float]] = {
    "gpt-5":              (0.005, 0.015),
    "gpt-5-mini":         (0.0015, 0.006),
    "o3":                 (0.010, 0.040),
    "o4-mini":            (0.0011, 0.0044),
    "claude-opus-4-8":    (0.015, 0.075),
    "claude-opus-4-7":    (0.015, 0.075),
    "claude-sonnet-4-6":  (0.003, 0.015),
    "claude-haiku-4-5":   (0.001, 0.005),
    "gemini-2.5-pro":     (0.00125, 0.005),
    "gemini-2.5-flash":   (0.0003, 0.0025),
    # 2026 官方 Gemini 3 系列（USD/1K tokens，粗略估值；以官方定价页为准）
    "gemini-3.1-pro-preview": (0.002, 0.012),
    "gemini-3.5-flash":       (0.0015, 0.009),
    "gemini-3-flash-preview": (0.0005, 0.003),
    "gemini-3.1-flash-image": (0.0005, 0.003),
    "deepseek-flash":     (0.00028, 0.00113),
    "deepseek-v4-pro":    (0.00127, 0.0038),
    "deepseek-chat":      (0.00027, 0.0011),
    "deepseek-r1":        (0.00055, 0.00219),
    "deepseek-coder-v3":  (0.00027, 0.0011),
    "qwen3-max":          (0.0024, 0.0096),
    "qwen3-plus":         (0.0008, 0.002),
    "qwen3-coder-480b":   (0.001, 0.005),
    "glm-4.6":            (0.0006, 0.0022),
    "glm-4.5-air":        (0.00014, 0.00043),
    "kimi-k2":            (0.0006, 0.0025),
    "minimax-m4":         (0.0007, 0.0028),
    "minimax-m3.1-flash": (0.00014, 0.00056),
    "minimax-m2":         (0.0003, 0.0012),
    "agnes-3.0-flash":    (0.0, 0.0),
    "agnes-3.0-pro":      (0.0001, 0.0003),
    "doubao-1.5-pro":     (0.0011, 0.0028),
}
DEFAULT_PRICE = (0.001, 0.003)


def count_tokens(text: str) -> int:
    if not text:
        return 0
    if _enc:
        try:
            return len(_enc.encode(text))
        except Exception:
            pass
    return max(1, len(text) // 2)


def estimate_messages_tokens(messages: List[Dict[str, Any]]) -> int:
    # 终审修复（P2）：messages 可能为 None 或含非 dict 元素（畸形客户端输入），
    # 直接 m.get 抛 AttributeError/TypeError 会让调用方 500 且不归还预占限流计数
    total = 0
    if not isinstance(messages, list):
        return 0
    for m in messages:
        if not isinstance(m, dict):
            continue
        c = m.get("content", "")
        if isinstance(c, list):
            c = " ".join(p.get("text", "") for p in c if isinstance(p, dict))
        total += count_tokens(str(c)) + 4
    return total


def calc_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    key = str(model or "")
    p_in, p_out = PRICING.get(key) or PRICING.get(key.lower(), DEFAULT_PRICE)
    return round(prompt_tokens / 1000 * p_in + completion_tokens / 1000 * p_out, 6)
