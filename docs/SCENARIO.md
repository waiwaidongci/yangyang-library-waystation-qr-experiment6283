# 巡回阅览站地图上的占位扫码提示组件的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`assign-stop-qr-prompt` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-qr-prompts` | `edition`、`accepted` |
| 2 | `activate-qr-experiment` | `edition`、`epoch` |
| 3 | `bind-prompt-monitor` | `generation` |
| 4 | `import-prompt-counters` | `recorded` |
| 5 | `bind-prompt-monitor` | `generation` |
| 6 | `import-prompt-counters` | `recorded` |
| 7 | `assign-stop-qr-prompt` | `selected`、`epoch` |
| 8 | `record-qr-visit` | `recorded`、`item` |
| 9 | `import-prompt-counters` | `recorded` |
| 10 | `diagnose-current-inputs` | `violations`、`findings` |
| 11 | `assign-stop-qr-prompt` | `selected` |
| 12 | `compare-receipt-inputs` | `repeatable_inputs` |
| 13 | `import-prompt-counters` | `recorded` |
| 14 | `diagnose-current-inputs` | `violations`、`findings` |
| 15 | `assign-stop-qr-prompt` | `selected` |
| 16 | `record-qr-visit` | `recorded` |
| 17 | `assign-stop-qr-prompt` | `selected` |
| 18 | `import-prompt-counters` | HTTP 409 |
| 19 | `sample-outcomes` | 业务成功 |
