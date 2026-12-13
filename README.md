# debate-arena

3 个不同模型通过 `opencode` 进行结构化哲学辩论，围绕无标准答案的主观命题展开多轮交叉审查，最终产出由代码纯机械组装的裁决书与完整过程账本。

## 1. 快速开始

运行前请确认本机已安装并登录 `opencode`，且具备 Python 3.11+ 与 `uv`。

安装项目与开发依赖：

```bash
uv sync --group dev
```

预估轮次计划与文件体积（不调用真实模型）：

```bash
uv run debate run "自由意志是否存在？" --cross-rounds 1 --dry-run
```

运行一次单轮交叉审查的完整辩论（smoke 运行）：

```bash
uv run debate run "自由意志是否存在？" --cross-rounds 1 --out runs/smoke
```

从已有运行目录断点续跑（幂等跳过已完成且校验通过的轮次）：

```bash
uv run debate run --resume runs/<run_dir>
```

运行离线测试套件：

```bash
uv run pytest
```

## 2. 配置说明

配置优先级从高到低依次为：**CLI 参数 > YAML 配置文件（`--config PATH`）> 内置默认值**。未传入 `--config` 时，系统直接使用内置默认配置（与仓库根目录下的 `agents.example.yaml` 一致）。未知 YAML 字段会被严格拒绝。

### `agents.example.yaml` 字段说明

```yaml
language: auto            # auto | zh | en | ...
personas: true
credence: auto            # auto | always | never
human_gate: after_steelman  # none | after_steelman | before_final
rounds:
  cross_exam: 3
  max_steelman_retries: 2
  max_total_rounds: 12
claim_limits:
  initial: 8              # 每人 R0 最多论断数
  per_round_new: 2
  max_words: 120          # 英文词数；中文按 200 字符
agents:
  - name: A
    model: opencode-go/deepseek-v4.1-flash
    persona: "严谨的分析哲学家；优先概念区分与逻辑一致性"
    variant: null
  - name: B
    model: opencode-go/glm-5.3-flash
    persona: "实用主义/后果导向；优先现实后果与权衡"
    variant: null
  - name: C
    model: opencode-go/qwen3.8-flash
    persona: "怀疑论者/反例制造者；优先攻击未经验证的假定"
    variant: null
```

各字段含义与约束：

- `language`：辩论正文语言。设为 `auto` 时按可见字符中 CJK 字符占比是否超过 `20%` 自动判定为 `zh` 或 `en`。提示词脚手架与 JSON 键名固定为英文，辩手实质输出强制使用该语言。
- `personas`：是否启用差异化哲学人设（布尔值，默认 `true`）。设为 `false` 时，三名辩手统一替换为中性角色 `"A careful philosophical debater."`，仅靠底层模型差异产生视角多样性。
- `credence`：主观概率（`0.0..1.0`）开关，可选 `auto`、`always`、`never`。`auto` 由 `R-1` 框架轮三方 `credence_applicable` 严格多数投票决定。
- `human_gate`：人类主席（chair）断点位置，可选 `none`、`after_steelman`（`R1b` 之后）、`before_final`（终局轮之前）。触发时暂停并展示当前分歧摘要，允许输入一条可选 `chair_note`（空行直接跳过）；非交互终端下自动跳过。人类仅提供需回应的附注，不作为辩手参与投票。
- `rounds.cross_exam`：交叉审查最大轮数（默认 `3`，须 `>= 0`）。
- `rounds.max_steelman_retries`：steelman 验证不准确时的最大重写次数（默认 `2`）。
- `rounds.max_total_rounds`：总轮次硬上限（默认 `12`）。实际交叉审查轮数取 `min(cross_exam, max_total_rounds - 6)`（扣除固定的 6 个非交叉阶段）。
- `claim_limits.initial`：`R0` 盲答阶段每位辩手提交的核心论断上限（默认 `8`，最少 `3` 条）。
- `claim_limits.per_round_new`：交叉审查阶段每轮每位辩手新增论断（`add`）上限（默认 `2`）。
- `claim_limits.max_words`：单条论断最大长度（默认 `120` 英文词；中文按 `200` 字符）。该限制由英文提示词约束，编排器不做机械截断。
- `agents`：固定 3 名辩手的列表（名称须非空且唯一）：
  - `name`：内部标识（默认 `A`、`B`、`C`，对其他辩手严格隐藏）。
  - `model`：传给 `opencode run --model` 的完整模型 ID。三个默认模型 ID 为：
    - `opencode-go/deepseek-v4.1-flash`
    - `opencode-go/glm-5.3-flash`
    - `opencode-go/qwen3.8-flash`
  - `persona`：该辩手的方法论立场描述（对其他辩手严格隐藏并脱敏）。
  - `variant`：可选字符串（默认 `null`）；非空时作为 `--variant <variant>` 传给 `opencode run`。
- 其他内置配置项（可在 YAML 顶层覆盖）：
  - `timeout_s`：单次 `opencode` 调用超时秒数（默认 `600`）。
  - `max_repair_retries`：结构校验或机械 gate 失败时的最大修复重试次数（默认 `2`）。
  - `out_dir`：默认输出根目录（默认 `"runs"`）。

### CLI 命令与参数

```text
debate run [TOPIC] [--resume PATH] [--config PATH] [--out PATH]
           [--no-personas] [--credence auto|always|never]
           [--human none|after_steelman|before_final]
           [--cross-rounds N] [--dry-run] [--verbose]
```

- `TOPIC`：辩题字符串（未指定 `--resume` 时必填；使用 `--resume` 时不可同时传入）。
- `--resume PATH`：指定已有的运行目录进行断点续跑。
- `--config PATH`：加载指定路径的 YAML 配置文件。
- `--out PATH`：指定运行产物父目录；未指定时使用配置项 `out_dir`（内置默认 `runs`）。
- `--no-personas`：禁用人设，覆盖 `personas: false`。
- `--credence auto|always|never`：覆盖 `credence` 模式。
- `--human none|after_steelman|before_final`：覆盖 `human_gate` 断点设置。
- `--cross-rounds N`：覆盖 `rounds.cross_exam` 交叉审查轮数。
- `--dry-run`：仅打印轮次执行计划与预计 briefing / ledger_view 字节数，不调用模型。
- `--verbose`：开启详细终端输出。

## 3. 辩论协议与裁决机制

每一轮中，编排器为每位辩手生成匿名化的 `briefing_<suffix>.md` 与 `ledger_view_<suffix>.json` 写入其独立工作目录，再以简短的文件指针指令调用 `opencode run`，要求模型将结构化响应写入 `response_<suffix>.json`。同轮 3 名辩手通过 `asyncio` 并发执行。每位辩手视角中的另外两方固定映射为 `Peer-1` 与 `Peer-2`，所有模型名、提供商、内部字母与人设文本均经过脱敏与防泄漏断言检查。

### 轮次流程

1. **`R-1` 框架轮（`framing`）**：三方互不可见，各自针对辩题给出 2 至 3 种诠释（interpretations）、关键术语定义（definitions）、范围边界（scope_notes）、子问题（sub_questions）以及是否适用主观概率（`credence_applicable`）。编排器不调用模型合并，而是纯机械汇总为 `framing.json` 与 `framing.md`（取诠释并集、并列竞争定义 `D1/D2...`、按多数票或配置决定 `credence_enabled`）。
2. **`R0` 盲答轮（`blind`）**：三方互不可见，基于汇总后的框架独立提交初始立场（`position`）、前提假设、3 至 `initial` 条核心论断（`claims`，带置信度与证据标签 `reasoning:` / `web:` / `speculation:`）、初步核心分歧（`crux_notes`）以及具体可证伪条件（`what_would_change_my_mind`）。编排器按确定性顺序为论断分配不透明全局 ID（`c001`, `c002`, ...）。
3. **`R1a` Steelman 构建轮（`steelman`）**：每位辩手阅读匿名化后的 `Peer-1` 与 `Peer-2` 立场及论断，为每一位对手写出最强版本的立场重述（`restatement`）与自己认为依然成立的最强反驳（`strongest_remaining_objection`），并更新 `crux_notes`。
4. **`R1b` Steelman 验证轮（`steelman_review`）**：编排器将某位 peer 对辩手本人立场的重述匿名转交本人验证。本人输出 `accurate`（布尔值）以及遗漏或误读说明（`missing` / `correction`）。若判定不准确，编排器将反馈回传给重述作者重写，并在每次重写后把新重述再次匿名交给本人重新验证，最多重试 `max_steelman_retries`（默认 2）次；只有在重试耗尽后仍不准确时，才将本人的 `correction` 作为权威修正记入元数据、标记相关论断为 `steelman_disputed` 并继续后续流程，避免无限死锁。
5. **`R2..R{1+N}` 交叉审查轮（`cross_exam`，默认 3 轮）**：每轮并行执行。每位辩手必须通过全部机械 Gate 检查，否则编排器自动发送具体错误编码与修复指令要求重写（最多 `max_repair_retries` 次）：
   - 对本轮快照中所有非本人提出且状态为 `open` 或 `contested` 的论断逐条给出 `accept`、`rebut` 或 `hold` 裁定及具体理由（覆盖率检查 `review_coverage`）。
   - `rebut` 必须给出非空的具体理由，否则触发 `rebuttal_reason_missing` 并要求修复。
   - `claim_ops` 只能修订/撤回本人论断，`rebuttal_responses` 只能回应针对本人论断的反驳；非法引用触发 `invalid_claim_ops` / `invalid_rebuttal_responses` 并要求修复。
   - 回应针对自己非撤回论断的全部未处理反驳（`standing_rebuttals`），或明确让步（`concede: true`）。
   - 可选对自有论断执行修订（`revise`）、撤回（`withdraw`），或新增论断（`add`，每轮不超过 `per_round_new` 条）。
   - 若立场发生改变（`position_change.changed: true`），必须将变更归因于账本中已知的具体论断 ID（`c###`）或反驳 ID（`r###`），无归因变更判定为 `position_change_unattributed`。
   - 提供具体、非套话的 `what_would_change_my_mind`（长度不少于 20 字符，包含条件/证据关键词，且不含空洞模板短语）。
   - 若本轮注入了人类主席附注（`chair_note`），必须在 `chair_note_response` 中明确回应。
6. **`R-final` 终局轮（`final`）**：每位辩手提交最终立场陈述、一句话底线（`bottom_line`）、前提、置信度、credence（若启用）、`what_would_change_my_mind` 以及签署确认标记（`sign_ready: true`）。编排器将三方最终陈述匿名打乱映射为 `S1`、`S2`、`S3`。
7. **`R-endorse` 背书轮（`endorse`）**：每位辩手在不知作者身份的情况下，对 `S1`、`S2`、`S3` 逐条给出 `endorse`（背书）、`acceptable`（可接受）或 `reject`（拒绝）及一句话理由。

### 论断（Claim）状态机

账本中的每条论断处于以下 5 种状态之一，在每个交叉审查轮次结束时由编排器按机械规则统一转换：

- `open`：新建论断或修订（`revise`）后的论断初始状态；当原有反驳均已被回应且尚未获得全部非作者辩手 `accept` 时也保持或回到 `open`。
- `accepted`：当前无未处理的有效反驳（standing rebuttals），且所有非作者辩手对该论断的最新审查结论均为 `accept`（任一非作者给出 `hold` 会阻止进入 `accepted`）。
- `contested`：存在至少一条由非作者提出、尚未被作者回应（`addressed: false`）也未让步（`conceded: false`）的反驳。
- `withdrawn`：作者主动执行 `withdraw` 操作，或主动对某条反驳让步（`concede: true`），或针对该论断的上一轮反驳在本轮结束时仍未被作者回应（逾期未回应自动撤回）。
- `stuck`：论断处于 `contested` 状态且连续 2 轮仍有未解决反驳（状态未解开），判定为分歧固化，后续轮次不再强制要求重复审查，归入未解决冲突与核心分歧列表。

### 运行终止条件

每轮交叉审查合并状态并计算规范化账本哈希（`compute_ledger_hash`，排除时间戳与历史计数等易变字段）后，按以下条件判定是否进入 `R-final`：

- **正常收敛终止**：本轮全员机械 Gate 通过，且本轮账本哈希与上一轮哈希完全一致（无新增实质变化）。
- **无进展强制终止（防御性分支）**：连续 2 次比较账本哈希不变（`forced_reason = "no_progress"`）。按规范，首次出现“全员 gate 通过且本轮账本哈希不变”即按正常收敛进入终局，因此该强制分支在正常路径上会被正常收敛优先吸收。
- **轮次上限强制终止**：达到有效交叉审查轮数上限（`forced_reason = "max_rounds"`）。

无论正常终止还是强制终止，都会完整执行 `R-final` 与 `R-endorse` 并生成裁决书。

### 裁决状态与纯机械组装

背书轮对每条匿名最终陈述（`S1`、`S2`、`S3`）**仅统计非作者本人**给出的 `endorse` 票数：

- `converged`：某条最终陈述获得全部 2 位非作者辩手的 `endorse`（全体收敛）。
- `majority`：辩论未因强制原因结束，且某条最终陈述恰好获得 1 位非作者辩手的 `endorse`（形成 2/3 主流立场）。
- `split`：辩论正常结束，但没有任何一条陈述获得非作者的 `endorse`（三方分立，分歧已定位）。
- `deadlocked`：辩论因轮次上限（`max_rounds`）或连续无进展（`no_progress`）被强制推入终局，且背书阶段未能达成 `converged`。

**重要说明**：裁决书（`verdict.md` 与 `verdict.json`）由 `render.py` 根据账本与各轮结构化响应**纯机械组装生成，绝不调用任何大模型进行总结、改写或润色**。签字区的签署仅代表辩手在终局轮确认本文书忠实呈现了各方立场与分歧（`sign_ready: true`），不代表各方认同同一结论。

## 4. 运行产物与裁决书阅读指南

每次运行会在输出目录（默认 `runs/`）下创建 `<YYYYMMDD-HHMMSS>-<slug>/` 目录，结构如下：

```text
runs/<timestamp>-<slug>/
├── meta.json                        # 运行元数据：配置快照、CLI 覆盖、session ID、匿名映射、轮次完成状态、错误记录
├── framing.json                     # R-1 机械汇总后的结构化辩题框架
├── framing.md                       # R-1 框架的 Markdown 可读视图
├── ledger.json                      # 辩论唯一事实来源（Single Source of Truth）：全部论断、审查、反驳、立场、核心分歧与历史哈希
├── accounting.json                  # Token 用量与美元成本记账报告（按辩手、按轮次、按单次调用明细）
├── verdict.md                       # 纯机械组装的最终裁决书（Markdown，中英文标题随辩题语言切换）
├── verdict.json                     # 裁决书对应的完整结构化数据与账本索引
├── agents/                          # 各辩手独立工作目录（opencode run --dir 隔离路径）
│   ├── A/
│   │   ├── briefing_<suffix>.md
│   │   ├── ledger_view_<suffix>.json
│   │   ├── response_<suffix>.json
│   │   └── raw_<suffix>.jsonl
│   ├── B/
│   └── C/
└── rounds/                          # 各轮完成后的只读归档副本
    ├── R_minus1_framing/<agent>/
    ├── R0_blind/<agent>/
    ├── R1a_steelman/<agent>/
    ├── R1b_steelman_review/<agent>/
    ├── R2_cross_exam/<agent>/
    ├── R_final/<agent>/
    └── R_endorse/<agent>/
```

### 如何阅读 `verdict.md`

`verdict.md` 按固定顺序展示以下板块：

1. **辩题与裁决状态**：顶部标明 `converged`、`majority`、`split` 或 `deadlocked`。
2. **主流立场（若有）**：当状态为 `converged` 或 `majority` 时，列出获背书的陈述编号（`S1`/`S2`/`S3`）、立场原文与非作者支持票数。
3. **共识（全体接受的论断）**：列出所有最终状态为 `accepted` 的论断及其编号（如 `[c001]`）。
4. **核心分歧**：列出辩论提炼出的每个核心分歧（`C1`, `C2`... 及其分歧类型 `definition` / `value` / `empirical` / `logical`）与未关联到 crux 的 `stuck`/`contested` 论断，标明支撑方、反对方以及该类分歧的**可裁决性说明**（例如经验分歧可由数据实验裁决，价值分歧源于优先级差异而无法单靠论证裁决）。
5. **各辩手最终陈述**：展示每位辩手的最终立场、一句话底线（bottom line）、前提假设、置信度 / credence 以及“什么会改变我的想法”。
6. **Credence 表（若启用）**：列出每名辩手的最终 credence、中位数、范围与关键不确定性；credence 关闭时该板块省略。
7. **背书矩阵**：表格展示 `S1`、`S2`、`S3` 收到每位辩手的评分（`endorse` / `acceptable` / `reject`）与理由。
8. **过程摘要**：展示经历的轮次序列（`R-1` 至 `R-endorse`）、每轮摘要以及未解决冲突（`stuck` 论断列表）。
9. **签字**：展示三名辩手是否完成忠实呈现确认签署。

## 5. 成本提示

- **Harness 上下文开销**：每次调用 `opencode run` 时，opencode 自身会附带约 **5 万 input tokens** 的工具与系统上下文（harness context）。
- **调用次数估算**：一次 `--cross-rounds 1` 的完整辩论包含 7 个轮次阶段（`R-1`、`R0`、`R1a`、`R1b`、`R2`、`R-final`、`R-endorse`），3 名辩手共需至少 **21+ 次**模型调用；若默认的 `--cross-rounds 3` 跑满则为 9 个阶段共 27+ 次调用。若期间触发 steelman 不准确重试或机械 gate 修复重试，调用次数会相应增加。
- **本机实测单次成本参考**：
  - 首次创建会话调用：约 **51,268 input tokens** / **~$0.008**。
  - 同 session 续接调用（带 `--session <ses_id>` 命中缓存后）：有效新增约 **7,244 input tokens** / **~$0.0015**。
  - 一次真实 `--cross-rounds 1` 端到端运行（含 steelman 重写与重验、1 次 gate 修复及缓存命中差异）：**31 次调用**、**1,043,562 input tokens / 97,394 output tokens**、合计约 **$0.56**。
  - 具体数值随所选模型定价、本地安装的 opencode 插件数量以及服务商缓存命中情况而异。
- **事前预估与事后记账**：
  - 运行前可使用 `--dry-run` 查看完整轮次表、预计调用次数以及每轮 briefing 的字节数。
  - 每轮结束以及运行结束时（含异常中止）都会原子写入 `runs/<run_dir>/accounting.json`，保存每次调用的 `input_tokens`、`output_tokens`、`reasoning_tokens`、`cache_read_tokens`、`cache_write_tokens` 与 `cost_usd` 汇总。注意：若本地 opencode 插件在会话内部自行派生了子智能体（subagent）调用，`step_finish` 事件统计到的费用可能存在低估。
- **实操建议**：首次体验或调试自定义配置时，建议先用 `--cross-rounds 1` 搭配简短辩题试跑。

## 6. `--auto` 安全风险说明

为了在非交互模式下无人值守运行完全部轮次，`OpenCodeDebater` 在调用 `opencode run` 时固定传入了 `--auto` 参数。使用前请务必了解以下安全边界：

1. **权限自动批准**：`--auto` 会让 `opencode` 自动批准模型发起的所有工具调用请求，不会弹出人工确认提示。
2. **目录隔离并非沙箱**：虽然编排器通过 `--dir runs/<run_dir>/agents/<name>/` 将每位辩手的工作目录指向其独立子目录，且提示词 HARD RULES 明确禁止读取当前目录之外的任何文件（父目录、`meta.json`、其他辩手目录），但 `--dir` 只是进程当前工作目录，**不构成操作系统级文件或网络沙箱**。模型在理论上仍具备执行任意 shell 命令、读取父目录文件或发起外部网络请求的能力。
3. **运行环境建议**：
   - **切勿**在存放敏感文件、私钥、凭证或生产数据的目录树下运行本工具。
   - 若对不可信模型或高风险辩题进行实验，建议在受限用户、独立临时目录或容器环境中运行。
   - **不要修改 `~/.config/opencode` 全局配置**来迁就本工具。
4. **规避本地插件干扰（可选）**：若本机 `~/.config/opencode` 安装了重型插件导致额外工具调用或上下文膨胀，可在运行前设置环境变量 `DEBATE_OPENCODE_PURE=1`，编排器会自动向 `opencode run` 追加 `--pure` 标志以跳过本地插件加载。

## 7. 故障排查

- **找不到 `opencode` 可执行文件或未登录 / 模型不可用**：
  - 先在终端执行 `opencode --version` 确认命令在 `PATH` 中可用。
  - 检查三个默认模型（或自定义 YAML 中的模型 ID）在当前账号下是否已授权可用：`opencode run --model opencode-go/deepseek-v4.1-flash "ping"`。注意 `opencode-go/qwen3.8-flash` 中 `qwen` 与 `3.8` 之间没有连字符。
- **模型输出无效 / JSON 解析或 Gate 校验失败**：
  - 检查 `runs/<run_dir>/agents/<agent>/response_<suffix>.json` 与同目录下的原始事件流 `raw_<suffix>.jsonl`（以及轮次归档 `runs/<run_dir>/rounds/R*/<agent>/`）。
  - 编排器在检测到文件缺失、JSON 语法错误、schema 不符或机械 gate 未通过时，会自动附带具体错误项发起最多 `max_repair_retries`（默认 2）次修复重试。
  - 若连续重试后依然失败，为保证学术与工程诚实性，系统**绝不伪造响应**，而是将整次运行标记为 `aborted`（退出码 `3`）并完整保留现场产物。排查原因后可使用 `uv run debate run --resume runs/<run_dir>` 从失败轮次续跑。
- **续跑时 Session 丢失或过期**：
  - 当 `--session <ses_id>` 返回会话不存在、过期或无效错误时，`OpenCodeDebater` 会自动清除失效会话，不带 `--session` 重新发起调用，并通过 `rebuild_instruction` 指引模型基于最新的 `briefing_<suffix>.md` 与 `ledger_view_<suffix>.json` 重建上下文。
  - 该事件会自动记录在 `meta.json` 的 `session_rebuilt` 字段与 `accounting.json` 的调用记录中，无需人工干预。
- **单次调用超时**：
  - 默认单次超时时间为 `600` 秒，超时后会在同一会话内自动重试 1 次；若第二次仍超时则中止运行。可在配置文件顶层调大 `timeout_s`（例如 `timeout_s: 900`）后通过 `--resume` 继续。
- **Token 成本异常偏高或本地插件干扰**：
  - 若发现模型在 `raw_<suffix>.jsonl` 中调用了无关插件或耗时异常，可设置环境变量 `DEBATE_OPENCODE_PURE=1` 后重跑或续跑。
- **`Ctrl+C`（`SIGINT`）人工中断**：
  - 捕获中断信号后，编排器会将当前状态安全落盘为 `aborted`，以退出码 `130` 退出，并在终端打印对应的 `debate run --resume <run_dir>` 续跑命令。

## 8. 退出码

CLI 遵循固定退出码约定，便于脚本与自动化流程集成：

| 退出码 | 含义 | 说明 |
|---|---|---|
| `0` | 运行成功 | 完整走完辩论协议并产出裁决书（包含 `converged`、`majority`、`split` 与 `deadlocked` 所有裁决状态，以及 `--dry-run`） |
| `2` | 配置或参数错误 | YAML 语法/schema 校验失败、CLI 参数冲突（如同时指定辩题与 `--resume`、缺失必填辩题、非法枚举值） |
| `3` | 运行时失败 | `opencode` 调用失败、超时重试耗尽、结构/Gate 修复重试耗尽、或 `--resume` 目标目录缺失关键文件 |
| `130` | 用户中断（`SIGINT`） | 收到 `Ctrl+C` 中断信号，状态已保存为 `aborted`，可通过 `--resume` 续跑 |

## 9. 已知限制（v0 非目标）

当前版本（v0）聚焦于三方结构化账本与机械裁决闭环，以下特性明确不在本版本范围内：

- **固定 3 名辩手**：配置校验强制要求恰好 3 个智能体（`len(agents) == 3`），暂不支持 `N > 3` 扩展。
- **无独立裁判模型**：不存在第 4 个“裁判/主席 LLM”；所有框架汇总、状态转换与最终裁决书均由确定性代码机械生成。
- **无 Web UI**：仅提供命令行终端界面（基于 `typer` 与 `rich`）及 Markdown/JSON 文件产物。
- **无多辩论格式插件体系**：协议固定为 `R-1 -> R0 -> R1a -> R1b -> R2.. -> R-final -> R-endorse` 流水线。
- **无跨机器分布式执行与长期记忆**：所有状态保存在单次运行目录 `runs/<run_dir>/` 下，不同辩题运行之间不共享记忆库。
- **Steelman 抽样验证**：在 `R1a` 中每位辩手对两名 peer 均撰写重述，但在 `R1b` 验证阶段每位作者仅需验证其中一位 peer 对自己的重述（按确定性轮转分配），以控制轮次复杂度。
- **裁决书按状态机械分组**：`verdict.md` 中的共识与分歧完全依据账本中的论断状态（`accepted`、`stuck`、`contested`）与显式声明的 `cruxes` 机械归类，不调用模型做跨论断的语义主题聚类。
- **Crux 的支撑方/反对方依赖模型提供 `side_claims`**：若模型未在 `crux_notes` 中给出相关论断 ID，裁决书会诚实显示“（无）”，不会由模型或代码臆测。
- **内部重试的 raw 事件流**：同一次 `ask` 内的超时/结构修复重试复用该轮的 `raw_*.jsonl` 路径，最终保留最后一次调用的事件流；跨 `ask` 的尝试带有 `_attemptN` 后缀。

## 10. 开发与测试

### 源码与测试目录结构

```text
/home/shichenyang/Applications/debate-arena/
├── pyproject.toml                  # 项目元数据与脚本入口 debate = "debate_arena.cli:main"
├── agents.example.yaml             # 默认配置示例
├── README.md                       # 项目说明文档
├── src/debate_arena/
│   ├── __init__.py
│   ├── cli.py                      # Typer CLI 入口与退出码映射
│   ├── config.py                   # 配置模型、默认值、YAML 合并与语言/credence 解析
│   ├── models.py                   # Pydantic 数据模型、账本状态转换与规范化哈希
│   ├── store.py                    # 运行目录管理、原子文件写入与 resume 状态恢复
│   ├── orchestrator.py             # 多轮编排循环、并发调度、修复重试与终止判定
│   ├── anonymize.py                # Peer 映射、敏感词脱敏与防身份泄漏检查
│   ├── gates.py                    # 机械 Gate 校验与英文修复指令生成
│   ├── render.py                   # Rich 终端渲染与纯机械裁决书生成
│   ├── accounting.py               # Token 与美元成本统计持久化
│   ├── protocol/
│   │   ├── __init__.py
│   │   ├── prompts.py              # 英文提示词脚手架与各轮输出示例
│   │   └── rounds.py               # 轮次计划与每轮匿名 briefing / ledger_view 构建
│   └── debater/
│       ├── __init__.py
│       ├── base.py                 # Debater 协议接口与响应文件读取校验
│       ├── opencode.py             # OpenCodeDebater 子进程调用、JSONL 解析与会话重建
│       └── mock.py                 # MockDebater 离线脚本（收敛、死锁、错误修复测试用）
└── tests/
    ├── conftest.py                 # 测试共享构建辅助函数
    ├── test_config.py              # 配置优先级、语言检测与参数校验测试
    ├── test_ledger.py              # 论断状态机、操作限制与账本哈希测试
    ├── test_gates.py               # 机械 Gate 覆盖率与可证伪条件启发式测试
    ├── test_anonymize.py           # 匿名映射对称性与模型/人设防泄漏测试
    ├── test_verdict.py             # 裁决状态判定与中英文裁决书机械渲染测试
    ├── test_resume.py              # 原子写入、断点跳过与会话丢失重建测试
    ├── test_opencode_parser.py     # 命令参数构建、JSONL 流解析与超时/修复循环测试
    └── test_integration_mock.py    # 基于 MockDebater 的端到端收敛、死锁与并发集成测试
```

### 运行测试

运行全部离线单元与 Mock 集成测试（不消耗真实模型 Token）：

```bash
uv run pytest -q
```

执行真实模型的端到端 smoke 验收测试：

```bash
uv run debate run "自由意志是否存在？" --cross-rounds 1 --out runs/smoke
```

### 环境与仓库规范说明

- 本项目运行与测试**不会修改 `~/.config/opencode` 下的任何全局配置**。
- 本工作区默认**不执行任何 `git commit` 或版本库变更操作**，运行产物均输出在 `runs/` 下（已列入 `.gitignore`）。
