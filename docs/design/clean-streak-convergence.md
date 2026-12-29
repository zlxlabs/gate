# Clean-streak convergence（已退役）

多轮 clean-streak 不再用于 gate 判定；原设计保留在本文件的 Git 历史中。
终态历史仅从 Silo `d30` 读取，不再双读 GitHub Actions Artifact ZIP，也不再使用本地历史 sidecar。

终态历史入口见 [terminal_history.py](../../.github/actions/gate-aggregator/terminal_history.py) 的 `_load_pr_convergence_history`；GitHub PR/Runs/Jobs 元数据仍用于定向和证明 draft run 未产出终态，不是终态记录来源。
Disposition 回执是独立契约，读取入口见 [gate_io.py](../../.github/actions/gate-aggregator/gate_io.py) 的 `_fetch_disposition_receipts`。
