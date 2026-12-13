# 构建任务：debate-arena v0 — 结构化多智能体哲学辩论 CLI

## 0. 角色与最终目标

你是一名资深 Python 工程师。请从零构建一个可运行的一次性 CLI 工具 `debate`，位于 `/home/shichenyang/Applications/debate-arena`。

系统功能：3 个由本机 opencode 驱动、使用不同模型的辩手，围绕一个主观辩题（哲学命题、未来推测等，无 ground truth），进行多轮结构化辩论，最终产出一份所有辩手签字的裁决书（Markdown）和完整过程记录（JSON）。

这不是"让三个模型自由聊天"。核心设计是：论断账本（claim ledger）、steelman 验证、机械可判定的 gate、可断点续跑的编排器。请严格按本规格实现，不要自行简化其中任何机制。如果某个要求技术上不可行，停下来报告，不要静默降级。

## 1. 已确认的环境事实（直接使用，不要重新验证）

本机已实测可用：

- 三个模型的准确调用 ID：
  - `opencode-go/deepseek-v4.1-flash`
  - `opencode-go/glm-5.3-flash`
  - `opencode-go/qwen3.8-flash`（注意：qwen 与 3.8 之间没有连字符）
- 调用命令模板：
  ```bash
  opencode run --model <provider/model> --dir <工作目录> --format json --auto --title "debate-<run-id>-<agent>" "<短指令>"
  ```
- 首次调用不带 `--session` 时创建新会话；会话 ID 出现在 JSONL 每一行事件的顶层字段 `sessionID`（形如 `ses_...`）。
- 后续轮次加 `--session <ses_id>` 续接同一会话；已实测模型能记住上一轮内容。
- `--format json` 输出 JSONL 事件流，主要事件类型：
  - `step_start`
  - `text`：模型正文在 `part.text`
  - `step_finish`：token 用量在 `part.tokens`，成本在 `part.cost`
- `--auto` 自动批准权限（非交互运行必需）。
- `--dir` 指定运行目录；每个辩手使用独立工作目录实现隔离。
- 每次调用自带约 5 万 input tokens 的 harness 上下文，必须做成本记账。token 预算不是限制。
- 不允许修改 `~/.config/opencode` 下的全局配置。
- 环境：uv 0.11.7、Python 3.13 可用。

## 2. 技术栈与目录结构

技术栈：Python 3.11+，uv 管理；依赖 typer、rich、pydantic>=2、pyyaml、pytest。

```
/home/shichenyang/Applications/debate-arena/
  pyproject.toml            # [project.scripts] debate = "debate_arena.cli:main"
  README.md                 # 中文
  agents.example.yaml
  .gitignore                # runs/, .venv/, __pycache__/
  src/debate_arena/
    __init__.py
    cli.py                  # typer 入口
    config.py               # 配置模型与默认值
    models.py               # pydantic 数据模型
    store.py                # run 目录、ledger 持久化、resume
    orchestrator.py         # 轮次循环、gate、终止判定
    anonymize.py            # 匿名化映射
    gates.py                # 机械 gate 检查
    protocol/
      __init__.py
      rounds.py             # 各轮 briefing 构建
      prompts.py            # 英文脚手架模板
    debater/
      __init__.py
      base.py               # Debater 抽象
      opencode.py           # OpenCodeDebater
      mock.py               # MockDebater（测试用）
    render.py               # 实时终端输出 + verdict.md 渲染
    accounting.py           # token/成本记账
  tests/
    test_config.py
    test_ledger.py
    test_gates.py
    test_anonymize.py
    test_verdict.py
    test_resume.py
    test_integration_mock.py
```

## 3. 数据模型（pydantic，写入 models.py）

### 3.1 Claim（论断，账本核心）
```
id: str                  # 不透明全局 ID：c001, c002...（禁止用 A1/B2 编码作者）
author: str              # 内部作者标识（仅编排器可见，永不进入 peer briefing）
text: str
confidence: float        # 0..1
status: open | accepted | contested | withdrawn | stuck
created_round: int
updated_round: int
reviews: list[Review]
rebuttals: list[Rebuttal]
```
状态规则：
- 新论断 = `open`
- 所有非作者辩手都 `accept` → `accepted`
- 任一非作者 `rebut` 且 rebuttal 未被作者回应/未被撤回 → `contested`
- 作者在下一轮未回应针对自己的 rebuttal → `withdrawn`
- `contested` 连续 2 轮状态无变化 → `stuck`（分歧固化，不再要求审查，转入 crux 列表）

### 3.2 Review / Rebuttal
```
Review: {reviewer, claim_id, verdict: accept|rebut|hold, reason, evidence[]}
Rebuttal: {id: r001..., claim_id, author, reason, evidence[], addressed: bool, conceded: bool}
```
`rebut` 必须带具体理由（反例、矛盾、缺失前提、经验证据）；"我不同意"不算。由编排器创建 Rebuttal 记录。

### 3.3 Position
```
statement: str
premises: list[str]      # 本体论/伦理/认识论前提
confidence: float
credence: float | null   # 仅 credence 开启时
bottom_line: str         # 一句话立场（终局轮必填）
```

### 3.4 AgentResponse（所有轮次共用的超集 JSON，按轮次校验必填字段）
```json
{
  "agent": "A",
  "round": "blind",
  "framing": {
    "interpretations": ["..."],
    "definitions": [{"term": "...", "definition": "..."}],
    "scope_notes": ["..."],
    "sub_questions": ["..."],
    "credence_applicable": true
  },
  "position": {"statement": "...", "premises": ["..."], "confidence": 0.7, "credence": 0.65, "bottom_line": "..."},
  "claims": [{"text": "...", "confidence": 0.8, "evidence": ["reasoning: ...", "web: <url>"]}],
  "reviews": [{"claim_id": "c001", "verdict": "accept|rebut|hold", "reason": "...", "evidence": ["..."]}],
  "claim_ops": [{"op": "revise|withdraw|add", "claim_id": "c002", "text": "...", "confidence": 0.7, "reason": "..."}],
  "rebuttal_responses": [{"rebuttal_id": "r001", "response": "...", "concede": false}],
  "position_change": {"changed": true, "attribution": ["c004", "r002"], "explanation": "..."},
  "crux_notes": [{"type": "definition|value|empirical|logical", "text": "..."}],
  "steelman": [{"target_peer": "Peer-1", "restatement": "...", "strongest_remaining_objection": "..."}],
  "steelman_review": [{"about_me_from_peer": "Peer-1", "accurate": true, "missing": "", "correction": "..."}],
  "endorsements": [{"statement_id": "S1", "rating": "endorse|acceptable|reject", "reason": "..."}],
  "gate": {"unaddressed_rebuttals": [], "reviewed_all_open_claims": true, "what_would_change_my_mind": "...", "sign_ready": true},
  "chair_note_response": "...",
  "notes": "..."
}
```
必填字段按轮次（见第 4 节）；未列出的字段可省略。所有自由文本内容使用辩题语言；JSON key 保持英文。

### 3.5 Ledger（单个 JSON 文件，唯一事实来源）
```
topic: str
language: str
credence_enabled: bool
framing: {question, interpretations[], definitions[], sub_questions[]}
claims: list[Claim]
positions: {agent: Position}
cruxes: list[{id, type, description, side_claims[]}]
round_history: list[{round, timestamp, summary, ledger_hash}]
chair_notes: list[{id: n001, round, text}]
status: in_progress | settled | deadlocked | aborted
```

## 4. 辩论协议（精确轮次定义）

总轮次：框架轮 → 盲答 → steelman（可能多轮重试）→ 交叉审查 ×N（默认 3）→ 终局 → 背书 → 裁决。

每一轮的执行方式：编排器为每个辩手生成独立 briefing（`briefing_rN.md` + `ledger_view_rN.json`，均写入其工作目录），然后用短指令调用 opencode：
```
Read briefing_rN.md and ledger_view_rN.json in the current directory, follow the briefing exactly, and write your structured response to response_rN.json.
```
辩手写文件，编排器读文件并校验。

### R-1 框架轮（并行，互相不可见）
输入：辩题、自己的 persona（若启用）。
输出（response 必填 `framing`）：2-3 种诠释、关键术语定义、范围边界、子问题、`credence_applicable`。
编排器：不调用 LLM 做语义合并。机械汇总为 `framing.json`：
- question = 原辩题
- interpretations = 三方诠释并集（标注提出者匿名标签）
- definitions = 术语表；同一术语多个定义并列为竞争定义 D1/D2
- credence_enabled 由三方多数决定（config 可强制覆盖）
R0 briefing 附上该 framing，要求每个辩手声明 `interpretation_used`（若不同意则明确说明）。

### R0 盲答（并行，互相不可见）
输入：辩题、framing、自己的 persona。
输出（必填 `position` + `claims`）：立场、前提假设清单、3-8 条核心论断（每条带置信度与证据标记）、初步 crux、`what_would_change_my_mind`。credence 开启时必填 `position.credence`。
编排器：为每条论断分配不透明 ID（c001...），建账本；存各 agent 的 position。

### R1 Steelman 验证（两阶段）
阶段 A（并行）：每个辩手收到匿名化的另外两方 position 与 claims，输出 `steelman`：对每个 peer 重述其立场与核心论证的**最强版本**，并给出"我认为仍然存在的最强反驳"；附 `crux_notes`。
阶段 B（并行交付验证）：编排器把"某 peer 对你立场的 steelman 重述"匿名转给本人，本人输出 `steelman_review`：`accurate` 或指出遗漏/误读（具体到哪一点）。
- 若不准确：把反馈回传给重述作者重写（`max_steelman_retries`，默认 2）。
- 重试后仍不准确：编排器把本人的 correction 文本作为"权威描述"直接记入账本，标记 `steelman_disputed`，继续流程（不无限死锁）。
- 全部准确或被记录后进入交叉审查。

### R2..R2+N-1 交叉审查（每轮并行，默认 3 轮）
每个辩手输入：自己的历史立场与论断、匿名化账本视图（含每条论断的 reviews/rebuttals）、针对自己论断的未回应 rebuttals、crux 列表、自己的 steelman 反馈、chair note（若有）。
必须完成（缺一即 gate 不通过，触发修复请求）：
1. 对账本中所有 `open`/`contested` 且非自己作者的论断逐条给出 `accept|rebut|hold` + 理由。
2. 回应所有针对自己论断的 rebuttals（`rebuttal_responses`），或让步（concede=true → 论断 withdrawn）。
3. 可选修订/撤回自己的论断，或新增论断（每轮最多 2 条）。
4. 若立场发生变化：`position_change.changed=true` 且必须给出 attribution（具体 claim/rebuttal ID），无归因的改立场无效，gate 不通过。
5. 更新 `crux_notes`。
6. 声明 gate：`unaddressed_rebuttals`、`reviewed_all_open_claims`、`what_would_change_my_mind`。

编排器每轮结束：
- 应用状态转换（accept/contested/withdrawn/stuck）。
- 计算 ledger_hash；若连续 2 轮 hash 不变 → 无进展，终止辩论进入终局（状态记 deadlocked，除非终局后收敛）。
- 若全员 gate 通过且本轮账本无实质变化 → 进入终局。
- 达到 max_cross_rounds（默认 3）→ 强制进入终局。

### R-final 终局（并行）
输出（必填 `position` 含 `bottom_line`）：最终立场、前提、置信度、credence（若开启）、`what_would_change_my_mind`、`sign_ready=true`。
编排器：把三方 bottom_line + 立场摘要匿名化为 S1/S2/S3（映射隐藏，顺序随机但记录在 meta）。

### R-endorse 背书（并行）
每个辩手看到 S1/S2/S3（不含作者信息），输出 `endorsements`：对每条 `endorse|acceptable|reject` + 一句话理由。自己的那条评分不计入统计。
统计规则（每条 statement 只统计非作者的 endorse）：
- 某条被两位非作者都 endorse → `converged`（全体收敛到该立场）
- 某条被恰好一位非作者 endorse → `majority`（2/3 主流立场）
- 否则 → `split`（无多数，分歧已定位）
若辩论曾因轮次上限/无进展被强制结束且背书未收敛 → 状态记 `deadlocked`。

### 裁决书生成
纯机械组装，**不允许调用 LLM 自由撰写或润色**：
- 共识部分 = 状态为 accepted 的论断（按主题分组）
- 分歧部分 = stuck/contested 论断 + crux 列表（含类型：定义/价值/经验/逻辑）
- 各辩手最终陈述 = bottom_line + 立场 + 置信度 + 什么会改变想法
- 背书矩阵 + 主流/少数判定
- credence 表（若开启）：每人最终 credence、中位数、范围、关键不确定性
- 签字区：每个辩手声明"签署确认本文书忠实呈现各方立场与分歧"（由编排器按 final response 填充，非认同结论）

## 5. Gate 与终止（机械规则，写入 gates.py）

单个辩手的 gate 通过条件（全部满足）：
1. 无未回应的、针对自己论断的 standing rebuttal。
2. 已审查账本中全部 `open`/`contested` 且非自己作者的论断（覆盖检查，机械比对 claim ID 集合）。
3. steelman 已验证或被记录为 disputed（R1 后恒满足）。
4. `what_would_change_my_mind` 非空且不是空话（至少 20 字符，且不得是"如果有更强的论证"这类模板句——用简单启发式检查关键词即可，例如必须包含具体条件词）。
5. credence 开启时提供数值 credence（0..1）。
6. 状态非 `withdrawn` 的自有论断都有置信度。

运行级终止：
- 正常：全员 gate 通过 + 新一轮账本 hash 不变 → final。
- 强制：cross_exam 达到上限，或连续 2 轮 hash 不变 → final（若背书未收敛则 deadlocked）。
- 中断：SIGINT → 状态 aborted，打印 resume 命令，退出码 130。

## 6. opencode 集成层（debater/opencode.py）

```python
class Debater(Protocol):
    def ask(self, briefing_path: Path, ledger_view_path: Path, response_path: Path, round_name: str) -> AgentCallResult: ...
```
- `OpenCodeDebater` 实现：
  - 每轮调用一次 `opencode run`，命令见第 1 节；消息为文件指针短指令（见第 4 节），不把长 prompt 放进命令行。
  - `--dir` 指向 `run_dir/agents/<agent>/`；briefing、ledger_view、response 均在该目录，文件名带轮次。
  - 首次调用不带 `--session`；从 JSONL 任一事件提取 `sessionID` 存入 meta；后续轮次带 `--session`。
  - 解析事件流：拼接所有 `type=="text"` 的 `part.text` 仅作日志；结构化结果只认 `response_rN.json`。
  - 校验 response.json（pydantic）。失败 → 发送修复指令（"response 文件无效：<errors>，请重写该文件"），最多重试 2 次；仍失败则本轮失败，整次 run 标记 aborted 并保留全部原始产物，不静默伪造。
  - 超时（默认 600s/次）→ 重试 1 次（同 session）；再失败则报错。
  - 从 `step_finish` 累计 `tokens` 与 `cost` 到 accounting。
  - 并发：同一轮内 3 个辩手用 asyncio 并行执行。
- 隔离规则：
  - 辩手只能读自己目录下的 briefing/ledger_view；peer 内容由编排器匿名注入，不允许读其他 agent 目录。
  - peer 视角内称呼固定为 Peer-1 / Peer-2（每个 viewer 的映射稳定，记录在 meta）。
  - 所有 peer 可见文本禁止出现模型名、provider、内部 agent 字母、persona 标签。
- 续跑降级：resume 时会话丢失则新建 session，用最近账本 + 最近 briefing 重建上下文，meta 中记录 `session_rebuilt`。
- debater/mock.py：按脚本返回预设 response，用于离线测试收敛与死锁场景。

## 7. 配置与 CLI

默认配置（agents.example.yaml，也作为缺省内置值）：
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
- `personas: false` 时所有人设替换为统一中性角色，仅靠模型差异产生多样性。
- `credence: auto` 由 R-1 三方 `credence_applicable` 多数决定；always/never 强制。
- 语言：`auto` 时用简单启发式检测辩题（CJK 字符占比 > 20% → zh，否则 en）；所有辩手正文强制使用该语言，脚手架指令为英文。

CLI（typer）：
```
debate run "辩题" [--config PATH] [--out DIR] [--no-personas]
                  [--credence auto|always|never]
                  [--human none|after_steelman|before_final]
                  [--cross-rounds N] [--dry-run] [--verbose]
debate run --resume RUN_DIR
```
- `--dry-run`：只打印轮次计划与每次 briefing 的大小，不调用模型。
- `--mock`（隐藏测试用）：用 MockDebater 跑完整协议。
- 退出码：0 成功（含 split/deadlocked 裁决书）；2 配置/参数错误；3 运行失败；130 SIGINT。
- 人类断点：暂停并展示 steelman 摘要 + crux 候选，提示输入一条可选意见（空行继续）。意见作为 `chair_note`（n001）注入下一轮 briefing，辩手需在 `chair_note_response` 中回应；它不是论断、不参与 gate、不算票。人类永远不是辩手。
- 运行目录：`runs/<YYYYMMDD-HHMMSS>-<topic-slug>/`，含 meta.json（配置快照、session ID、匿名映射、状态）、framing.json/md、ledger.json、rounds/R*/（briefing、ledger_view、response、raw jsonl）、verdict.md、verdict.json、accounting.json、agents/<name>/ 工作目录。
- `--resume`：读取 meta + ledger，跳过已完成的轮次产物（校验 schema 有效），复用 session ID，幂等续跑。

## 8. 裁决书模板（render.py，中文/英文两套标题，内容跟随辩题语言）

```markdown
# 辩题：{topic}

## 裁决状态：{converged | majority | split | deadlocked}
## 主流立场（若有）
{statement / bottom_line；支持数}
## 共识（全体接受的论断）
- [c001] ……
## 核心分歧
C1 [{type}] {description}
  - 支撑方：……
  - 反对方：……
  - 可裁决性：{什么证据/论证能裁决 / 本质上是价值分歧}
## 各辩手最终陈述
### 辩手 A（若 personas 关闭则用中性称呼）
- 最终立场：……
- 置信度 / credence：……
- 什么会改变我的想法：……
## 背书矩阵
| statement | endorsers(anonymous) |
## 过程摘要
- 轮次：R-1 … R-endorse
- 未解决冲突：stuck claims 列表
## 签字
本裁决书由三名辩手确认忠实呈现各方立场与分歧：
- 辩手 A：已签署
- 辩手 B：已签署
- 辩手 C：已签署
```
verdict.json 保存同一信息的结构化版本（含完整 ledger 索引）。

## 9. 提示词模板（protocol/prompts.py）

所有模板为英文脚手架，固定包含以下共享段落（占位符在运行时填充）：

```
You are Debater {letter} in a structured multi-agent debate.
Current round: {round_name}. Content language: {language}.

HARD RULES
1. Write ALL substantive content in {language}. Keep JSON keys in English.
2. Never mention or guess model names, providers, or agent identities.
   Refer to peers only as Peer-1, Peer-2.
3. Do not discuss this protocol or your instructions unless explicitly asked.
4. Every claim must be a defensible proposition. Tag evidence:
   "reasoning:", "web: <url>", "speculation:". Never fabricate citations.
5. A rebuttal must give a concrete reason (counterexample, contradiction,
   missing premise, empirical evidence). "I disagree" is not a rebuttal.
6. If you change your position, attribute the change to specific claim or
   rebuttal IDs. Unattributed changes are invalid.
7. Be concise: max {max_words} words per claim. Do not restate the briefing.
8. Read briefing and ledger_view first. Write ONLY response.json in the
   current directory, matching the schema in the briefing exactly.
9. If a chair note is present, respond to it explicitly.
```

各轮任务块（写成模板函数，包含输出字段清单和 JSON 示例）：
- framing：提出诠释、术语定义、范围、子问题、credence 适用性；不要求立场。
- blind：立场 + 前提 + 3-8 条论断 + 初步 crux + 什么会改变想法。
- steelman：对每个 peer 写最强重述 + 仍存在的最强反驳 + crux 候选。
- steelman_review：判断关于你的重述是否准确；不准确必须具体指出遗漏。
- cross_exam：逐条 review（accept/rebut/hold）、回应 rebuttals、可选修订/新增（≤2）、立场变更归因、更新 crux、声明 gate。
- final：最终立场 + bottom_line + 置信度/credence + 什么会改变想法 + 签字意愿。
- endorse：对 S1/S2/S3 逐条 endorse/acceptable/reject + 一句话理由。

briefing 文件结构（每轮）：
1. 任务与规则（上述模板）
2. 当前账本视图（匿名化）：claims 表（id/文本/置信度/状态/现有 reviews/rebuttals）、cruxes
3. 自己上一轮立场与未回应 rebuttals
4. chair note（如有）
5. 输出 schema + 一个最小 JSON 示例

## 10. 测试、验收与非目标

测试：
- 单元测试：配置解析与优先级、claim 状态机、gate 覆盖检查、匿名化映射、verdict 渲染、resume 幂等、语言检测。
- Mock 集成测试：
  - 收敛场景：3 个 mock 辩手 2 轮内互相 accept → 状态 converged。
  - 死锁场景：始终互相 rebut → 到上限后仍产出裁决书，状态 deadlocked/split。
  - 无效 JSON：首次返回坏 JSON → 修复成功；连续失败 → run aborted 且产物完整。
- 真实 smoke test（交付前必须实际跑一次）：
  ```bash
  cd /home/shichenyang/Applications/debate-arena
  uv run debate run "自由意志是否存在？" --cross-rounds 1 --out runs/smoke
  ```
  验收：生成 runs/smoke/*/verdict.md、verdict.json、ledger.json、accounting.json；三个 session 均被创建并续接；无解析失败。
- 匿名化检查（测试断言）：所有 peer briefing 中不出现模型 ID、provider 名、peer 的内部字母或 persona 原文。
- resume 检查：中断后用 `--resume` 完成，不重复已完成的模型调用。
- 并发检查：mock 中给每次调用加延迟，验证同一轮 3 个调用并行（总耗时接近单次而非三倍）。

验收清单（全部满足才算完成）：
1. `uv run debate run ...` 端到端跑通，产出完整裁决书。
2. 协议全部轮次实现，无跳过。
3. gate 与终止逻辑有单元测试覆盖。
4. resume 可用且幂等。
5. 成本记账准确（每次调用的 tokens/cost 汇总）。
6. README（中文）包含：快速开始、配置说明、协议说明、成本提示、`--auto` 安全风险、故障排查。
7. `pytest` 全绿。
8. 不修改全局 opencode 配置，不提交 git（除非用户要求）。

非目标（v0 不做，但代码结构需为其预留）：
- N>3 辩手扩展、独立裁判角色、Web UI、多辩论格式插件、跨机器分布式、长期记忆。

## 11. 实施顺序（每步自测后再进入下一步）

1. 项目骨架 + pyproject + 配置模型 + 数据模型 + 单元测试。
2. OpenCodeDebater：单会话 echo 测试（调用真实模型一次，验证 session 捕获与 JSONL 解析）。
3. Ledger + gate + 匿名化 + mock 协议全流程（离线跑通收敛/死锁场景）。
4. 真实三轮小辩题端到端，修 prompt 与解析问题。
5. verdict 渲染 + resume + 成本记账 + README + 最终验收清单。

完成后报告：目录树、测试结果、smoke run 的裁决书路径、总 token/成本、已知限制。
