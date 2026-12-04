# 本地模型接入指南（三态灰度）

把训好的 Qwen3-4B 工具调用模型接进 `llm-router`，用 **off → shadow → local** 三态灰度，
全程可以随时回退，默认行为不变。

---

## 1. 三态是什么

| 模式 | 行为 | 用途 |
|---|---|---|
| `off`（默认） | 只用云端 API | 生产默认值，与引入本地模型之前完全一致 |
| `shadow` | 云端为主，本地并行跑一遍，**只记录差异**，返回仍是云端结果 | 真实流量上验证本地模型，零风险 |
| `local` | 本地为主，**失败自动回退云端** | 验证达标后正式切换 |

对应代码：`packages/agent/src/tools/llm-router.ts` 的 `LlmLocalMode`。

---

## 2. 环境变量

```bash
LOCAL_LLM_MODE=off                 # off | shadow | local
LOCAL_LLM_BASE_URL=http://127.0.0.1:8000/v1
LOCAL_LLM_MODEL=qwen3-4b-sft
```

`LOCAL_LLM_MODE` 默认 `off`，不配置就是原来的行为。

---

## 3. 起本地推理服务

服务端是 `training/serve.py`（标准库 HTTP，零依赖，够评测和灰度用）。

```bash
# 卡上
cd /root/autodl-tmp/tomorrow-memory
bash training/serve_ctl.sh start                 # 用默认 adapter
bash training/serve_ctl.sh status                # 看状态
bash training/serve_ctl.sh stop
```

它会 `nohup` 起进程、记 pid、轮询 `/v1/models` 直到就绪，失败自动打日志尾部。

> **注意**：`serve.py` 是评测/灰度用的最小实现，**不是生产级服务**。
> 真正上线要换 vLLM 或同类，主要缺的是批量调度、并发控制和监控。

---

## 4. 灰度步骤

### 4.1 先跑 shadow，收集一致性

```bash
LOCAL_LLM_MODE=shadow pnpm -C packages/server run <你的入口脚本>
```

跑一批真实请求后，查一致性报告：

```ts
const report = router.getShadowReport();
// { n, agree, agreeRate, localFailed, recent }
console.log(report.agreeRate, report.localFailed);
```

**判据（建议）**：

- `agreeRate > 0.7` 且 `localFailed === 0` → 可以进下一步
- `agreeRate` 偏低但 `recent` 里差异都是"本地更好" → 人工抽查再定
- `localFailed > 0` → 先解决服务可用性，别急着切

### 4.2 切 local

```bash
LOCAL_LLM_MODE=local
```

本地调用失败会自动 `console.warn` 并回退云端，所以这一步不会因为本地服务挂掉而不可用。

### 4.3 观察

切完之后盯三件事：

1. 云端用量是否下降（成本验证）
2. 用户侧的工具调用成功率是否持平
3. `[llm-router] 本地模型不可用，回退云端` 这条警告出现的频率

---

## 5. 回滚

把 `LOCAL_LLM_MODE` 改回 `off` 即可，**不需要改代码、不需要重启进程以外的任何操作**。

这是三态设计的主要目的：本地模型出问题时，一行环境变量就能退回原来的路径。

---

## 6. 已知限制

1. **结构化输出仍走云端。** `createStructured()`（意图识别用的 json_schema 约束）没有
   接到本地模型上——`serve.py` 不保证支持 schema 约束。要接的话得先让服务支持
   `response_format`，或改用 vLLM。
2. **`serve.py` 单进程串行。** 内部有全局锁，并发只能排队。灰度够用，线上不行。
3. **评测口径依赖 `eval/system-sft.txt`。** 这段 system prompt 必须和训练时逐字节一致，
   否则模型行为会塌（实验记录里踩过两次）。接产品时要把这个文件一起带过去，
   不要重新手写一段。
4. **消息格式必须归一化。** 训练时工具结果是 `user` 轮带「工具返回：」，云端协议用
   `role=tool` + `tool_calls`。`serve.py` 里做了转换（`normalize_messages`），
   如果换成别的推理服务，这一步不能省。

---

## 7. 评测到的成绩（供决策参考）

同一版评测集、同一段 system prompt：

| 模型 | 工具决策 | 内容生成 | 合计 |
|---|---|---|---|
| Qwen3-4B 基座 | 38.9% | 23.3% | 35.5% |
| 本地 SFT 模型 | 73.9% | 93.0% | **78.0%** |
| deepseek-flash | 79.0% | 90.7% | 81.5% |

本地模型达到教师的 **95.7%**。分意图看，`learn` / `content` / `lookup` 三项超过教师，
`review`（53.8% vs 100%）是最大的短板，根因是 `days` 参数的语义映射没学会。

详见 `training/experiments.md`。
