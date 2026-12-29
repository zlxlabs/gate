# Gate v2 status panel

The sticky PR comment answers three questions: what did Required Gate decide
for this run, which findings still need attention, and what should the reader
do next? Its marker is `<!-- gate-v2-status-panel:v1 -->`. The marker locates
the comment; it does not authorize a PATCH. See the publisher for ownership
checks and the delivery receipt for the result of the publish attempt.

The comment is not an audit store or a source of review history. For durable
evidence, use the terminal envelope and the ledger; for the current merge
verdict, use the Required Gate check and its Step Summary. The prior reviewed
baseline comes from the per-PR ledger pointer, not from the comment.

## Entry points

- Workflow: [Required Gate v2](../.github/workflows/gate-v2.yml), jobs `gate` and `ledger`.
- Comment ownership, delivery and diagnostics: [panel publisher](../.github/actions/gate-aggregator/panel_publish.py).
- Current-run rendering: [renderer](../.github/actions/gate-aggregator/rendering.py).
- Verification: [publisher tests](../tests/test_gate_aggregator_panel_publish.py) and [renderer tests](../tests/test_gate_aggregator_panel_render.py).
- OCR reviewer comments are independent advisory projections; see the `ocr` jobs in Required Gate v2.

If publication is incomplete, look for `PANEL_PUBLISH_FAILED` and the delivery
receipt before re-running the gate job. A stale comment does not supersede the
Required Gate check.
