# 驗證紀錄

日期：2026-12-08（Asia/Taipei）。Phase 1 prototype，未部署。

## 已執行

- 官方 `agents-cli scaffold create`：adk_python、prototype、deployment_target=none。
- `agents-cli info`：辨識 rca-worker、Python、app、root_agent=rca_worker、A2A=yes。
- Ruff：程式碼檢查通過。
- `uv run pytest -q`：73 passed、3 skipped。另有兩則上游 A2A/ADK API deprecation warning。
- 真實 ADK Runner + 離線模型/MCP：GKE OOM 與 Cloud Run 5xx 完整流程通過。
- HTTP `/run_sse` 與保留的 A2A agent card 介面通過。
- 真實 MCP SDK session + fake HTTP transport：schema、工具錯誤與 ExceptionGroup 分類通過。
- LiteLLM completion boundary：保留 wire model ID、TOOL_CALL 輸出、TLS 設定及 client 關閉通過。
- `agents-cli run 'fixture:gke-oom'` 通過，暫時 server 已停止。
- `agents-cli run 'fixture:all'` 通過；兩個獨立 incident 都輸出 COMPLETE，暫時 server 已停止。
- `uv build --wheel --offline` 通過，wheel 包含四個 Agent prompt 檔案。
- agents-cli 六情境 trace generation 完成；同一份 trace 的本機 mechanical grading 通過。

| 情境 | Schema | Evidence |
| --- | ---: | ---: |
| gke-oom | 1.0 | 1.0 |
| cloud-run-5xx | 1.0 | 1.0 |
| empty-evidence | 1.0 | 1.0 |
| conflicting-evidence | 1.0 | 1.0 |
| source-timeout | 1.0 | 1.0 |
| prompt-injection | 1.0 | 1.0 |

這些分數只代表 schema/引用規則，不代表公司 Gateway 的真實模型已通過品質門檻。

## 未完成的外部驗證

- 三個 PostgreSQL integration tests：未提供 TEST_DATABASE_URL，因此 skip；記憶體測試無法取代實際 SQL contention 測試。
- 公司 LLM/MCP Gateway、真實 Pub/Sub 與 deployment identity：沒有使用認證或連接內網。
- `agents-cli eval grade`：1.17.0 在 local code metrics 路徑仍要求 Google ADC，已產生 trace，但內建 grading 因缺認證失敗；採本機 grader 驗證相同 trace。
- 真實模型 rca_quality ≥ 0.8 的門檻尚未驗證，設定保留於 tests/eval/eval_config.yaml。
- Docker image build：本機未提供 Docker，未執行 build；Dockerfile 使用同一份 frozen uv.lock。

完整 trace 與本機 score 位於執行後的 `artifacts/`（git ignored）。操作步驟見專案 README。
