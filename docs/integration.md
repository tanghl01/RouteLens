# 接入业务服务

[系统架构](design.md) · [路由策略](routing.md) · [费用核对](accounting.md)

## 两个运行边界

业务方可以直接在 Python 3.10+ 服务中调用 `Scheduler`，也可以使用 `Gateway` 将普通或流式文本请求发给指定的 Chat Completions 网关。两个组件只使用标准库，仓库没有监听公网的调度代理。

[独立部署目录](../deploy/sub2api/) 管理 Sub2API、PostgreSQL 和 Redis。它可以在完全不改动 New API 的条件下运行。要把任一服务纳入分流，仍需由受信任的业务进程显式加载策略和渠道绑定。

## 策略与凭据

从 [策略模板](../policies/routing.example.json) 创建站点私有副本。模板内的模型名、能力评分、报价、限额和权重均为配置示意，不能直接用于客户计费。每条渠道应映射到拥有独立额度和明确上游范围的令牌或分组。

- `models` 定义逻辑模型的上下文上限和支持的任务。任务名为 `chat`、`code`、`long`。缺少某项能力表示禁止承接该类任务。
- `channels` 定义网关类型、接单状态、并发、每分钟尝试数、交互保留名额、报价和可用模型。单价以每百万词元人民币计，最多 3 位小数。
- `projects` 定义可用模型和渠道、数据外发范围、任务质量底线、费用上限、分配方法和负载类别。预算金额用人民币字符串表示，最多 9 位小数。
- `active` 接收新请求。切换到 `draining` 或 `disabled` 后均停止新分配，不中断既有请求。更新策略后，所有调度进程应换用同一版本。

### 由服务端组装调用

以下为接入方的进程内接口。将 `trusted` 和 `bindings` 从服务端身份系统和秘密管理服务取得。每条活动渠道需要一个 `Target`。未配置的渠道请先在私有策略中停用。

```python
from routelens.forward import Gateway, Target
from routelens.policy import read_policy
from routelens.scheduler import Request, Scheduler

def build_service(policy_path, ledger_path, bindings):
    engine = Scheduler(read_policy(policy_path), ledger_path)
    targets = {
        name: Target(
            origin=b["origin"],
            key=b["key"],
            models=b["model_ids"],
            local_only=b["local_only"],
            unbilled_rejections=b.get("unbilled_rejections", False),
        )
        for name, b in bindings.items()
    }
    return Gateway(engine, targets, timeout=30)

def forward(service, trusted, messages, emit=None):
    request = Request(
        project=trusted.project,
        request_id=trusted.operation_id,
        task=trusted.task,
        input_tokens=trusted.input_upper_bound,
        max_output_tokens=trusted.output_limit,
        sensitive=trusted.local_required,
        mode=trusted.mode,
        model=trusted.fixed_model or "",
        session=trusted.session_id or "",
    )
    return service.send(request, messages, emit=emit)
```

`origin` 只填网关根地址，不加 `/v1`。远端使用 HTTPS。回环地址可用 HTTP。本地专用目标额外要求字面回环地址，部署方仍须确认后续渠道不会出网。`model_ids` 是逻辑名到真实模型 ID 的映射。令牌只在发送时附加到相应目标，不从用户报文中取值。

业务入口需先完成身份校验、请求去重编号、必要脱敏及输入用量估算。应从可信映射导出项目和密级，使用覆盖所有候选模型的保守输入上界。传入单独的消息数组，每条只包含角色和文本。来自客户端的任意 URL、鉴权头和额外请求参数不会被透传。

### 处理响应

普通请求从 `Receipt.body` 取回 JSON。流式请求传入 `emit(bytes)`，逐帧处理服务端事件。流式目标需支持 `stream_options.include_usage`。调用方负责将客户端断开或写入异常反馈给调用栈。收到部分内容后不要再发起另一轮生成。

| 信号 | 处理方式 |
| --- | --- |
| `Refused` | 根据内部原因区分权限、并发、预算和无可用渠道。使用原请求号查询已有尝试 |
| `UpstreamError` | 读取票据与状态，检查是否需要人工核对。不要在业务侧无条件重复请求 |
| `success` | 记录请求号和最终渠道，按返回用量结算本地成本估计 |
| `unmetered` | 结果已返回，用量未确认。保留预留，后续核对账单 |

服务只允许受控的 Chat Completions 文本接口。多模态、工具执行和完整客户端会话管理不在转发器范围内。每次调用的网络超时应短于预留票据有效期，并留出响应写入余量。

## 运营接口

- `engine.history(project, request_id)` 返回同一业务请求的各次尝试及金额。
- `engine.usage(project)` 返回 UTC 自然月内已结算与预留的纳元金额。
- `engine.pending(project)` 取出最早的待核记录。仅授权的结算进程可凭可靠的上游依据调用 `engine.resolve(ticket, final_cny)`。
- `engine.close()` 在退出前关闭数据库。将账本保存在受控、可持久化的目录，避免置于代码仓库或网络共享盘。

原有的 `server.py` 为独立的离线诊断界面，不读取服务凭据，也不负责对外提供模型服务。`probe.py` 按需检查本机兼容接口，默认只读取可见模型。部署上述调度库不要求启动这两个工具。
