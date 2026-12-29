# Gate v2 status panel contract

Gate v2 publishes one aggregate status panel per pull request:

```text
<!-- gate-v2-status-panel:v1 -->
```

The publisher obtains its own GitHub API identity from `/user`, lists all PR
comment pages, and considers a comment owned only when both the marker and the
API author identity match. When `/user` returns HTTP 403 or 404 for an Actions
installation token, identity resolution falls back to the documented
`github-actions[bot]` / user id `41898282` pair. No other identity error enters
that fallback: 5xx, network, and invalid-response failures remain fail-open
diagnostics with `operation=IDENTITY`. The receipt records
`identity_source=user_api` or `identity_source=actions_bot_fallback`.

For ownership matching, a comment author id takes precedence; the login is
used only when the comment has no id. It PATCHes the earliest own marker
comment; a non-own comment is never modified. If no own marker exists it POSTs once, then
re-lists own markers, PATCHes the earliest one, and deletes later own
duplicates. This closes the local POST race while the gate job's per-PR
concurrency group serializes normal runs. It uses only GitHub's supported
`group` and `cancel-in-progress: false` keys. GitHub's default concurrency
queue keeps one run running and at most one pending; when a newer run arrives,
an older pending run may be canceled. A canceled intermediate run reaches no
panel publish step, and the surviving run's idempotent find/PATCH/POST and
POST self-healing still enforce the one-comment invariant.

The panel shows the current verdict and recipient action, the current Run,
Attempt and Head, and applicable primary findings from the matching audit.
The input is the current `gate-terminal.json`. The publisher compares Run and
Attempt from the footer of own comments already returned by the comment API;
a newer panel is never knowingly overwritten or deleted by an older run.
If the initial lookup finds a newer panel, delivery is `skipped` with reason
`stale_run`, and no comment is modified. An unreadable footer does not veto
an update. If a newer panel appears during POST verification, the receipt
still records the POST, but duplicate cleanup is left to a newer run.
Publication does not list or download Actions artifacts or Silo objects.
Current-round evidence already in the terminal record, such as disposition
and convergence annotations, can still be displayed. The marker is not an
ownership credential.

The aggregate step writes `gate-terminal.json` first. The terminal artifact is
uploaded before the independent `--publish-only` step can PATCH/POST the
panel; an upload failure therefore suppresses the panel update for that run.

Every aggregate GitHub API request has a 15-second per-call timeout. The
`--publish-only` phase has a wall-clock budget controlled by
`GATE_PUBLISH_BUDGET_SECONDS`, defaulting to 120 seconds. Rendering and
outbound scrubbing count toward the same budget. Once exhausted, no later
request is started and the phase remains fail-open with
`reason_code=publish_budget_exhausted`. The durable receipt
`gate-status-panel-delivery.json` records `completed_operations` and
`pending_operations`. Its v1 history keys remain present with neutral values
for compatibility; the publisher no longer produces history diagnostics.

`gate_result` is the aggregate's existing finite domain: `pass`, `fail`,
`skipped`, and `unavailable`. The explicit recipient buckets are respectively
`可合并`, `要修代码`, `无需动作`, and `修基础设施`. `skipped` also renders
`主审未跑，绿≠过审`.

OCR advisory comments use one marker per reviewer:

```text
<!-- gate-v2-ocr-advisory:<reviewer>:v1 -->
```

The OCR publisher follows the same own-author, all-pages, earliest-marker,
find → PATCH / absent → POST rule, including POST verification and duplicate
self-healing. It uses the same `/user` 403/404 Actions-bot fallback and
`identity_source` field. Delivery failures are fail-open and recorded in the
Step Summary plus the uploaded delivery diagnostic/event artifact with HTTP
status and permission category. OCR GitHub calls are capped at 15 seconds and
share a 120-second publish budget.

## 发布失败与陈旧面板

面板查找 GET 和更新评论 PATCH 对网络错误、超时及 HTTP 5xx 最多尝试三次，间隔固定两秒；HTTP 4xx 不重试。PATCH 结果不明时先 GET 原评论：回读正文与待发布的脱敏正文一致则视为成功，回读发现更新轮次则停止重试；回读失败会占用尝试次数。创建评论 POST 不重试。

日志可用 `PANEL_PUBLISH_FAILED` 检索，包含 `operation`、`attempts`、`exc_type` 和脱敏的 `reason`。delivery 回执记录 `operation`（例如 `comment_lookup`、`comment_patch`、`comment_create`）、`attempts` 与 `exception_type`；结果不明时 `delivery=unknown` 表示服务端写入状态未知，HTTP 4xx 沿用 `not_created`。面板发布失败不会改变 gate 裁决或 `--publish-only` 退出码。

尝试耗尽、不可重试错误或之后再无 gate 事件时，面板仍可能显示旧状态。人工处置：重跑该 run 的 gate job。
