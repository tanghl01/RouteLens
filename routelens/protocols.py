"""Explicit, single-turn text subset for inspecting request conversion."""


def normalize(path, body, target):
    if not isinstance(body, dict) or not isinstance(target, str) or not target:
        raise ValueError("缺少请求或目标模型")
    if path == "/v1/responses":
        text, limit = body.get("input"), body.get("max_output_tokens", 128)
        allowed = {"model", "input", "max_output_tokens"}
    elif path in {"/v1/messages", "/v1/chat/completions"}:
        items = body.get("messages")
        if (not isinstance(items, list) or len(items) != 1
                or not isinstance(items[0], dict) or items[0].get("role") != "user"
                or set(items[0]) != {"role", "content"}):
            raise ValueError("仅支持单轮用户文本")
        text, limit = items[0]["content"], body.get("max_tokens", 128)
        allowed = {"model", "messages", "max_tokens"}
    else:
        raise ValueError("未知协议")
    if set(body) - allowed:
        raise ValueError("请求包含未支持的字段")
    if not isinstance(text, str) or not text.strip() or type(limit) is not int or not 0 < limit <= 4096:
        raise ValueError("文本或长度参数不合法")
    return {"model": target, "messages": [{"role": "user", "content": text}], "max_tokens": limit}
