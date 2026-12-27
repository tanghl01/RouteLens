"""Deterministic routing over a synthetic snapshot. No network or database access."""
from dataclasses import dataclass
import re

from .protocols import normalize

BASE = "qwen2.5-0.5b-instruct"
CODER = "qwen2.5-coder-1.5b-instruct"
TEXT = "qwen2.5-1.5b-instruct"


@dataclass(frozen=True)
class Model:
    name: str
    focus: str
    grade: int
    latency_ms: int
    # Illustrative units for ranking only; not vendor pricing.
    cost: int = 0
    ok_percent: int = 100
    local: bool = True


# A small, invented snapshot, not production traffic or a model quality benchmark.
CATALOG = (
    Model(CODER, "code", 3, 260),
    Model(BASE, "chat", 2, 110),
    Model(TEXT, "long", 3, 290),
    Model("qwen2.5-coder-0.5b-instruct", "code", 2, 140),
    Model("qwen3-0.6b", "chat", 2, 160),
    Model("qwen3-1.7b", "long", 2, 270),
    Model("gemma-3-1b-it", "chat", 2, 190),
    Model("llama-3.2-1b-instruct", "chat", 2, 180),
    Model("granite-4.0-1b", "chat", 2, 200),
    Model("lfm2.5-1.2b-instruct", "chat", 1, 215),
    Model("qwen3.5-0.8b", "chat", 2, 170),
    Model("deepseek-r1-distill-qwen-1.5b", "long", 2, 330),
)
SCOPES = {"narrow": {BASE}, "team": {BASE, TEXT, CODER}, "empty": set()}
NAMES = {m.name for m in CATALOG}
TASKS = {"code": "代码", "chat": "对话", "long": "长文本"}
CODE = re.compile(r"python|typescript|javascript|代码|函数|编程|脚本|算法|\bsql\b|def\s+\w+\(", re.I)
EMAIL = re.compile(r"(?<![a-zA-Z0-9_.+-])[a-zA-Z0-9_.+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
BLOCK = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----|\b(?:sk-|ghp_|github_pat_)[a-zA-Z0-9_-]{8,}|"
                   r"\bbearer\s+\S+|(?:api[_-]?key|password|密码)\s*[:=]\s*\S+", re.I)


def screen(text):
    """Only a few patterns for the offline exercise. Never persist replacement values."""
    if BLOCK.search(text):
        raise ValueError("发现疑似凭据，已停止处理。请使用虚构样例。")
    labels = {}
    for kind, pattern in (("EMAIL", EMAIL), ("PHONE", PHONE)):
        seen = {}

        def repl(match):
            value = match.group(0)
            return seen.setdefault(value, f"[{kind}_{len(seen) + 1}]")

        text = pattern.sub(repl, text)
        if seen:
            labels[kind] = len(seen)
    return text, labels


def classify(text):
    if CODE.search(text):
        return "code"
    return "long" if len(text) > 500 else "chat"


def rank(model, task, recent):
    """Apply health penalty before task fit, cost and latency. Final tie is stable."""
    adjusted = model.cost * 100 / max(1, model.ok_percent)
    return (recent.get(model.name, 0) >= 2, model.focus != task, -model.grade,
            adjusted, model.latency_ms, model.name)


def choose(task, grant, *, mode="auto", pinned=None, recent=None,
           catalog=CATALOG, ready=None):
    if mode not in {"auto", "private", "fixed"} or task not in TASKS:
        raise ValueError("不支持的任务或调度方式")
    recent = recent or {}
    eligible = []
    rows = []
    for model in catalog:
        if model.name not in grant:
            state = "未授权"
        elif ready is not None and model.name not in ready:
            state = "未就绪"
        elif mode == "private" and not model.local:
            state = "仅限本机"
        elif mode == "fixed" and model.name != pinned:
            state = "未指定"
        else:
            eligible.append(model)
            state = "近期异常" if recent.get(model.name, 0) >= 2 else "候选"
        rows.append({"id": model.name, "task": TASKS[model.focus], "state": state})
    eligible.sort(key=lambda m: rank(m, task, recent))
    top = eligible[0].name if eligible else None
    for row in rows:
        if row["id"] == top:
            row["state"] = "选中"
    if not top:
        reason = ("指定模型不可用或无权限，已停止，不回退。" if mode == "fixed"
                  else "没有符合条件的模型，已停止。")
    elif mode == "fixed":
        reason = "目标模型已授权且可用，按指定模型执行。"
    elif len(eligible) == 1:
        reason = "仅剩一个合规候选，无需比较其他模型。"
    elif any(recent.get(m.name, 0) >= 2 for m in eligible) and mode == "auto":
        reason = "近期异常的候选降级，优先选择健康模型。"
    else:
        reason = f"按健康状态、{TASKS[task]}适配度、估算成本和耗时排序。"
    return {"selected": top, "count": len(eligible), "rows": rows, "reason": reason}


def request_shape(protocol, prompt):
    """Generate text-only request examples; no tool execution or external dispatch."""
    msg = [{"role": "user", "content": prompt}]
    if protocol == "responses":
        return "/v1/responses", {"input": prompt, "max_output_tokens": 128}
    if protocol == "messages":
        return "/v1/messages", {"messages": msg, "max_tokens": 128}
    if protocol == "chat":
        return "/v1/chat/completions", {"messages": msg, "max_tokens": 128}
    raise ValueError("不支持的协议")


def compare(options):
    if not isinstance(options, dict):
        raise ValueError("需要 JSON 对象")
    text = options.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > 1200:
        raise ValueError("请输入 1 到 1200 个字符")
    if any(not isinstance(options.get(k, ""), str) for k in ("scope", "mode", "protocol", "pinned")):
        raise ValueError("选项类型错误")
    scope = options.get("scope", "narrow")
    if scope not in SCOPES or type(options.get("degraded", False)) is not bool:
        raise ValueError("示例授权或渠道状态无效")
    prompt, labels = screen(text.strip())
    task = classify(prompt)
    path, body = request_shape(options.get("protocol", "responses"), prompt)
    mode = options.get("mode", "auto")
    pinned = options.get("pinned", CODER)
    if pinned not in NAMES:
        raise ValueError("示例中没有此模型")
    args = dict(mode=mode, pinned=pinned, recent={CODER: 2} if options.get("degraded") else {})
    web, api = (choose(task, grant, **args) for grant in (NAMES, SCOPES[scope]))
    inbound = {"model": pinned if mode == "fixed" else mode, **body}
    outbound = normalize(path, inbound, api["selected"]) if api["selected"] else None
    return {"web": web, "api": api, "task": TASKS[task], "masked": prompt,
            "labels": labels, "path": path, "inbound": inbound, "outbound": outbound}
