# zlxlabs/gate

**内部基础设施：不接受外部 PR；所有 issue 在私有 `zlxlabs/gate-hub` 跟踪。**

本仓为 `zlxlabs` 组织仓库提供公开的 reusable pre-merge CI gate，包含工作流、
action 和契约测试。公开是因为 GitHub 要求供公开组织仓库调用的 reusable workflow
位于公开组织仓库；私有 runner 基础设施、仓库 registry 和 review 策略留在
`zlxlabs/gate-hub`。

## Quick Start（Caller）

在接入仓库的 `.github/workflows/` 下配置 caller。例如：

```yaml
name: gate
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review, converted_to_draft]
permissions:
  actions: read
  contents: read
  pull-requests: write
jobs:
  gate:
    uses: zlxlabs/gate/.github/workflows/gate-v2.yml@v2
    with:
      tier: personal
      runner: self
    secrets:
      SILO_ACCESS_KEY: ${{ secrets.SILO_ACCESS_KEY }}
      SILO_SECRET_KEY: ${{ secrets.SILO_SECRET_KEY }}
```

参考 [caller 模板](templates/caller-gate-v2.yml)及其注释配置事件和权限；模板中
的 canary SHA 占位符需按上面的发布版本替换。若使用 required status check，须
注意模板中 `paths-ignore` 的前置条件。

接入仓库必须提供可执行的 `scripts/gate-quality`，自行负责项目质量检查和依赖。
入口将 JUnit XML 写入 `$GATE_ARTIFACT_DIR/junit/*.xml`；非零退出使检查失败。
测试结果和证据要求见[测试证据文档](docs/gate-tested-evidence.md)。

调用方须透传组织 secrets `SILO_ACCESS_KEY` 和 `SILO_SECRET_KEY`。
`SILO_ENDPOINT` 由 self-hosted runner 容器的 OS 环境注入，并由私有
`gate-hub` 在 job 开始时遮蔽；公开 workflow YAML 不硬编码该地址。
Silo 主机名由 runner 的系统解析器处理；内网 DNS 由 `gate-hub` 管理。

## Public Entrypoints

动态行为以 workflow YAML、action 定义及契约测试为准。

| 入口 | 用途 |
|---|---|
| [`gate-v2.yml@v2`](.github/workflows/gate-v2.yml) | Required pre-merge gate，包括 `preflight`、`quality`、`primary`、`gate` 和 `ledger`；输入见 `on.workflow_call.inputs`。 |
| [`gate-v2-disposition.yml`](.github/workflows/gate-v2-disposition.yml) | 通过 `workflow_dispatch` / `workflow_call` 签发受控 finding disposition 回执。 |
| [`ui-evidence-publish@v2`](.github/actions/ui-evidence-publish/action.yml) | 将 UI e2e 证据链接发布到 PR sticky comment。 |

## Release Model（`@v2`）

调用方使用移动标签 `@v2`。 [`v2-tag-sync.yml`](.github/workflows/v2-tag-sync.yml)
在 canary 验证通过后自动推进标签；调用方无需逐次更新 pin。
修改 workflow 的 PR 必须使用 merge commit 合并，不得 squash 或 rebase，避免
重写历史 SHA 并打断下游引用。

## Security Boundaries

- 作者与 fork 路由由 [`gate-v2.yml`](.github/workflows/gate-v2.yml) 实施，
  [`test_gate_v2_contract.py`](tests/test_gate_v2_contract.py) 锁定契约：符合条件的
  同仓人类 ready PR 进入可信评审；fork、Dependabot 和缺失作者走 `ubuntu-latest`，
  不进入可信评审。具体条件及终态以代码为准。
- 外部贡献者的 workflow 运行审批由 GitHub 组织及仓库设置管理。
- 组织 runner-group ACL 与 runner 镜像由仓外设置和私有 `gate-hub` 管理；
  runner 标签本身不是隔离证明。
- L1 缓存隔离由私有 `gate-hub` 管理，公开 workflow 和静态契约测试不能证明
  实际环境的隔离状态。

## Docs & Development

- [AGENTS.md](AGENTS.md)：仓库协作、发布和验证约定。
- [CONTRIBUTING.md](CONTRIBUTING.md)：贡献纪律和 pin 检查。
- [测试证据](docs/gate-tested-evidence.md)：质量入口与证据契约。
- [Gate v2 状态面板](docs/gate-v2-status-panel.md)：状态面板说明。
- [Diff coverage advisory](docs/diff-coverage-advisory.md)：覆盖率提示。
- [设计文档](docs/design/)：各项设计及决策。
