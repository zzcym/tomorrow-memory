# Qwen3-4B 领域后训练实验记录

> 「明日记忆」英语学习 Agent 的工具调用策略模型。
> 从 Qwen3-4B-Instruct-2507 出发，用教师蒸馏数据做 QLoRA SFT，
> 在自建的 200 条评测集上从 **35.5%** 提到 **78.0%**，达到商用教师模型的 **95.7%**。

---

## 0. 一句话结论

| 模型 | route | content | 合计 | 相对教师 |
|---|---|---|---|---|
| Qwen3-4B-Instruct-2507 基座 | 38.9% | 23.3% | **35.5%** | 43.6% |
| **SFT v2（最终）** | **73.9%** | **93.0%** | **78.0%** | **95.7%** |
| deepseek-flash（教师） | 79.0% | 90.7% | 81.5% | 100% |

**训练数据全部为合成蒸馏，成本 ¥83；训练成本 ¥70；评测成本 ¥10。**

---

## 1. 任务与约束

产品是英语单词学习 App，Agent 有 9 个工具（`eval/tools.json` 是唯一真相）：
`dict_lookup` / `etymology` / `examples` / `fsrs_queue` / `fsrs_rate` /
`user_stats` / `tutor_content` / `ask_user` / `finish`。

模型要做的是**决策**：用户一句话，选哪些工具、按什么顺序、参数怎么填。

三个硬约束：

1. **动作格式用纯文本 JSON**（`{"tool": "...", "args": {...}}`），不依赖任何 tokenizer
   的 tool_call 模板 —— 4B 模型的可移植性和可解析性都更好。
2. **工具观察以 `user` 轮传递**，前缀「工具返回：」，同样避开对 `tool` 角色的依赖。
3. **system prompt 固定不变**，既为了命中教师 API 的前缀缓存（命中价约为未命中的 2%），
   也为了让推理时可以逐字节复现。

---

## 2. 环境

| 项 | 值 |
|---|---|
| GPU | RTX PRO 6000 Blackwell 96GB（AutoDL 租用） |
| torch | 2.8.0+cu128 |
| transformers | 5.24.1（**5.25.1 在 Qwen3.5 上会全 nan**，见 §7.2） |
| peft / datasets / accelerate | 0.22.0 / 5.2.0 / 1.16.0 |
| 基座 | `Qwen/Qwen3-4B-Instruct-2507`（7.51 GB，36 层，hidden 2560，GQA 32:8，vocab 151,936） |

---

## 3. 数据管线

### 3.1 教师蒸馏（`training/data/build_sft.py`）

- 任务生成：8 类意图 + 多步任务 + 内容生成，比例见下表
- 指令模板池**与评测集隔离**，生成时断言：与 `gold.jsonl`/`seed.jsonl` 无完全重复、无 13-gram 重叠
- 失败注入：10% 拼错词（触发 `found=false`）、15% 空队列（`empty=true`）
- 边跑边写盘，中断不丢数据
- 教师：`deepseek-flash`，`thinking` 显式关闭（默认开启会让输出 token 从 19 涨到 95）

### 3.2 v1 → v2 的四次修复

v1 训完 63.1%，但失败全部集中在四处，逐个定位后做了 v2：

| 缺口 | v1 表现 | 根因 | v2 修法 |
|---|---|---|---|
| **clarify** | 0%（基座本来 63.6%） | `clean_sft` 把 `[ask_user]` 轨迹当坏样本删了；`CLARIFY` 池是从未调用的死代码 | 新增 clarify 任务（6%）；清洗规则改为「意图不明时 ask_user 就是正解」 |
| **content** | 27.9%（≈基座水平） | 生成管线只有路由轨迹，**完全没训内容生成** | 新增 content 任务（11%），system/user 提示逐字复刻评测端，按评测口径校验（例句恰好 3 条等） |
| **review** | 46.2% | gold 要求 今天→`days:0`、明天→`days:1`，而训练模板没有时间词 | 补时间语义模板 + `REVIEW_DAYS` 映射 + 逐条校验教师给的 days |
| **learn** | 51.2% | system 写「用 etymology 或 tutor_content」等于没区分 | 拆开写：口诀/辨析→`tutor_content`，词根/拆解→`etymology`，并按模板校验首工具 |

### 3.3 数据规模

| | v1 | v2 |
|---|---|---|
| 生成 | 24,507（两批） | 22,879 / 24,000 |
| 清洗后 | 18,089 | **21,156** |
| 压缩比（清洗后/生成） | 74% | **92%** |
| 不同 prompt 数 | 6,385 | 7,247 |
| 单 prompt 最多重复 | 60 次 | 60 次 |
| 失败率 | 5.2% | 4.7% |

v2 意图分布：lookup 23.6% / learn 22.8% / assess 12.1% / content 11.2% /
review 11.2% / multi 9.0% / clarify 6.1% / report 3.8%。

> **压缩比从 74% 提到 92% 是个重要指标**：说明 v2 不靠重复凑数，
> 而是真的补了缺失的类别。

---

## 4. 训练配置

LoRA（不是全参）：

```
r=32, alpha=64, dropout=0.05
target_modules = q,k,v,o,gate,up,down_proj
可训 66,060,288 / 4,088,528,384 = 1.62%
```

| | v1 | v2 |
|---|---|---|
| 数据 | 18,089 | 21,156 |
| epochs | 3 | 2 |
| batch / grad_accum | 16 / 1 | 16 / 1 |
| max_length | 1536 | 2048 |
| 精度 | bf16 全精度（不走 4bit） | 同 |
| 采样 | `train_sampling_strategy=group_by_length` | 同 |
| lr | 1e-4 cosine，warmup 3% | 同 |
| 步数 | 3,393 | 2,646 |
| 耗时 | 3.8 h | ~4.2 h |
| 显存峰值 | 59 GB | 59 GB |

两个关键设计：

1. **只对 assistant 段算 loss**，工具观察和用户输入全部 `-100`。实现方式是在渲染后的文本里
   按顺序定位 assistant 内容区间，再用 `offset_mapping` 映射到 token。
2. **截断后没有任何监督 token 的样本必须剔除**，否则 loss 会恒等于 0 却不报错
   （第一次踩坑就是这个，见 §7.1）。

---

## 5. 评测体系

`eval/run.mjs`：200 条（157 route + 43 content），多轮工具循环，mock 环境接真实数据库
（`stardict.db` 3.4M 词条、`examples.db` 7.7 万句对）。

分层指标：JSON 合法 / 首工具 / 完整序列 / 参数 / finish / 通过，
并按意图和「现象标签」分层（typo、no_clarify、fail_recovery、no_tool、pinyin、mixed、multi_step）。

三个防自欺的机制：

1. **按词切分** train/test（FNV-1a），评测只用 `split=test` 的词
2. **模板隔离**：蒸馏用的指令与评测集不同说法，生成时有 13-gram 断言
3. **负例**：查不到的词、空队列、不该调工具、拼错词、拼音输入

> 这套评测集本身也抓到过 bug：`no_tool` 用例的期望原本写成 `[]`，
> 导致「正确回答」被判失败（回答同样要调 `finish`）。已改为 `["finish"]`。

---

## 6. 结果

### 6.1 总分

| 模型 | route | content | 合计 |
|---|---|---|---|
| 基座 | 38.9% | 23.3% | 35.5% |
| v1 SFT | 63.1% | 27.9% | 55.5% |
| **v2 SFT** | **73.9%** | **93.0%** | **78.0%** |
| 教师 | 79.0% | 90.7% | 81.5% |

### 6.2 分意图对比（v2 vs 教师）

| intent | 你的 4B | 教师 | 差 |
|---|---|---|---|
| learn | **73.2%** | 43.9% | **+29.3** |
| content | **93.0%** | 90.7% | **+2.3** |
| lookup | **92.5%** | 90.0% | **+2.5** |
| report | 76.9% | 84.6% | −7.7 |
| assess | 76.2% | 90.5% | −14.3 |
| clarify | 72.7% | 100% | −27.3 |
| review | 53.8% | 100% | **−46.2** |

**三个赢面**：learn（学生比教师更守规则）、content（专门蒸馏过）、lookup。
**一个重大短板**：review 的 `days` 参数没学会。

### 6.3 修一个 bug 就白捡 5 个点

把服务端的消息格式改成与训练一致后（`tool` → `user(工具返回：…)`，丢弃 `tool_calls`），
**不重训、只重测**：

| 指标 | 修前 | 修后 |
|---|---|---|
| route 通过 | 68.8% | **73.9%** |
| multi_step | 0% | **66.7%** |
| finish | 87.3% | **96.8%** |
| 序列 | 76.4% | **81.5%** |

---

## 7. 四轮排查记录（最值得复用的部分）

### 7.1 训练 loss 恒为 0，却「训练成功」

`max_length` 设成 256 时，system prompt（637 token）就把长度吃光了，
assistant 段全被截断，所有 label 都是 `-100`，loss 恒等于 0，脚本却照常结束。

**修法**：截断后过滤掉无监督 token 的样本，并在样本数为 0 时直接报错退出。

### 7.2 换到 Blackwell 卡后全 nan

现象：4 token 的输入，248,320 个 logits 全是 nan。权重检查 0 个 nan，
文件字节数与正常机器逐一比对完全一致。

逐层探针定位到 **layer 2**（第一个线性注意力层），并发现：
- bf16 下 4 token 就在 layer 2 炸
- fp32 下 4 token 正常，但 862 token 的真实样本仍然全 nan

**根因**：Qwen3.5-4B 是混合线性注意力，依赖 `causal_conv1d` 和
`chunk_gated_delta_rule` 两个编译内核。这张卡上都没装，退回 PyTorch
参考实现——前向看着能跑，序列一长就数值发散。

**修法**：换基座到标准全注意力的 `Qwen3-4B-Instruct-2507`，一次通过。
诊断脚本保留在 `training/diag_{layer,loss,step,batch,nan}.py`。

### 7.3 训练时的 system prompt ≠ 推理时的 system prompt

第一次评测 route **JSON 合法率 0%**，而 content 是 100%。
原因是 `run.mjs` 默认提示只有 6 条规则、不提输出格式，而训练数据里的提示
含完整工具目录和「每轮只输出一个 JSON 对象」。

**修法**：`eval/system-sft.txt` 就是这份「契约文件」，
评测用 `--system-file` 指向它。接入产品时也要一并带过去。

### 7.4 训练时的工具返回格式 ≠ 推理时的格式

`multi_step` 一直是 0%：模型调完第一个工具就停。
训练数据里工具结果是 `user` 轮带「工具返回：」前缀，而 OpenAI 协议用
`role=tool` + `tool_calls` —— 模型没见过后者。

**修法**：`training/serve.py` 在渲染前统一 normalize，5 个点白捡。

> 7.3 和 7.4 是同一类错误：**训练/推理的 I/O 约定必须逐字一致**。
> 这两次都是靠"分项指标异常"（0% / 100% 的极端值）才发现的。

---

## 8. 失败分析（v2 剩余 41 条）

```
首工具选错        23 条  (56%)
序列对但参数错    12 条  (29%)   ← 基本都是 review 的 days
重复调用同一工具   5 条  (12%)
其他              1 条
```

**① 首工具选错 23 条**，其中一部分是**规格冲突**而非模型错误：

```
gold r056: "mechanical 老是忘怎么办"  期望 etymology
训练规则:  记不住 / 记忆方法 → tutor_content
```

模型按规则选了 `tutor_content`，但 gold 要 `etymology`。这类冲突有 5–6 条，
需要在 gold 和规则之间定一个口径（§11）。

**② 参数错 12 条**：review 的 `days`。训练数据里是对的，但模型没学会
「今天→0、明天→1」的映射。

**③ 重复调用 5 条**：`tutor_content → tutor_content → finish`。

**④ no_tool 20%**：「今天天气怎么样」「你是谁」这类被教会了反问
（clarify 训过头）。需要补「能理解但与英语无关时直接回答」的样本。

---

## 9. 成本

| 项 | 花费 |
|---|---|
| 数据生成 v1 | ¥28 |
| 数据生成 v2 | ¥55 |
| 训练 v1（3.8h） | ¥30 |
| 训练 v2（4.2h） | ¥34 |
| 评测（约 8 次） | ¥10 |
| **合计** | **约 ¥157** |

单条蒸馏成本 ¥0.0024；关掉 thinking + 前缀缓存后，比最初估算低约 10 倍。

---

## 10. 复现步骤

```bash
# 1. 数据（本地，纯 CPU）
python training/data/build_sft.py --n 24000 --jobs 8 --out training/data/sft.v2.jsonl
python training/data/clean_sft.py --src training/data/sft.v2.jsonl --cap 60

# 2. 训练（租卡）
python training/sft.py \
  --model /path/to/Qwen3-4B-Instruct-2507 \
  --data training/data/sft.clean.jsonl \
  --epochs 2 --max-length 2048 --batch 16 --grad-accum 1 \
  --group-by-length --no-4bit --dtype bf16

# 3. 评测（卡上起服务 + 本地隧道 + 本地跑评测）
bash training/serve_ctl.sh start            # 卡上
ssh -p <端口> -L 8000:127.0.0.1:8000 root@<地址>   # 本地另开窗口
.\training\eval_local.ps1 -Label sft-v2     # 本地
```

---

## 11. 已知问题与后续

1. **规格冲突**：gold 的 `learn` 类期望与训练规则不一致（约 6 条）。要定口径。
2. **review 的 days**：最大的单点差距（−46pt）。需要在数据里把时间词与 days 的映射
   教得更明确，或在推理侧加一层规则兜底。
3. **no_tool**：需要补「范围外请求直接回答」的样本。
4. **评测集规模**：200 条，±5pt 以内的差异不显著，不要过度解读小分差。
5. **未做 DPO / GRPO**：当前 SFT 阶段已到教师 95.7%，若继续提升，
   建议先用「SFT 后 pass@8 全错的 hard prompt」构造偏好数据，而不是盲目加大数据量。
