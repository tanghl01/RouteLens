"""Inspect a local New API endpoint. Nothing runs when importing this module."""
import argparse
from getpass import getpass
import http.client
import json
import os
import sys

PATH = "/v1/chat/completions"
LIMIT = 2 * 1024 * 1024


def inspect_stream(stream):
    """Check Chat Completions SSE boundaries; never print model text or errors."""
    chunks, total, done, finish, usage = 0, 0, False, None, {}
    data = []
    while True:
        raw = stream.readline(65537)
        total += len(raw)
        if len(raw) > 65536 or total > LIMIT:
            raise ValueError("响应过大，已停止检查")
        line = raw.decode("utf8").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        if not line and data:
            body = "\n".join(data)
            data.clear()
            if body == "[DONE]":
                done = True
                break
            event = json.loads(body)
            if not isinstance(event, dict) or "error" in event:
                raise ValueError("上游返回错误事件")
            for part in event.get("choices") or ():
                if (part.get("delta") or {}).get("content"):
                    chunks += 1
                if part.get("finish_reason") in {"stop", "length", "content_filter", "tool_calls"}:
                    finish = part["finish_reason"]
            counts = event.get("usage")
            if isinstance(counts, dict):
                usage = {k: counts[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                         if type(counts.get(k)) is int}
        if not raw:
            break
    return {"content_chunks": chunks, "end_marker": done, "finish_reason": finish,
            "reported_tokens": usage or None, "complete": done and chunks > 0 and finish == "stop"}


def inspect(port, credential, model=None):
    if not credential or not credential.strip() or "\n" in credential or "\r" in credential:
        raise ValueError("未提供有效凭据")
    headers = {"Authorization": "Bearer " + credential, "Content-Type": "application/json"}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request("GET", "/v1/models", headers=headers)
        result = conn.getresponse()
        if result.status != 200:
            raise ValueError(f"模型列表请求失败，HTTP {result.status}")
        body = result.read(LIMIT + 1)
        if len(body) > LIMIT:
            raise ValueError("模型列表过大")
        entries = json.loads(body)["data"]
        allowed = sorted({entry["id"] for entry in entries if isinstance(entry, dict)
                          and isinstance(entry.get("id"), str) and entry["id"]})
        if model is None:
            return {"visible_models": allowed, "count": len(allowed)}
        if model not in allowed:
            raise ValueError("目标模型不在当前令牌的可见列表中，未发出生成请求")
        payload = {"model": model, "messages": [{"role": "user", "content": "Reply with OK."}],
                   "max_tokens": 16, "stream": True}
        conn.request("POST", PATH, body=json.dumps(payload).encode(), headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"生成请求失败，HTTP {response.status}")
        if response.getheader("Content-Type", "").split(";")[0].strip().lower() != "text/event-stream":
            raise ValueError("返回格式不是 SSE")
        return {"http": response.status, "model": model, **inspect_stream(response)}
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=3000)
    parser.add_argument("--generate", metavar="MODEL", help="显式调用该模型一次，可能计费")
    args = parser.parse_args()
    if not 0 < args.port < 65536:
        parser.error("无效端口")
    key = os.environ.get("NEW_API_KEY")
    if not key and sys.stdin.isatty():
        key = getpass("本机 New API 令牌（输入不回显） ")
    try:
        result = inspect(args.port, key, args.generate)
    except ValueError as exc:
        print(str(exc) if type(exc) is ValueError else "响应无法解析", file=sys.stderr)
        return 2
    except (OSError, http.client.HTTPException, KeyError, TypeError, AttributeError, RecursionError):
        print("连接失败或上游返回格式异常，请检查本机服务。", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result.get("complete", True) else 1


if __name__ == "__main__":
    sys.exit(main())
