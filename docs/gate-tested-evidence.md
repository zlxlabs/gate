# GATE-TESTED-EVIDENCE-V1

quality job 在测试**真跑且通过**后，由独立步骤 `Emit tested evidence` 向步骤日志打印一行证据，供下游（agent-config 验收预检）区分「绿但没跑测试」与「至少跑过一个非 skipped 用例且无 failure/error」。

契约语义：**本次所选测试入口正常结束，且其报告证明至少一个非 skipped 用例通过、所有纳入判定的报告无 failure/error。**

## 证据行

仅在 Emit 步骤 stdout 打印一行（两个 sha 均为 40 位小写 hex）：

```text
GATE-TESTED-EVIDENCE-V1 head_sha=<pull_request.head.sha> merge_sha=<GITHUB_SHA> mode=entry
```

## 调用方约定

`mode=entry` 指可执行的 `scripts/gate-quality`。入口把 JUnit 写入 `$GATE_ARTIFACT_DIR/junit/`，
并用 `gate-quality-result.json` 声明 `schema=gate-quality-result/v1`、`stage=tests`、
`outcome=passed`、`evidence=junit`。JUnit 计数不能替代入口的成功退出。

完整判定见 [gate-v2.yml](../.github/workflows/gate-v2.yml) 的 `Run scripts/gate-quality` 和
`Emit tested evidence`，覆盖见 [test_gate_v2_tested_evidence.py](../tests/test_gate_v2_tested_evidence.py)。

## 不打的情形

证据不足时步骤仍 exit 0（quality 不因此变红），只向 `GITHUB_STEP_SUMMARY` 写一行 `tested-evidence: not_emitted reason=<枚举>`。

| reason | 含义 |
|---|---|
| `not_pull_request` | 不是 `pull_request` 事件（含 `pull_request_target` / push / workflow_dispatch） |
| `invalid_sha` | head 为空，或任一 sha 不是 40 位小写 hex |
| `step_not_success` | 对应测试步骤 outcome 不是 success |
| `result_unqualified` | entry 的 result JSON 缺失或不是 tests/passed/junit |
| `junit_missing` | 专用目录没有 xml |
| `junit_invalid` | xml 损坏或计数矛盾 |
| `junit_empty` | 合计 0 条用例 |
| `junit_failed` | 存在 failure 或 error |
| `junit_all_skipped` | 用例全是 skipped |

脚本自身出错同样不把原本绿的 quality 打红，但必须出现可 grep 的 `::warning::GATE-TESTED-EVIDENCE-EMIT-FAILED`。

## 入口脚本提前退出（docs-only 等）

纯文档改动是否 docs-only 由 caller 的 `scripts/gate-quality` 自行判定并提前 `exit 0`，gate-v2 **不按路径短路 quality**。理由有二：其一，gate 是必需检查，若在 workflow 层按路径跳过（如 paths-ignore），整个工作流被跳过后必需检查会一直停在等待状态、PR 无法合并，而 job 内由入口脚本提前 `exit 0` 则 job 照常以 success 结束，不存在此问题；其二，测试本身可能就读这些文档，「是否纯文档」只有 caller 能判断。判定成立时 caller 向 `gate-quality-result.json` 写入：

```json
{"schema":"gate-quality-result/v1","mode":"docs-only","stage":"setup","outcome":"not_started","failed_nodeids":null,"evidence":"not_applicable","flake_signal":"undetermined"}
```

并在 stdout 打一行 `GATE-QUALITY-DOCS-ONLY sha=<head>`（caller 自留标记，gate 不解析）。

gate 侧保证：该 result 全部用既有枚举值（stage=setup / outcome=not_started / evidence=not_applicable / mode 为任意字符串），Render 步骤校验通过并正常渲染 Summary；Emit 步骤因 result 不是 tests/passed/junit 判 `result_unqualified`，**不打** `GATE-TESTED-EVIDENCE-V1`，quality 不因此变红。gate 不保证：docs-only 判定本身的正确性（属 caller 职责），也不消费 `GATE-QUALITY-DOCS-ONLY` 标记。

## 给 consumer

只认 **Emit tested evidence 步骤日志内唯一一条整行**匹配上述格式。多条或冲突判 unknown。不要用整份 job 日志做前缀扫描：测试输出里出现 `GATE-TESTED-EVIDENCE-V1` 字样不让 quality 失败，也不构成证据。

## v2 抬升资格

跨仓读 canary job 日志需要 canary 的 `actions:read`，v2-tag-sync 的 `github.token` 做不到。因此 **Emit 区间与证据行的严格判定在 canary 仓内完成**：`ci-infra-canary` 的 `gate.yml` 另有 job `tested-evidence`，用 canary 自己的 token 读同 run 的 `gate / quality` 日志；判定失败则该 job 红、整个 run 红。

`scripts/v2_tag_promotion_evidence.py` 选 canary 验证过的 main 提交时，在 run conclusion=success、gate-v2 引用 sha 一致、primary job success 之后，只再查同一 jobs 列表：**恰好一个** job 名等于 `tested-evidence` 或以 ` / tested-evidence` 结尾，且 conclusion=success。gate 侧不再读日志。不满足则该 run 不合格，reason 区分 `tested-evidence job is absent` / `tested-evidence job count=<n>` / `tested-evidence job conclusion=<x>, required success`。

合并顺序：依赖 canary 仓落地 `tested-evidence` job，且其 PR 上该 job 已绿过；否则本仓 merge commit 自身没有合格 canary 运行，v2 不会抬升。
