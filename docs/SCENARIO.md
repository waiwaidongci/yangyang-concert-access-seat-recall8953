# 演出无障碍相邻座位操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `stage-access-preferences` | version |
| 2 | `activate-access-preferences` | activation |
| 3 | `ingest-seat-block` | admitted |
| 4 | `ingest-seat-block` | admitted |
| 5 | `publish-seat-rules` | control_version |
| 6 | `publish-seat-rules` | control_version |
| 7 | `find-accessible-seats` | total, policy_version |
| 8 | `find-accessible-seats` | HTTP 422 |
| 9 | `hold-access-seats` | status, key |
| 10 | `ingest-seat-block` | admitted |
| 11 | `get-seat-block` | source |
| 12 | `stage-access-preferences` | version |
| 13 | `activate-access-preferences` | activation |
| 14 | `find-accessible-seats` | total, policy_version |
| 15 | `publish-seat-rules` | control_version |
| 16 | `find-accessible-seats` | total |
| 17 | `activate-access-preferences` | activation, version |
| 18 | `find-accessible-seats` | total, policy_version |
| 19 | `ingest-seat-block` | admitted |
| 20 | `find-accessible-seats` | total |
| 21 | `access-hold-history` | 动作执行成功 |
