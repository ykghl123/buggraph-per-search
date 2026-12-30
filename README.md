# bugsearch：已知 Bug 裂变与范围内主动发现

> 相关项目：[buggraph](https://github.com/ykghl123/buggraph)（BugGraph 建图 skill）、[bugsearch-hackathon](https://github.com/ykghl123/bugsearch-hackathon)（缺陷种子裂变 Agent）。

将整个 `bugsearch/` 目录一起部署，分析仅依赖 Python 3.12+ 标准库。默认不执行任何业务代码。分析成功生成 `RD方案.md`（方案格式另有 `plan.json`），stdout 为 JSON。已知 Bug 的 legacy/off 和 legacy/static 保留原 stdout 字段，静态结论见报告。主动发现、动态验证、裂变会话或 fusion/static 可查看 `conclusions`：`confirmed_bugs` 按独立修复根因去重，`root_groups` 含未决组；`deviations` 是 `leads` 中的静态偏差，回归范围可与线索交叉。

本仓库不包含三图数据、业务源码或运行产物；`test_*.py` 和 `compare_*.py` 中的代码片段均为运行时临时生成的合成最小样例。请勿将图谱文件、`plan.json`、`verify_tasks.json`、`verdicts.json`、`RD方案*.md` 等分析产物提交到公开仓库。

## 使用提示词

在支持 Skill 的 AI 编程工具中（如 Claude Code）调用这个 skill 时，建议明确写出以下信息：Bug JSON 或 Issue 单卡、三图目录、同版源码根目录（如有）、`fusion` 或 `legacy` 策略、是否需要两步验证，以及最终报告路径。推荐提示词：

```text
请使用 bugsearch skill 对这个 Bug 做 BUG 裂变分析。
Bug 输入：<Bug JSON 绝对路径或 Issue 单卡 URL>
三图目录：<code_graph.json、prd_graph.json、merged_graph.json 所在目录>
源码根目录：<同版源码父目录；没有源码时写“无”>
使用 fusion 策略。先生成 BUG裂变方案，重点展示“裂变出的候选清单”A/B/C 表；再结合候选函数、需求描述和源码验证 A、B 级候选，最后输出 RD方案_已验证.md。
不要修改业务源码，不要执行未授权的业务程序。
```

若要脚本直接调用模型，再补充：`第一步和第二步都使用模型，配置文件为 <LLM_CONFIG_TOML 绝对路径>`。没有模型配置时，Agent 可通过 `verify_tasks.json` 完成第二步；不要在提示词中粘贴 API Key。

## 命令示例

在本目录执行，`G` 是同批三图目录，`B` 是已知 Bug JSON，`S` 是授权的同版源码根目录。后两条仅在已部署、获授权的隔离测试环境使用，`RUNNER` 是登记名。

```sh
python3.12 -IB skill.py --graphs "$G" --bug "$B" --verify off
python3.12 -IB skill.py --graphs "$G" --bug "$B" --source-root "$S" --strategy fusion
python3.12 -IB skill.py --graphs "$G" --issue-card "$CARD_URL" --strategy fusion
python3.12 -IB skill.py --graphs "$G" --discover --term '默认关闭' --source-root "$S"
python3.12 -IB skill.py --graphs "$G" --discover --feature-id 500 --rule-id 101 --source-root "$S"
python3.12 -IB skill.py --graphs "$G" --bug "$B" --source-root "$S" --strategy fusion --fission-mode exploratory --fission-rounds 3
python3.12 -IB skill.py --graphs "$G" --discover --repo shop --source-root "$S" --verify dynamic --test-adapter "$RUNNER"
python3.12 -IB skill.py --graphs "$G" --bug "$B" --source-root "$S" --verify dynamic --test-adapter "$RUNNER" --verify-rounds 3
```

## 两步方案：A/B/C 候选表 + 大模型验证

已知 Bug 单种子默认 `--format plan`，结果目录含 `RD方案.md` 与 `plan.json`。`--format legacy` 恢复旧报告；主动发现、多轮裂变、动态复验和历史回放自动使用旧格式，stdout `format` 字段标明实际格式。

```sh
# 第一步：生成方案（可选 --plan-llm 让模型补写相关功能、可能表现并建议分级）
python3.12 -IB skill.py --graphs "$G" --bug "$B" --source-root "$S" --strategy fusion --out "$RUN"
# 第二步 A：导出任务，由 Agent 判定后合并
python3.12 -IB verify.py tasks --run "$RUN"
python3.12 -IB verify.py merge --run "$RUN" --verdicts "$RUN/verdicts.json"
# 第二步 B：直接调用 OpenAI 兼容接口
BUGSEARCH_API_KEY=... python3.12 -IB verify.py llm --run "$RUN" --llm-config ~/.config/bugsearch/llm.toml
# 或一次完成两步
python3.12 -IB skill.py --graphs "$G" --bug "$B" --source-root "$S" --strategy fusion --out "$RUN" \
  --plan-llm --llm-verify --llm-config ~/.config/bugsearch/llm.toml
```

| 层级 | 规则 |
|---|---|
| A | 直接调用种子方法；与种子同类、同名族且结构相似的实现 |
| B | 业务功能关联、2～3 层间接调用、下游依赖、同类结构 |
| C | 仅名称或结构相似、共用依赖、待审调用、测试方法 |

- `verify_tasks.json` 每项含签名、文件、带行号源码（最多 160 行，已隐藏密码/令牌类字面量）、需求原文、调用关系和判定说明；`tasks` 未带源码时可用 `--source-root` 补读，路径不得逃逸根目录，且方法名须出现在行范围内。
- 判定：`CONFIRMED` 确认存在 / `SUSPECTED` 疑似 / `NOT_BUG` 不存在 / `INSUFFICIENT` 证据不足；关系：`PROPAGATED` 随种子修复 / `INDEPENDENT` 独立缺陷。没有有效证据行的 `CONFIRMED` 降为 `SUSPECTED`。
- 模型配置 `llm.example.toml`：`model`、`url`、`api_key_env`，可选 `timeout`。拒绝明文 `api_key`；密钥只从环境变量读取，不写入文件、日志或报错。请求 temperature 0、JSON 模式，`deepseek*` 关闭 thinking；408/409/429/5xx 指数退避重试，响应缓存在 `$RUN/llm_cache`。
- 输出 `RD方案_已验证.md`、`verdicts.json`；`plan.json` 与 `RD方案.md` 不变。大模型判定是静态审查，不提升 E 级证据，不计入 `confirmed_bugs`。

## Issue 单卡

`--issue-card` 仅读用户指定的 HTTPS Bug 单卡，需要已登录且获授权的本地 `issue-cli`。不读其他卡、评论或旧报告，不输出原始卡片载荷。卡片预期和实际明确时沿用原有 Bug JSON 分析；缺一项或两项时自动进入 `mode=card_navigation`，输出 `RD方案.md`，保留卡片报告原话、标注未知，PRD 相似条款只作为导航，新增确认数为 0。示例 URL 形态为 `https://issues.example.com/issues/<space>-<seq>/show`；接入其他问题跟踪系统时，请调整 `core/card_client.py` 中的 `CARD_HOST`、路径规则和本地 CLI 名称。

定位模式可选 `--source-root "$SOURCE_ROOT"`（各仓库父目录）。它只查询该卡的代码关联，将可解析的代码评审或合入提交和本地仓库匹配；只读指定提交，不读取当前工作树、不拉代码。图中源码摘要对不上时，只展示变更文件，不把图里的方法认作该提交的实现。关联不可用时仍出带缺口的定位报告；关联提交不等于修复提交。不使用盲测材料或旧锚点补齐。

需要进入完整分析或复验时，才用 `--seed-supplement /path/to/supplement.json`。接受 `expected_behavior`、`actual_behavior`、`repro_steps`、`input_data`、`confirmed_anchors`；不能覆盖卡片已有事实。卡片状态为非缺陷或无法复现时仍返回 `localization=review_status`、`report=null`，不创建报告。盲测不读卡片正文，也不查询代码关联。

## 盲测与指定提交回放

```sh
python3.12 -IB skill.py --graphs "$G" --bug "$ORIGINAL_BUG_JSON" --blind
python3.12 -IB skill.py --graphs "$G" --issue-card "$CARD_URL" --blind
python3.12 -IB skill.py --graphs "$G" --bug "$B" --source-root "$SOURCE_ROOT" \
  --revision-repo "$REPO" --revision "$FULL_COMMIT_ID" --strategy fusion
```

- **盲测**：原始 Bug JSON 只允许编号、标题、描述、输入、步骤、预期、实际，缺项保持未知；卡片模式只使用单卡标题与状态，可从本地补充原始事实。只定位最多三个文本入口。指定同版源码根目录时只读取落点文件，要求图中的源码摘要匹配，并排除常见测试目录和测试文件。输出 `prediction.json`，其中包含预测、图与所读源码的摘要；stdout 的 `prediction_sha256` 可校验文件是否被改写。重复要用新目录。该命令不读取旧预测、答案文件或历史回包；图和种子须由调用方事先确认未混入答案。
- **指定提交回放**：`--source-root` 是源码仓库的共同父目录，`--revision-repo` 是图中路径使用的仓库别名。只读该仓库在完整提交 ID 中的普通业务源码文件，图中 `File.sha256` 或方法 `file_sha256` 必须匹配。缺对象、缺文件或图陈旧时直接报错。`RD方案.md` 和 stdout 记录提交与图摘要；结果是静态分析，不是回归测试结果。

两种模式不能同时使用，也不能加动态复验、多轮裂变或无种子主动发现。原有命令和入口保持不变。

## 主动发现

`--discover`、`--bug` 和 `--issue-card` 三选一。主动发现至少指定一个范围：`--term` 字面匹配名称、标题或条款；`--feature-id` 取功能后代，`--rule-id` 取单条规则或验收节点（均为融合 ID）；`--repo` 精确匹配 source_project；`--source-path` 取相对文件或子目录。约束取交集，未匹配不扩大。先校验三图并按元数据选取方法，再打开授权文件；无 `--source-root` 时只看三图。`--verify off` 跳过规则核对，不关闭已授权的局部源码检查。

`--discover-strategies A1,A2,A3,A4,A5` 可选子集。A1 检查简单参数自比较、重复/相反条件、恒定分支及自赋值，排除注释、字符串和浮点自比较。A2 从条款核对数量、开关、默认、必填、状态、返回及直接赋值（如 `输出字段 enabled 应与输入 enabled 一致`）。A3 按功能、契约或接口分组，对比有各自 E2 依据的平行实现，包括跨仓渠道；不凭方法名断言角色。A4 检查状态、重复写入、字段丢失和集合转换等局部迹象。A5 核对验收条款、前置条件及可建模的输入预期；只有 EXERCISES 不算业务实现，缺测试不证明存在偏差。

初始分级 A（明确 E2 偏差）、B（高价值待核查）、C（逻辑线索）、D（材料或覆盖缺口）、CONTROL（明确排除），不替代验证状态。无实现的缺口不虚构候选。`discovery` 提供范围、预算、节点、核对数、分级、缺口、截断和停止原因。默认 `--max-methods 500 --max-rules 200 --max-findings 20 --max-discovery-seeds 3`。无种子结果按分级排序，shortlist 分数为 null。默认不递归；显式开启 fusion 会话后，初筛作为第 0 轮，保留的候选占用全局预算，仅合格起点可在原范围内扩展。

## 动态验证协议

`--verify dynamic` 先静态核对。仅处理唯一、无冲突、适用的 E2 偏差；从目标自身规则推导失败输入和单变量正常对照。目前支持部分布尔默认值、必填、恒定返回和数量边界，不能可靠推导时受阻。`--verify-rounds 1`（1..20）、`--max-verify-candidates 10`（1..500）、`--verify-timeout 30`（每对输入 1..600 秒）仅限动态。相同候选、仓库、快照、规则及静态上下文复用整组结果，不跳过组内复验。`dynamic` 给出用量、状态和原因。

登记表 `core/probe.py:LOCAL_ADAPTERS` 交付时为空。部署维护者审核隔离、环境复位、版本核实、日志来源和禁止生产访问后，才能将名称映射到固定绝对可执行文件及固定参数元组；隔离由适配器及部署环境保证，脚本本身不提供沙箱。用户必须明确授权并指定名称。禁止将输入路径、图谱、PRD 或源码当程序执行。每轮固定命令通过 stdin 接收一个 UTF-8 JSON 对象，恢复相同初始状态执行失败输入与正常对照，通过 stdout 返回一个 JSON 对象，不经过 shell。

- 请求：`core.probe.request_for(row)` 加从 1 起的 `round`。包含 `candidate_id, repository, code_node_id, snapshot`（融合图批次摘要）、`rule_id, rule, input, expected, control:{input,expected}, preconditions`。适配器需独立核对实际运行版本与批次对应，不能只回显版本。
- 成功返回：原样 `request`、`status:"ok"`、`duration_ms`、`source`、`environment`、`reset:true`、布尔 `simulated`、实际 `version`、`actual`、`control_actual`，可带 `initial_state`。失败返回原请求、具体 status（例如 environment_error、execution_error、unsupported）、reason。多轮环境或观测不一致为 UNSTABLE；超时、环境不可用、版本不符或对照失败均不确认。逐轮原始记录见 `pipeline.run(args, return_groups=True)` 返回的候选 `verification_history`。
- 离线：`--test-adapter offline:/absolute/observations.json`，文件为 `{"records":[完整回包,...]}`，按候选和轮次唯一，逐项核对请求。离线和模拟观测仅用于回放，不凭自报非模拟取得 E3。未登记或未指定适配器时保留静态结果，记录 BLOCKED。
- 真实稳定异常需额外提供 `counter_review`，逐项覆盖七个反证方向，每项为 `{"excluded":false,"evidence":"具体核查依据"}`。缺少核查只记 RUNTIME_FAILED。真实符合预期且正常对照通过才排除该假设。`VERIFIED/E3` 默认仍是 LEAD；确认归属另需 `repair` 提供 root_cause、fix_point、reason、control_id 及下文 classify 的六项观测。候选 ID 对应失败用例，control_id 对应其正常对照，分别校验基线与预期。共享修复归 IMPACT，独立修复才可归 BUG；不会自动修改代码或执行修复实验。

## 兼容入口

```sh
python3.12 -IB "$SKILL_DIR/skill.py" --bug "$BUG" --graphs "$GRAPH_DIR" --workspace "$WORKSPACE"
python3.12 -IB "$SKILL_DIR/skill.py" --bug "$BUG" --graphs "$GRAPH_DIR" --source-root "$SOURCE_ROOT" --workspace "$WORKSPACE"
python3.12 -IB "$SKILL_DIR/skill.py" --bug "$BUG" --graphs "$GRAPH_DIR" --verify off --workspace "$WORKSPACE"
python3.12 -IB "$SKILL_DIR/skill.py" --bug "$BUG" --graphs "$GRAPH_DIR" --strategy fusion --verify static --workspace "$WORKSPACE"
python3.12 -IB "$SKILL_DIR/test_bugsearch.py"
python3.12 -IB "$SKILL_DIR/test_static.py"
python3.12 -IB "$SKILL_DIR/test_fusion.py"
python3.12 -IB "$SKILL_DIR/test_dedup.py"
python3.12 -IB "$SKILL_DIR/test_fission.py"
python3.12 -IB "$SKILL_DIR/compare_fission.py"
python3.12 -IB "$SKILL_DIR/compare_strategies.py"
python3.12 -IB "$SKILL_DIR/compare_strategies.py" --top-m 20
```

默认不打开业务源码。`--source-root` 指向与融合图相同快照的根目录，多仓场景为仓库目录的共同父目录。只读取图中相对路径对应的 Java、Python、JS、TS 和关联后缀文件。越界、文件缺失、方法或指定片段不匹配会失败；名称与行范围匹配本身不等同于全文件版本校验。

## 单轮召回策略

CLI 默认 `--strategy legacy --verify static`。策略和验证独立：`legacy/off` 复现原始输出，`legacy/static` 保留第二阶段流程，`fusion/off` 只融合召回和排序，`fusion/static` 还会在分组之后静态核对。`off` 不会关闭已指定的源码增强。只有 fusion 增加 stdout 的 `strategy`、`fusion` 和报告中的策略概览。每次执行只生成一份 `RD方案.md`。

`core/pipeline.py` 共用定位、索引、功能映射、验证、报告和方法级分析缓存。默认仅从初始种子出发。`--call-depth` 和 `--feature-depth` 只控制一轮内的图谱遍历深度，不增加裂变轮数。三个通道在 Top M 前汇入 `core/fusion.py`：

1. 功能泛化复用 `feature_hits()`，保留层级、同级、平行、依赖、共享规则及目标自己的引文和范围。未确认锚点还加入文本线索。名称相似不单独证明功能相同。
2. `dimension_recall.collect()` 复用调用、实体、同属实现、克隆、横向规则与名称/指纹路线。F1/F3 是直接上游/下游，深层调用继续用于回归；F2 补同一接口、覆写和类级同签名实现；F4 同一规则，F5 关联约束及桥接路径，F6 验收场景。F7 仅标记目标与来源仓库不同，不扩图、不加分。保留方向、边索引、已有参数、前提及待审/推断状态。
3. `source_recall.collect()` 在指定的图内 Java 方法上补查 S1 字段归属与读写、S2 状态、S3 数据契约、S4 判断与赋值、S5 实现差异、S6 集合操作。仅记推断 SOURCE 证据，不虚构图边。无源码则跳过；简单类型、枚举和语句形态可能同名异义，不能替代完整 Java 语义分析。
4. `gap_recall.collect()` 在图谱缺边时兜底，并补两类同类召回。源码推断出的关系只记为推断步骤（报告中为 `~kind`），不加图边，路径质量按推断降权。
   - **文本调用方**（需源码）：图谱没有 CALLS 边时，在授权 Java 文件中找 `类.方法(`、`类::方法`、同文件调用，以及已声明为该类型的变量调用；跨文件要求同包或 import 了种子类。分级同直接调用方 A。
   - **同类离群**（需源码）：种子所在类里与种子同名族的短方法，按「动词 + 参数个数」分组比较。写法与多数不同，或方法名与所读字段不符的，计入 outlier 证据族并视为 independent，分级同类实现 A。
   - **下游续接**：调用到无方法体的接口时，先用图谱 OVERRIDES/IMPLEMENTS，缺边时解析 `class X implements I` 接到实现方法。种子没有下游调用时，从同类方法出发。最多 5 层，只产出现有召回给不了的节点，分级同下游依赖 B。
   - **同调用方兄弟 / 兄弟下一层**（纯三图也可用）：种子的调用方（图谱加文本调用方）调用的、与种子名称相关的其他方法，以及它们再调用的下一层。同类时为 A，其余为 B。

### 合并、评分与范围

`Pool.offer/source/rows` 先按融合方法节点归集，再按显式 `trigger_condition` 拆分。`Candidate.merge_recall()` 以种子、仓库、方法、条件和错误机制确定候选身份。未知条件不等同于 `false` 或 `0`；未标条件的依据可共用。路径按质量与稳定序列化键择优。根因归组只在显式会话中进行。

综合分为 `round(Σ 原始分 × 模式权重, 6)`，分项限制在 [0,1]。`fusion.WEIGHTS` 依次为功能 20%、目标 PRD 20%、错误机制 20%、源码逻辑 15%、字段契约 10%、路径可信度 10%、独立支持 5%。优先考虑业务契约与机制，而非连接数量。纯三图移除机制、逻辑、字段，剩余四项统一除以 0.55；不因单项缺证重算分母。初值未经真实业务数据校准，分数不是缺陷概率，也不跨模式比较。

路径质量从 1 开始，待审乘 0.35、推断乘 0.45，与有效边置信度取最小值，再除以 `1 + 0.15 × (跳数 - 1)`。各分项择优，不直接叠加旧分数。PRD、调用、实现、实体、源码按证据族去重，支持分为 `min(1, max(0, 族数 - 1) / 2)`。`score_components` 记录原始值、实际权重、加权分、降权原因和总分。并列时按方法 ID、候选 ID 升序。

先覆盖分数至少 0.15 的不同功能，再按分补齐。多功能候选占用当前最少使用的一个功能名额。若 Top M 已满且来源单一，最多换入一个其他来源的候选，要求分数至少 0.15 且达到被替换项的 75%，并保留原功能覆盖。无功能映射也可入选。单纯可靠调用不占 Top M；有独立规则或同一来源的机制及契约依据且入选时，在同类组展示一次并保留回归标记。测试和待审调用只作补充线索。已排除项留在原组。


fusion 先保留独立业务依据或接口依据，按证据族去重，不强制填满 Top M；无可靠证据族的弱命中不占主排序，最多补充三个追溯样本。下方性能与对比表为早期版本的合成结果，并非本版本实测。
主要预算：邻接最多 512，按访问状态去重；功能扩展每步最多 24 个邻居，功能路线最多 512。文本目标和源码补查各最多 4096 个方法，排序前至多处理 2048 个方法，每方法每通道保留最多 8 条路径，每方法最多 8 个显式条件。先建图再限制召回，源码模式仍需读取图内对应文件；这些预算不限制建索引总开销。宽图可能漏召回。

`fusion.hits` 为各通道原始命中，`dimensions` 为七维子集，F7 只是标记。`unique` 是限额内合并后候选数，`selected` 是主排序数，`features` 统计入选项目标功能或独立条款。`regression` 含 `overlap` 指向的交叉项；`verified_static` 是有静态记录的数量（含受阻），`excluded` 是 CONTROL 数。`clipped_nodes` 统计截断节点，`clipped` 分类记录裁掉的项数或触发预算的次数。各口径不能相加，`--limit` 仅控制展示。

## 有界裂变会话

显式传入以下任一参数即启用会话，必须使用 `--strategy fusion`。以下示例适用于**用户明确要求静态探索且指定了同版源码**的情况：

```sh
python3.12 -IB "$SKILL_DIR/skill.py" --bug "$BUG" --graphs "$GRAPH_DIR" \
  --source-root "$SOURCE_ROOT" --workspace "$WORKSPACE" --strategy fusion --verify static \
  --fission-mode exploratory --fission-rounds 3 --max-children 3 --max-total-candidates 60 --top-m 20
```

| 新参数 | 默认值 | 含义 |
|---|---|---|
| `--fission-rounds` | `1` | 最大轮数，1～3，初始种子的召回算第一轮 |
| `--fission-mode` | `confirmed` | 正式模式；仅显式选择 `exploratory` 才允许静态探索 |
| `--max-children` | `3` | 正整数，全轮合计允许进入下一轮的起点数 |
| `--max-total-candidates` | `60` | 正整数，跨轮首次纳入分析的候选总数，含补充回归、待审、测试及随后排除的候选 |

exploratory 要求 `--verify static`，confirmed 多轮接受 static 或 dynamic，只有 confirmed 单轮会话可用 `--verify off`。非法组合直接报错。无源码时不自动寻找源码，E1 不足以继续探索。

`FissionSession` 按广度优先逐轮调用 `fusion.recall()`，多父命中先合并，再按父来源轮流提供候选，统一调用 `fusion.select()`，共享每轮 `--top-m`（默认 20）和功能配额。主排序优先，补充项只能使用剩余全局预算。每轮分组后核对、归组、筛选起点。`child_profile()` 取目标自己的方法、偏差条款及其边、条件、机制和功能重建画像，不沿用初始种子的全部要求。

- **confirmed**：仅接受 `BUG / VERIFIED / E3`、`independent_fix=True`、明确根因、修复点与独立修复理由，按根因去重。现有静态流程达不到门槛，指定三轮也可能首轮就以 `no_eligible_seed` 结束。不会自动切换到探索模式。
- **exploratory**：仅允许未展开的同类 `LEAD / STATIC_CHECKED / E2`，需目标自身条款的 `INCONSISTENT`、可识别的触发条件或机制及独立关联。还要求可靠非纯调用路径，或同一来源的 S4 与 S1/S2/S3 组合依据。任何缺口、明确反证或非平行实现方向的可能反证均阻止继续。纯名称、纯调用、仅待审、测试、CONTROL、BLOCKED 不展开。后续候选标记“静态探索”，正式轮数和已确认新增 Bug 数均为 0。

### 三级去重与追踪

1. **路径**：单轮池内择优保留不同维度的路径。`Candidate.merge_recall()` 合并通道、路径与证据，重复命中不累加评分。同轮多父取较高分，`parent_ids` 保留全部来源，原 `parent_id` 仍可读取。
2. **候选**：原 `candidate_id` 仍含种子；`dedup.identity()` 生成的 `cross_id` 不含种子 ID、父 ID 和轮次。键包含仓库、融合图批次摘要、节点快照、方法、文件路径、目标直接条款与范围、条件及机制。无条款且条件与机制均未知时，使用末端边和源码信号区分上下文。显式条件按 JSON 区分 `false`、`0`、`null` 与缺失。同一目标同轮汇合只核对一次；回到原种子时，只有双方有明确不同条件才视作另一假设。
3. **根因**：`dedup.group_roots()` 排除 CONTROL。结合仓库、快照、修复位置及静态条件、机制归组，不按相同规则、方法名或根因描述直接合并。缺乏依据的候选单列 `UNRESOLVED`。单个 E2 偏差引用的文件行仅是待查位置；多个入口指向它至多为 `POSSIBLE_SHARED`。可靠直接调用方列入可能影响范围，不代表已复现。`CONFIRMED_SHARED` 需要已验证共享修复的 IMPACT 和明确位置，`CONFIRMED_INDEPENDENT` 需要通过正式门槛。静态核对不生成这两类确认。

同一会话复用 Graph、方法解析及规则解析。`verify_groups()` 只为新假设写入验证记录，`static_analysis.context` 保留首次目标标识、快照、父来源、锚点及规则。不同条件不按方法 ID 复用结论。后续命中追加路径、父来源、召回证据和业务上下文，不改首次验证历史、分组或分数，也不表示新父上下文已核对。

stdout 新增 `fission`。`rounds` 逐轮记录 `inputs`、`new`、`duplicates`、`excluded`、`links`（new/seen/cycle）、验证状态、根因映射、主排序数、剩余额度及截断。`methods` 关联跨轮标识与方法编号。`duplicate_hits` 含回环和汇合，`duplicate_entries` 是最终分组重复列项。`used`、`root_groups`（含未决）、`confirmed_independent` 和 `confirmed_bugs` 分开计数。`roots` 记录位置、条件、影响候选、入口、功能、证据和归属理由。唯一的 `RD方案.md` 展示追踪摘要；完整父子关系以 JSON 为准。

`stop`：`unresolved_anchor` 未定位；`global_budget` 全局额度用尽；`all_processed` 仅命中已处理项；`no_new_candidates` 无新候选且无重复；`max_rounds` 达到上限；`all_excluded` 本轮全部排除；`insufficient_evidence` 全部受阻；`no_eligible_seed` 无合格起点。先判预算及是否有新增，再判轮数及后续资格。

### 独立修复观测接口

`core.independence.classify(seed, expected, baseline, repairs, combined, controls)` 只接收已有观测。`seed` 为失败用例名；`expected`、`baseline`、`combined` 分别为期望、修复前、组合修复后的完整 `{用例名: JSON 输出}`；`repairs` 为 `{单点修复标识: 完整输出表}`。`controls` 是非空正常用例名列表，须与基线通过集合一致，其输出包含在每张表中。缺键与显式 `null` 不同。

所有修复均需保持正常对照，组合结果须全部符合期望，每个失败用例只能由一个单点修复恢复，其余单点不得改变该失败输出。满足时返回 `behavior_only` 和 `seed_fix`、`same_fix`、`independent_repairs`、`controls`；观测缺失、交互、歧义、仅组合有效或正常回归都返回 `UNRESOLVED` 和原因。示例见 `test_dedup.py` 的 `IndependenceTest`。接口不执行修复、不鉴定观测真伪、不改变候选状态。

## 离线分析范围

- `core/inputs.py` 校验三图批次、编号与关系。`core/graph.py` 索引融合图；只有源码模式才提取方法体证据。拒绝的边不参与；待审调用仅作为线索。
- `anchor_resolver.py` 按全部锚点条件求唯一匹配。`analysis.py` 处理无锚点文本假设、缺陷画像及文本提示。`business_relations.py` 从两端引文推断平行、相似、共享规则等候选关系，只追加到内存，标记待审。
- `feature_mapping.py` 通过直接关联、调用链、源码证据及指定版本的需求文本映射功能。`feature_expansion.py` 处理同级、层级、平行和依赖关系，保留方向和目标侧规则。`candidate_ranking.py` 合并功能、规则、机制、字段、代码与证据分项，按功能分配名额。源码模式支持布尔字面量赋值对照；纯三图不计方法体和字段分项，名称只作弱证据。不同模式分数不可直接比较。
- legacy 通过 `expansion.py` 为文本假设额外召回代码和规则，单独计分。`leads.py` 合并补充路线和调用链。`report.py` 生成证据、建议及对照。没有外部模型复核、测试执行或自动提单。

## 内部候选与验证记录

legacy 在原排序和配额筛选后由 `core/recall.py` 把入选行转换为 `core/models.py` 的 `Candidate`。`merge_recall()` 保留主排序分数和首条路径，补齐其他通道和路径。legacy 的补充线索也有候选对象，但没有分数。`report_group`、`call_chain_regression` 和 `classification` 分别表示展示组、调用链影响范围和最终判定。

`Candidate.from_dict()` 接受旧字段 `channels/path/line`，`to_legacy()` 输出这些别名；`line` 是声明行。`to_json()` 和 `from_json()` 往返保存证据和验证历史，缺失的 `UNKNOWN` 字段不写入 JSON。legacy 按方法去重，fusion 按候选身份去重。

`candidate.with_verification(VerificationRecord(...))` 返回新候选。仅召回 E0，有可用关联 E1，同快照已核对源码与 PRD 为 E2；E3 另需真实复现和反证核查。独立 `BUG` 还需明确根因、修复点、`independent_fix=True` 和 `independent_fix_reason`。静态模式最高 E2，`actual_behavior` 保持 UNKNOWN。

## 静态核对

CLI 默认 `--verify static`。静态结果通过 `candidate.static_record.static_analysis` 访问，追加动态记录不覆盖静态结果。`--verify off` 跳过本阶段；直接调用 `pipeline.run()` 的旧参数对象没有 `verify` 时也按 off 处理。

- **纯三图**：核对可用的节点、条款和关系，不打开源码，缺方法体记为 `BLOCKED`，最高 E1。
- **源码增强**：`--source-root` 下复用 Graph 已读取的行及文件摘要。`source_analysis.analyze()` 在屏蔽字面量与注释后记录 Java 分支、比较、提前返回、赋值和 setter、参数传递、集合操作及行号。`compare()` 比较种子和目标的操作序列，不传播种子规则。方法超过 64,000 字符、左括号超过 500 个、含 Unicode 转义或声明边界无法确认时停止解析。其他语言仍使用原特征。
- **规则**：`rule_validation.parse/relevant/validate` 只接受有限句式和局部代码形态。例如 `items 最多 100 条`、`enabled 默认关闭`、`name 必填`、`仅当 state 为 OPEN 时允许提交`、`返回值应与输入 enabled 一致`。数量上限区分单次新增前 `>= 100` 和新增后 `> 100`，只比较返回判定，不推断拒绝时已回滚。必填只检查 null，不证明非空串。复杂控制流、混合集合语义、跨方法数据流和任意自然语言需人工核实。

### 双源证据

先校验三图节点与关系的一致性。逐条核对目标自身的 `IMPLEMENTED_BY` 直边（`MODEL_CITATION` 或 `LLM_SEMANTIC`，`review_status` 为 `approved/reviewed/confirmed`）。要求有效 PRD 路径、原文、行号与引文，目标方法的所属仓库、相对路径、方法声明、起止行和引用行源码匹配，且引用操作与规则相关。名称、字段、待审或推断关系、测试覆盖、调用传播和多跳路径均不能单独证明 E2。

本地文件字节必须匹配图中 `File.sha256` 或方法 `file_sha256`。还需共同的融合图 `metadata.snapshot`，或 PRD 与代码两侧各自明确且一致的 `snapshot`（节点、文件或整图元数据）；可用标记冲突会阻断核对。融合图原始字节的 SHA-256 作为本批记录的标识，不替代版本依据，也不证明整仓版本一致。缺少材料不补值。通过核对且无冲突的同一条边才成对写入 `checked=True` 的 PRD 和 SOURCE 证据。E2 表示引文已核实，不保证能判定最终行为。

### 解读 RD方案.md

仅输出这一份报告。概览统计全部分组候选，逐条显示目标条款、位置、范围、证据等级、建议输入和缺口。结论为 `CONSISTENT`、`INCONSISTENT`、`POSSIBLE_INCONSISTENCY`、`INSUFFICIENT_EVIDENCE` 或 `NOT_APPLICABLE`。静态偏差仍是 `STATIC_CHECKED / LEAD`，无可判定条款时通常为 `BLOCKED / LEAD`。触发和正常对照均是建议，未执行。

`counterevidence.inspect()` 核查适用性、前置条件（最多 20 条直接调用关系）、下游纠正、默认值、配置开关、合法例外、平行实现。`UNKNOWN` 表示缺材料，`NOT_FOUND` 仅限已查范围，`POSSIBLE` 保留线索。如同一局部变量无条件恢复原输入后直接返回，或条款明确排除目标方法，才可形成 `CONFIRMED` 反证。只有所有相关条款均被明确排除且没有缺口，才标为 `REJECTED / CONTROL`，仍保留在原组。调用方拦截不能证明全部入口不可达。

统一回归：`python3.12 -IB test_bugsearch.py`。包含原有测试及 `test_discovery.py`、`test_dynamic.py`，不用重复执行子文件。仅使用文本、模拟及离线夹具，不编译或执行被分析代码。

## 参数和统计

默认 `--call-depth 3`、`--feature-depth 2`、`--feature-limit 10`、`--methods-per-feature 5`、`--top-m 20`。上限见 `--help`。功能配额只约束主排序；补充图关系及回归不占用配额。`--limit 10` 仅限制报告中每组展示量。可用 `--out` 指定尚不存在的目录，不覆盖已有产物。

stdout 为 JSON：`recalled` 是主排序限额前去重数；`shortlist` 是入选的 `[融合方法 ID, 分数]`，legacy 可能包含调用方或测试；`feature_ids` 是映射到的功能或无上级功能时的规则节点；`counts` 是去重分组后的数量，独立于展示上限。`added_relations` 包括全图新增的待审边，不是新缺陷数。不能拿分组数对比原版 Top M。

## 单轮与多轮静态探索实测

`compare_fission.py` 使用三组预先标注的合成三图、Java 文本和引文，执行真实静态 Pipeline。固定 `fusion/static`、`exploratory`、功能深度 1、Top M 10，其余会话预算取默认值。耗时是进程内 7 次中位数，含读图、静态核对及报告生成，不含夹具生成、进程启动和落盘。新增与累计按标注方法 ID 去重，干扰为未标注的唯一方法；重复列项按最终分组中的 `cross_id` 计算。

| 样例 | 上限/实际轮数 | 逐轮新增 | 累计相关 | 重复命中 | 重复列项 | 干扰 | 中位 ms | 停止原因 |
|---|---|---|---:|---:|---:|---:|---:|---|
| chain | 1/1 | 1 | 1 | 0 | 0 | 1 | 1.805 | max_rounds |
| chain | 2/2 | 1,1 | 2 | 1 | 0 | 1 | 2.525 | max_rounds |
| chain | 3/3 | 1,1,1 | 3 | 2 | 0 | 1 | 3.350 | max_rounds |
| diamond | 1/1 | 2 | 2 | 0 | 0 | 1 | 2.136 | max_rounds |
| diamond | 2/2 | 2,1 | 3 | 3 | 0 | 1 | 3.577 | max_rounds |
| diamond | 3/3 | 2,1,0 | 3 | 5 | 0 | 1 | 4.300 | all_processed |
| mixed | 1/1 | 2 | 2 | 0 | 0 | 1 | 2.547 | max_rounds |
| mixed | 2/2 | 2,3 | 5 | 2 | 0 | 1 | 4.100 | max_rounds |
| mixed | 3/3 | 2,3,0 | 5 | 3 | 0 | 1 | 4.608 | all_processed |

chain 的 #3、#4 分别到第二、三轮才出现。diamond 的 #2 与 #3 共同召回 #4，保留两条来源，只核对一次。mixed 的 #5、#6 调用同一待查方法 #2，#3、#4 的其他位置保持分开，未证明需要独立修复。三组均保留名称干扰 #7。后两组第三轮只增加耗时和重复命中，没有新增相关方法。九次配置的正式轮次与已确认新增 Bug 数均为 0。这些数字只衡量构造样例的关联范围，不是实际业务缺陷发现率。

## 离线标注对比

`compare_strategies.py` 临时生成一个种子、12 个标注相关方法（含 3 个回归方法）、11 个干扰方法和 7 类人工功能标签。两策略同输入、同配额、`verify=static`。默认实验 Top M 为 10，另用 `--top-m 20` 对比 CLI 默认预算。唯一、命中、无关、召回率、功能覆盖按最终三组方法 ID 并集计算；覆盖不是 `fusion.features`。重复为总条目减唯一方法数（夹具无多条件）。P@K 取主排序前 K 位中的相关唯一方法数除以 K，空位不补分。耗时为进程内 7 次 Pipeline 中位数，含读图、核对及报告生成，不含夹具生成、进程启动和报告落盘。结果只反映构造样例的相关方法召回，不代表真实业务缺陷发现率。

### 本地实测（单个合成种子）

| Top M | 模式 | 策略 | 唯一 | 相关 | P@5 | P@10 | 召回率 | 无关 | 覆盖/7 | 回归遗漏 | 重复 | 中位 ms |
|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 10 | 三图 | legacy | 17 | 6 | 80% | 60% | 50.00% | 11 | 2 | 0 | 0 | 2.274 |
| 10 | 三图 | fusion | 11 | 11 | 100% | 100% | 91.67% | 0 | 6 | 0 | 0 | 4.712 |
| 10 | 源码 | legacy | 18 | 7 | 100% | 70% | 58.33% | 11 | 3 | 0 | 0 | 5.553 |
| 10 | 源码 | fusion | 11 | 11 | 100% | 100% | 91.67% | 0 | 7 | 0 | 0 | 8.102 |
| 20 | 三图 | legacy | 17 | 6 | 80% | 60% | 50.00% | 11 | 2 | 0 | 0 | 2.281 |
| 20 | 三图 | fusion | 21 | 11 | 100% | 100% | 91.67% | 10 | 6 | 0 | 0 | 5.126 |
| 20 | 源码 | legacy | 18 | 7 | 100% | 70% | 58.33% | 11 | 3 | 0 | 0 | 5.818 |
| 20 | 源码 | fusion | 21 | 12 | 100% | 100% | 100.00% | 9 | 7 | 0 | 0 | 8.994 |

三图 fusion 通过同接口实现补入 #3、#13，通过验收路径补入 #8，通过 CONSTRAINS 和反向 REQUIRES 补入 #9、#10。#4、#5 从单列回归变为同时可按自身规则排查。源码 legacy 主排序只入选 8 项，P@10 仍以 10 为分母。

三图缺少 #11 的图边，扩大名额也无法找回；有源码时两种策略都能找到它。源码 fusion 在 10 个名额下漏掉 #13，扩大到 20 后找回，但也带入 9 个干扰。三图扩大名额只增加了 10 个干扰。耗时随机器和负载变化；两档预算的 fusion 都较慢。当前保留 legacy 默认值，待多业务标注集和大图性能验证后再决定是否切换。
