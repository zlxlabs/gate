# 主审 follow-up 与终态历史

多轮 clean-streak 放行和 GitHub Actions Artifact ZIP 终态历史回退均已退役。旧设计讨论可从本文件的 Git 历史与 [gate#634](https://github.com/zlxlabs/gate/issues/634) 回看；不要用旧轮数或历史补读决定是否启用增量主审。

主审 follow-up 只依赖 Silo 单指针 `codex-review-ledger-latest-v1-<repo_id>-pr<N>`。`previous_context.py` 把最新 ledger 投影为 `previous-findings.json`，`followup_round.py` 消费该文件。这个上下文是可选的：没有可用 carry 时 fail-open，走全量主审，而不是放行门禁。启用前还用 GitHub Runs/Jobs 元数据确认快照仍是本 PR 最近一轮主审：按仓级 `pull_request` 运行列表（不按 workflow 过滤，任何 workflow 都可能写共享指针）找到 `previous_run_id`，要求它未被重跑到比快照更新的 attempt，且它与本轮之间没有含 gate/主审/ledger 作业的非 draft 运行（这类 run 可能审过更新的 head 却没上传 ledger）；不满足、指针不在列表内、或总耗时超过 `FOLLOWUP_FRESHNESS_BUDGET_SECONDS` 时，快照视为滞后或不可核验，回退全量主审。入口见 [gate-v2 workflow](../../.github/workflows/gate-v2.yml) 的 `Inject previous-round findings into primary review context`，判据和文件契约见 [follow-up 测试](../../tests/test_followup_round.py)。

尚在使用的终态消费者由 [`terminal_history.py`](../../.github/actions/gate-aggregator/terminal_history.py) 提供 Silo 记录。GitHub Runs/Jobs 元数据只用于定向和证明哪些 run 不会产出记录，不提供终态历史数据。主审 follow-up 复用这两个元数据判定，不读 Silo 终态记录。
