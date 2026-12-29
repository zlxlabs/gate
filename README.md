# gate

全部 zlxlabs / 个人仓库共用的**复用 pre-merge 门禁**（lint / tests /
Codex review）。这是私有 `zlxlabs/gate-hub` 的
"纯逻辑公开半"——本仓提供 reusable workflows 和契约测试；仓库清单
（registry）、Codex review 的 prompt/策略（烧在 self-hosted runner 镜像里）、
runner 基建、onboard 工具全部留在私有 gate-hub。

## 为什么单独一个公开 org 仓（2026-07-09）

1. **公开仓不能 `uses:` 私有仓的 reusable workflow**（GitHub 硬限制，0-job 启动
   失败）→ 门禁本体必须公开，公开仓（obsidian-clip-api / youtube_download_api）
   才能接入。
2. **org runner group 的 `restricted_to_workflows` 白名单只接受 org 内仓库的
   workflow**（实测：个人账号下的公开仓也不行）→ 必须是 `zlxlabs/` 下的仓库，
   白名单这道硬闸才配得上。曾短暂落在 `zj1123581321/ci-templates`，同日因此迁出。

## caller（每仓 ~10 行，由 gate-hub 的 onboard-repo.sh 生成）

```yaml
permissions:
  contents: read
  pull-requests: write        # codex review 要发 PR 评论
jobs:
  gate:
    uses: zlxlabs/gate/.github/workflows/gate-v2.yml@v2
    with:
      tier: personal          # personal | internal | saas
      runner: self            # self(自建两台, 有 codex review) | hosted(免费分钟)
      # 可选覆盖: max_diff_lines: 4000, max_review_shards: 8, pr_size_warn_lines: 8000
    secrets:
      SILO_ACCESS_KEY: ${{ secrets.SILO_ACCESS_KEY }}
      SILO_SECRET_KEY: ${{ secrets.SILO_SECRET_KEY }}
```

### 仓库自有质量入口（推荐）

接入仓库可以在仓库根目录提供固定入口 `scripts/gate-quality`，由业务仓库拥有完整的
质量流水线（依赖安装、lint、unit/integration/e2e 测试及其隔离方式）；gate 只负责
调用、资源、权限、超时、聚合与审计。

```bash
chmod +x scripts/gate-quality
```

gate checkout 后从仓库根目录以独立进程执行 `./scripts/gate-quality` 一次，并传入
临时目录环境变量 `GATE_ARTIFACT_DIR`。入口把 junit XML 写到
`$GATE_ARTIFACT_DIR/junit/*.xml` 即被上传保留 90 天。入口进程的退出码原样决定
quality 结果：非零即失败，gate 不重试、不替换命令，也不接收任意测试命令输入。

迁移期间，入口缺失会输出醒目的弃用告警并继续 legacy 自动探测；入口路径存在但不可
执行会立即失败且不会回退。入口可执行后，legacy 的 install/lint/duplicate/test 猜测
步骤全部跳过。未迁移仓库应尽快补上入口：legacy 依次选用根目录 `Makefile` 的 `test:`、
`package.json` 的 `npm test` 或 `pyproject.toml` 的 pytest（优先 `uv`，其次直接调用
`pytest`）。如果 `package.json` 没有非空字符串 `scripts.test`、Python 分支没有可用
runner，或根目录没有匹配入口，测试步骤直接失败，不再跳过。`ready_for_review` 只
接受 v2 质量复用凭据，旧版 v1 凭据不会跳过质量检查。

入口进程假定仓库自选的工具链已就绪；如果它用 [mise](https://mise.jdx.dev) 管理工具
（如 `mise trust && mise install` 风格的入口脚本），在 caller 的 `with:` 里显式传
`quality_prepare_mise: true`，quality job 会在真实入口检测之后、执行入口之前用官方
[`jdx/mise-action@5228313ee0372e111a38da051671ca30fc5a96db`](https://github.com/jdx/mise-action)（`v3.6.3`）准备 mise 管理器本身：

```yaml
    with:
      quality_prepare_mise: true
```

该开关默认关闭，且只在入口模式生效。准备步骤保持上游默认「只装管理器、不跑
`mise install`」（`install: false`），另锁两个导出口：`env: false`、
`add_shims_to_path: false` 不把 caller 项目 env/shims 导出给后续平台 checkout/PR
预检（`mise` 本体二进制仍在 PATH，入口脚本照常跑 `mise trust && mise install`）；
`working_directory: runner.temp` 把 mise 子进程 cwd 留在 caller checkout 之外，
`mise ls` 不再读 caller 配置。准备失败会直接阻断 quality，不会带着缺失的工具链
进入入口。legacy 自动探测路径不受此开关影响。

两个上游行为不由本开关禁止，仍会照常发生，如实声明：官方 action 会把 caller
workspace 写入 `MISE_TRUSTED_CONFIG_PATHS`（项目 mise 配置仍被上游自动信任），
默认缓存仍可能被读取（`install: false` 下不写缓存）。`mise trust`/`mise install`
与项目依赖检查的显式执行仍由业务入口负责，gate 不代跑。

## Required Gate v2

Required Gate 的入口是 [`.github/workflows/gate-v2.yml`](.github/workflows/gate-v2.yml)，
caller 使用 `gate-v2.yml@v2`。预检通过后，符合条件的 `quality` 与 `primary` 并行；
`gate` 汇总必需裁决，`ledger` 独立记账。具体 job 依赖与条件以 workflow 为准。

[`.github/workflows/gate-shadow-v2.yml`](.github/workflows/gate-shadow-v2.yml) 已退役；
仅保留 `workflow_call` 兼容空壳，不调度 runner、不产生必需检查。钉在旧版本 SHA 的 caller
仍执行旧版本，建议迁到 `@v2` 或移除 shadow caller。

### `gate-v2.yml` inputs(`workflow_call`)

| input | 默认值 | 说明 |
|---|---|---|
| `tier` | `personal` | `personal` / `internal` / `saas` |
| `runner` | `self` | `self`（自建，跑 `primary` review）/ `hosted`（免费分钟，`primary` 整个 job 跳过） |
| `has_ui` | `false` | 兼容输入，当前 workflow 未消费 |
| `design_doc` | `""` | 设计文档路径 |
| `max_diff_lines` | `4000` | 单轮 review diff 预算 |
| `max_review_shards` | `8` | 大 PR 完整覆盖预算 |
| `pr_size_warn_lines` | `8000` | 强警告线 |
| `timeout_minutes` | `45` | 仅 `quality` job 的硬超时 |
| `primary_timeout_minutes` | `25` | `primary` job 自己的超时预算，与 `timeout_minutes` 解耦——需要给 `review-primary` 留出「GitHub 硬 SIGKILL 前写完并上传 canonical audit」的收尾余量 |
| `control_runner` | `""` | `classify_pr_paths`、`gate` 和 `ledger` 的 runner 池：留空时跟随 `runner`，`github-hosted` 强制使用 GitHub-hosted。PR 来自 fork、Dependabot 或作者信息缺失/类型非法时，这三项也使用 GitHub-hosted。 |
| `quality_prepare_mise` | `false` | 仅质量 job：`true` 且仓库存在可执行的 `scripts/gate-quality` 入口时，用 `jdx/mise-action@5228313ee0372e111a38da051671ca30fc5a96db`（`v3.6.3`）准备 mise 管理器本身供入口使用（`install: false` 不跑 `mise install`；`env`/`add_shims_to_path: false` 不导出项目 env/shims；cwd 在项目外）；不装项目工具/依赖；上游 auto-trust 与缓存读取仍可能发生（详见质量入口段）；legacy 路径与不传该 input 的 caller 行为不变 |

### caller 模板位置

新接入只需参考 [`templates/caller-gate-v2.yml`](templates/caller-gate-v2.yml)。

### 调用版本

调用方使用移动标签 `@v2`，例如
`zlxlabs/gate/.github/workflows/gate-v2.yml@v2`。`.github/workflows/v2-tag-sync.yml`
会在 canary 验证通过后自动推进 `v2`；caller 无需随本仓每次合并更新 SHA。

### Silo 产物存储（gate-v2.yml）

主审 canonical audit 通过 gzip+base64 job output 传给裁决与账本；质量账本输入也
通过 job output 传递。Silo bucket `ci-artifacts` 继续保存 canonical audit 副本、
终态、诊断和账本等产物。Caller 必须透传两个 org 级 secret（`workflow_call.secrets`
声明为 `required: false`）：

- `SILO_ACCESS_KEY`
- `SILO_SECRET_KEY`

下游 caller 不传时，S3 步骤明确报错（文案含「SILO_ACCESS_KEY 未传入」），禁止静默跳过。
Silo hostname 解析依赖 tailnet DNS。直接运行 `scripts/gate_bounded_retry.py magicdns` 时,必须从环境变量 `SILO_NAMESERVER` 提供 nameserver;缺失时命令 fail-loud。当前 reusable workflows 通过显式参数传入 resolver;若要移除共享 workflow 中的内嵌值,应由主脑统一决定使用 org 级 Variable 还是 caller input。GitHub-hosted 没有 tailnet DNS,Silo 步骤会失败,不做 artifact fallback。

每轮 `codex-review-ledger-v2` 的原始 `ledger.jsonl` 同时写入 `d30/<repo_id>/<artifact_name>/ledger.jsonl`
和永久前缀 `archive/<repo_id>/<artifact_name>/ledger.jsonl`；`artifact_name` 带仓库 ID、head SHA、run ID
和 attempt。账本永久归档按每轮独立 key 写入，不覆盖其他 run；归档写入失败会在
ledger job 标成失败步骤并输出 error 注解。过渡期间保留 d30 副本，按 PR 更新的 `codex-review-ledger-latest-v1`
仍只写 d30，行为不变。archive step 会用同一 CI 身份读取刚写入的精确 key 并逐字节比对；读取失败或字节不一致都会显式报错。永久前缀没有自动到期规则。它与一次性历史副本
`archive/review-ledger/v1/<repo_id>/...` 是两个独立 key 空间；两者都必须永久保留。

Silo 推广已完成，`.github/v2-tag-sync.hold` 熔断文件已移除，`v2` 移动 tag 随主干前移。
下游 caller 仍必须透传 `SILO_ACCESS_KEY` 与 `SILO_SECRET_KEY`（不传则 S3 步骤红）。

### org runner group 白名单运维要点（新仓接入）

org runner group 的 `restricted_to_workflows` 白名单只在新仓接入时检查。升级 `@v2`
不需要改白名单；若列表仍有旧版 `gate.yml@refs/heads/main`，管理员可以移除该条目。

白名单只存在于**评审池** Default（id=1）；CI 池 `ci`（id=4）
`restricted_to_workflows=false`，不需要改动。

新仓接入时，先读完整白名单，再按仓库实际启用的 workflow 放行：

   ```bash
   # 先看当前白名单(group id 因 org 而异,这里以 zlxlabs 的 id=1 为例)
   gh api orgs/zlxlabs/actions/runner-groups/1 --jq .selected_workflows
   ```

### 旧版工作流已删除

旧版 `.github/workflows/gate.yml` 已删除，当前统一使用 `gate-v2.yml@v2`。runner group
白名单若仍保留旧版 `gate.yml@refs/heads/main` 条目，可由管理员移除；本仓库 PR 不修改
org 设置。

### 已知边界（fleet 推广前必须补齐）

- **fork PR / `runner: hosted` 的 `not_expected` 审计尚未接线**：这两种场景下
  `primary` job 目前是**整个 job 跳过**(`if:` 条件判断 draft/fork/runner)，`gate`
  聚合器靠重算同一份表达式来接受这个 `skipped` 结论，而不是去读一份真正写入的
  `not_expected` canonical audit。
  人工作者的 fork/hosted 路径保留该兼容；Dependabot 已 ready 的 PR 和缺失/非法作者由聚合器标记为 `unavailable`，不接受为主审 no-op，详见下方作者矩阵。
- **聚合器现在无条件拒绝 `not_expected`/`waived` 两个 verdict**——`aggregate.py` 的
  `PRIMARY_VERDICT_DOMAIN` 里保留了这两个值的位置，但当前实现把它们当成不合法输入
  直接拒绝（canary 阶段的 `primary` job 从不会合法产出这两个 verdict，出现即视为
  异常，详见该文件模块 docstring）。真正接上 fork/hosted 的 waiver/not_expected 写入
  路径、并让聚合器补上配套字段校验（`not_expected_reason` 枚举域、
  `waiver.approved_at` 的 ISO-8601 时间校验)，是 fleet 推广到有 fork PR 或 hosted
  仓库场景之前的必修前置项，当前尚未开工。

## PR 体积预检和 review 效果账本

checkout 后、lint/test/Codex 前会先按与 Codex 相同的完整 binary diff 口径测量 PR：

- 不超过 `max_diff_lines`（默认 4,000）：单轮 review。
- 超过单轮预算但不超过 `pr_size_warn_lines`（默认 8,000）：自动完整分片，并在 sticky comment 提醒下次拆小。
- 超过强警告线、但仍在 `max_diff_lines × max_review_shards`（默认 32,000）内：继续完整分片 review，同时给出强警告。
- 超过完整覆盖预算：预检直接失败，要求 small PR / stacked PR；不会消耗 Codex 后再说审不完。

每次 run（包括测试失败、体积拦截、review waiver 和 review unavailable）都会尽力生成
`codex-review-ledger` artifact，保留 90 天。最新 artifact 的 `ledger.jsonl` 会累计近期历史，
并记录每轮耗时、覆盖、finding 数量和 ID，以及同一 PR 相邻两轮的持续/消失/新增项。
账本仍兼容历史主审审计中的 detached shadow 元数据，不会伪造或跨 workflow 聚合 shadow 结果。
账本还写入 **adopted `review.reviewer`**、**`review.failover`**，以及精简
**`review.attempts[]`**（`exit_code` / `reason` / `duration_s` / `cost_usd` /
`diag_snippet`），用于跨仓统计 chain failover（例如 claude-glm HTTP 529 过载 vs 429 额度）。
完整 hop 细节以 runner 上传的 `codex-review-result.json` 为准；字段说明见私有
`gate-hub` 的 `docs/review-effectiveness.md`。
同一 SHA 重跑会单独标为稳定性比较，不会把模型本身的波动误算成代码修复。
GitHub 在点击 Re-run 时会删除同一 run 的旧 artifact，因此每个 PR 另有一条由
`github-actions[bot]` 维护的精简 sticky state comment（含 Reviewer / failover 提示），
作为跨 rerun 游标；完整数据仍只在 artifact。

### 确认误报或人工处置

PR 评论中的以下行只是观察记录：评论本身不会触发任何工作流，也不会直接处置 finding。gate-v2
没有标签豁免，`codex-review-waived` 标签不会解除 finding；v2 caller 也不监听 `labeled` 事件。

```text
Codex finding disposition: correctness.example-id = false-positive — 说明证据
```

评论中的处置值（`false-positive`、`accepted`、`fixed`、`wont-fix`）及作者、理由和链接仍进入观察账本，
但它们不是 v2 的放行入口。唯一受控出口是 `.github/workflows/gate-v2-disposition.yml`，通过
`workflow_dispatch` 或 `workflow_call` 提交回执。老调用方仍只需提供五个必填字段
`pr_number`、`primary_run_id`、`primary_run_attempt`、`finding_id`、`reason`；新字段均可选，
但省略处置种类/证据的旧调用会被签发器明确拒绝，不会静默放行。

- `false-positive` 仅针对当前审计中的 inferred P1，必须提供 JSON 反证对象，包含非空 `command`、
  `output`、`pointer`，且 `result` 必须为 `refuted`。
- `deferred` 仅适用于 `blocking_matrix` v1 审计中允许处置的 `must_respond` finding；旧版审计、
  `block` 与 `comment` finding 不接受 `deferred`。必须提供同仓跟踪 issue：`#<正整数>` 或本仓
  GitHub `/issues/<正整数>` URL；只校验格式与仓库，不查询 issue 是否存在或仍为 open。
- 每张回执绑定签发时的 `head_sha`、`audit_digest`、`epoch` 和唯一 finding。有效回执只解除
  对应的阻断；本轮仍有未覆盖的阻断 finding 时不能放行。
- 同一稳定键（同 `file`/`line`/`category`/`severity`，典型是同文件 `line: null`）命中多条当前 P1 时，
  以回执的精确 `finding_id` 消歧：恰好命中其中一条即可签发、可消费，两张回执产物名也不同；
  `finding_id` 命中 0 条仍按 `finding_key_ambiguous` 拒绝。稳定键只命中一条时行为不变——
  rerun 漂移导致回执 `finding_id` 与当前 id 不等，该条 P1 仍可正常处置。

签发入口见 [`gate-v2-disposition.yml`](.github/workflows/gate-v2-disposition.yml)。
gate-hub#810 的身份顾虑仍成立：回执不证明人工审批，但 owner 已裁决接受身份不可证，改用证据约束和留痕；
不会恢复标签豁免，也不要求管理员绕过。

## UI 证据评论 action（public uses）

`.github/actions/ui-evidence-publish/`：e2e 状态 → PR 粘性评论（证据站搜索深链），
不产出/搬运任何文件。从 private gate-hub 同名 action 移植，供 public 仓直接
`uses: zlxlabs/gate/.github/actions/ui-evidence-publish@v2` 引用（发布状态以远端
`refs/tags/v2` 是否包含引入提交为准，见 `git ls-remote`）。caller 前置：runner 预装
bash/gh/jq；job 需 `pull-requests: write`；报告**已上传成功后**才调用本 action；
仅 PR 事件生效。inputs：`e2e-status`（required，上游 e2e 步骤 outcome）、
`head-sha`（required，完整 40 位 SHA，与上传报告 title 同一表达式）、
`evidence-base-url`（required，无默认，caller 显式传证据站 URL）、`subject`
（默认 `UI`，同一 PR 多界面各占一条评论互不覆盖）、`github-token`（默认
github.token）。评论按 subject marker 单值更新；URL 缺失时在任何 API 请求前失败
（`UI-EVIDENCE-URL-MISSING`）。

## 公开仓安全模型（四层）

1. **PR 作者与 fork 防护写在 reusable workflow 本体**：只有同仓、合法非空人类作者的
   ready PR 才进入可信评审池；fork、Dependabot 和缺失/非法作者走 hosted quality 并跳过
   可信评审。聚合器单独拒绝 Dependabot ready 和无效作者。路由由
   `tests/test_gate_v2_contract.py` 钉死。
2. **GitHub 外部贡献者人工批准**：5 个公开仓——`llm-compat`、`MediaResolverAPI`、
   `obsidian-clip-api`、`VideoTranscriptAPI`、`youtube_download_api`——全部设为
   `approval_policy: all_external_contributors`（最严一档；org 默认只是
   `first_time_contributors`）。任何外部贡献者的 workflow 运行都需人工点同意。查法：
   `gh api repos/zlxlabs/<repo>/actions/permissions/fork-pr-contributor-approval`
3. **runner 标签是调度选择器，不是隔离证明**：本工作流为同仓人类 PR 选择现有 `ci`
   标签，为可信评审选择现有评审标签。runner group ACL、凭据边界、实际镜像和 launcher
   在仓库外管理；本次静态契约不证明这些配置已部署或具有预期隔离。
4. **容器隔离与依赖由平台实测**：runner 镜像和生命周期不由 reusable workflow 定义。
   hosted 路由只说明作业目标，不保证应用工具链齐全；本次没有真实 Dependabot Actions
   run，也没有验证所有 runner 镜像的应用依赖。

### Pull request 作者与门禁终态

作者取 GitHub pull request 事件的 `pull_request.user.login`，不取可因人工重跑变化的 `github.actor`。合法作者只要求是非空字符串；缺失或非字符串时走 hosted quality、不调度可信评审，并由聚合器标记 `unavailable`。

| PR 情形 | Quality | 主审及 advisory/OCR | Required Gate |
|---|---|---|---|
| 私仓或公开仓、同仓人工作者、ready | 现有 runner 路由 | 完整执行 | 按质量与主审结果裁决 |
| 合法作者、仍为 draft | 现有 draft 路由 | draft 状态复核后跳过 | 保留既有 draft accepted skip；ready 事件重新运行 |
| 人工作者的 fork PR | `ubuntu-latest` | 跳过 | 保留既有 fork accepted skip，明确尚未主审 |
| Dependabot 作者的 ready PR（包括人工 actor 重跑） | `ubuntu-latest` | 跳过可信评审 | `unavailable`，不得按 hosted/fork skip 接受 |
| 缺失、空或非字符串作者 | `ubuntu-latest` | 跳过可信评审 | `unavailable`，不得回退到 `github.actor` 或 classifier 豁免 |
| 合法人工作者命中 classifier 豁免 | 现有 runner 路由 | 按现有豁免跳过 | 保留既有 accepted skip；不改变 Dependabot 规则 |

矩阵描述静态策略，不代表真实 Dependabot Actions 验收或 runner 隔离已验证；hosted 只表示调度目标，也不保证应用依赖齐全。当前未找到该组织的真实 Dependabot PR；完整作者序列化和负向输入证据见对应进度记录。

已知残余风险：L1 依赖缓存卷在两池之间共享（gate-hub spec D3 明写「两池共享是有意的」）。
这是唯一一条从 ci 池通往评审池的路径；触发它需先穿过上面四层，故当前接受该风险，暂不处理。

## 改 Gate v2 注意

- 分支上的改动不会通过 `@v2` 被下游调用；本仓 PR 会自动运行契约测试，`v2` 由 canary
  验证通过后自动推进。
- 本仓 PR 的契约测试运行在 GitHub-hosted runner 上。
- **L1 本机缓存卷的 env 切换（`runner == 'self' && tier == 'personal'`）依赖私有
  `zlxlabs/gate-hub` 仓 `run-ephemeral-runner.sh` 挂载的
  `/opt/gate-hub-cache/{uv,npm,pnpm,go}`（`docs/designs/ci-cache-strategy.md` §0
  D2）。两边可以独立合并、独立部署，顺序不影响正确性：这里只是把 env 指过去，
  uv/npm/pnpm 对不存在的目录会自己 `mkdir -p` 后正常工作（已实测），旧版
  runner 镜像上只是没有加速，不会失败。建议顺序仍是先合 gate-hub 的挂载 →
  VM201 逐槽滚动上线新 release → 再合本仓这半，方便对照“挂载生效前/后”的
  命中率差异，细节见两个配套 PR 描述。
