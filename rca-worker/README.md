# GCP RCA Multi-Agent Worker

由 agents-cli 建立的 ADK Python Phase 1 prototype，位於：

```text
Grafana Alert → Backend → Pub/Sub → durable worker job
                                      ↓
                                  Orchestrator
                                   ↙        ↘
                           Infrastructure  Observability
                                   ↘        ↙
                                  RCA → Validator → PostgreSQL dbo
```

四個 Agent 按診斷責任分工。Orchestrator 與 RCA 不持有 MCP tools；只有兩個 Investigation Agent 可透過 scoped broker 呼叫工具。

## 本機快速開始

需要 Python 3.12+、uv，以及 google-agents-cli 1.17.x。此 checkout 的工具已安裝在上一層 `.tools/`；本機 PowerShell 可先執行：

```powershell
cd C:\Users\ASUS\Desktop\sre-agent3.0\rca-worker
. ..\.tools\rca-env.ps1
uv sync --frozen --extra lint
uv run rca-demo --scenario gke-oom
uv run rca-demo --scenario cloud-run-5xx
```

在其他環境安裝工具後，可直接使用 uv 與 agents-cli；`.tools/` 不會提交到 Git。兩個 demo 都使用合成 MCP 資料與離線模型，實際經過 ADK Runner、工具呼叫、證據驗證與 job lifecycle，不需要認證。

透過 agents-cli 的本機 HTTP 入口：

```powershell
$env:RCA_MODE = 'fixture'
agents-cli info
agents-cli run 'fixture:gke-oom'
agents-cli run 'fixture:all'  # 同時處理 GKE 與 Cloud Run 兩個獨立 incident
```

fixture/eval 模式只接受明確的 fixture 請求，不會將一般事件送到 production DB。一般 worker command 僅接受 RCA_MODE=live。

## 接上現有 Backend

Backend 已完成 Grafana 的逐筆 alert 處理、正規化、incident 關聯與 outbox 發布。Worker 不接收原始 Grafana webhook。

Pub/Sub data 是 UTF-8 JSON，必要欄位如下：

```json
{
  "schema_version": 1,
  "event_type": "rca.requested",
  "rca_run_id": "00000000-0000-4000-8000-000000000001",
  "incident_id": "00000000-0000-4000-8000-000000000002",
  "alert_event_id": "00000000-0000-4000-8000-000000000003"
}
```

ID 僅為格式示例。真實 incident 與 alert_event 必須已存在於 DB，且 dbo.incident_alerts 必須有對應關聯。同一請求重送時保留相同 rca_run_id；不要每次 publish 重新產生。

Worker 從 DB 讀 scope，不信任訊息自行提供的 project/namespace。VALID、NORMALIZED、GCP 才能調查；UNCLASSIFIED 保留 WAITING_FOR_CLASSIFICATION，正規化完成後以同一 run ID 重送即可恢復。永久 validation failure 不呼叫 MCP。

正規化 resource/issue 的 GKE、Cloud Run 欄位，以及 dotted labels fallback，見 [已確認規格](.agents-cli-spec.md#normalized-alert-contract)。GCP project 字串與 dbo.projects.id UUID 分開處理。缺少 location/resource 不猜測；不完整的內部 scope hierarchy 會在呼叫模型前拒絕。

## 資料庫與 durable job

沿用 [既有 SQL baseline](../fresh-database-two-baseline-migrations-dbo.sql) 的 dbo schema。程式不執行 migration 或 create_all。DBA 須先依既有流程準備資料庫；此專案沒有變更原 SQL。

- 讀取：incidents、incident_alerts、alert_events。
- 寫入：rca_runs、worker_jobs、worker_attempts、evidence_records、rca_reports。
- Pub/Sub ACK 在 run/job 交易 commit 後才送出；模型不在 subscriber callback 內執行。
- job 以 SKIP LOCKED 領取，使用唯一 lease token 與 heartbeat；過期 worker 不能提交或覆蓋報告。
- worker 最多三次 attempt，暫時錯誤退避；第三次過期也會結束，不會永久 RUNNING。
- 證據、報告、run/job/attempt 最終狀態在同一交易提交。PARTIAL 報告完成的 job 狀態為 SUCCEEDED，run 仍保留 PARTIAL。
- run 配額寫入既有 worker_jobs.payload._rca_budget；重試不重設呼叫上限，deadline 延續第一次 job.started_at。

## 連接公司 Agentgateway

使用 [.env.example](.env.example) 建立本機 .env，或由既有 Kubernetes ConfigMap/Secret 注入同名環境變數。範例 URL 是 placeholder；實際設定可參考本 checkout 的 ../docs/agentgateway.md 與 ../deploy/。

必要設定：DATABASE_URL、PUBSUB_PROJECT_ID、PUBSUB_SUBSCRIPTION_ID、MODEL_API_BASE、MODEL_AUTHORIZATION，以及所使用來源的 MCP URL/MCP_AUTHORIZATION。LLM 與 MCP 不假設共用金鑰。

MODEL_NAME 保留既有 `dataeco:us.anthropic.claude-sonnet-5`，透過 OpenAI-compatible 介面呼叫，不會替換為 Gemini。TLS 預設驗證；公司 CA 可設 MODEL_CA_BUNDLE/MCP_CA_BUNDLE。既有明確的 MODEL_TLS_VERIFY=false/MCP_TLS_VERIFY=false 也會生效。OpenTelemetry cloud export 預設關閉，啟用時設定 OTEL_TO_CLOUD=true。

先取得工具 schema：

```powershell
$env:RCA_MODE = 'live'
uv run sre-agent-rca-worker --discover-tools > discovered-tools.json
```

此命令只 initialize/tools/list，不做 tools/call。工具名稱與用途不足以推導參數，因此第一次對接需根據實際 inputSchema 建立 operator-verified binding 檔並設定 MCP_BINDINGS_FILE。參考 [binding 格式](examples/mcp-bindings.example.json)，其中參數只適用於示例 schema，不能直接當成公司 MCP 已驗證的參數。

Binding 的 arguments 為固定模板；可用變數包括 project_id、location、cluster_name、namespace_name、pod_name、workload_name、workload_kind、service_name、revision_name、window_start、window_end。必須保留本次 context 的已知 selectors；logs/metrics/traces 與 GKE logs/events 也必須綁定時間窗。若模板含 PromQL 的 literal braces，使用雙括號 `{{` / `}}` 跳脫。

例如工具真的宣告 project_id/location/cluster_name/namespace/pod_name 時，對應 GKE profile 可把這些 arguments 綁定為 `{project_id}`、`{location}` 等。若實際宣告為 name、resource_names 或巢狀參數，需依語意建立相符 profile；本期只支援明確的頂層 string bindings。未知 schema、未宣告欄位、缺 selector、schema 在 call session 改變時皆回傳 NO_SAFE_MCP_CAPABILITY。

模型只能控制 profile 明列的 page_size/limit/max_results（1–200），不能修改 filter、PromQL、project 或時間範圍。沒有合適的 profile 時會產生 partial/failed 與缺口，不能宣稱整合成功。分頁 catalog、壓縮回應和需要無法安全綁定的動態識別碼之工具，目前會拒絕，需後續擴充 adapter。

啟動：

```powershell
uv run sre-agent-rca-worker          # pull subscription + DB job poller
uv run sre-agent-rca-worker --once   # 只處理一筆現有 DB job
```

不自動建立 topic/subscription，不部署或修改雲端資源。既有 Deployment 的 `sre-agent-rca-worker` command 可直接使用。Dockerfile 預設也是 worker；若要提供 ADK Web/A2A 可改啟動 `uvicorn app.fast_api_app:app --host 0.0.0.0 --port 8080`。HTTP 服務的部署認證需由既有 ingress/IAM 設定。

## 調查預算與證據

| 控制 | 預設/硬上限 |
| --- | --- |
| 調查輪數 | 3 |
| 每位 Investigation Agent 的遠端 tool calls | 8 |
| 每個 run 遠端 tool calls | 30 |
| 每個來源 tool calls | min(設定值, 5) |
| 每個 run model calls | 16 |
| run deadline | 120 秒，保留報告收尾時間 |
| 查詢時間窗 | starts_at 前 30 分鐘至後 10 分鐘，上限不超過現在 |
| 單一 MCP response | 2 MiB，stream 讀取時即限制 |

相同進行中查詢會合併，同一 run 的重複成功/空查詢會快取。失敗不會被當成成功。input token budget 使用 UTF-8 byte 數作保守上界，不是假裝精確計算供應商 tokenizer。

Evidence UUID、hash、參數、source、scope 與時間由 broker 產生；模型只能引用。空結果不產生可支撐正面判斷的 Evidence ID。current-state snapshot 與有時間範圍的資料分開標記；只有 resolved snapshot 不能判定歷史根因。敏感 keys、authorization、quoted secrets 與 stringified JSON 先遮蔽，再送入模型及保存。

Phase 1 不允許 confirmed 根因，也不推算業務損失。Validator 檢查 schema、引用、scope、時間及明列規則，不能證明任意自然語言內容真實；仍需實際模型 eval 與人工使用回饋。修復建議只輸出文字。

## 測試與評估

```powershell
uv run pytest -q
uv run ruff check app tests
```

PostgreSQL 測試只有在 TEST_DATABASE_URL 明確指向名稱以 `_test` 結尾的專用 DB 時執行。會在隨機 rca_test_* schema 建立 baseline 結構並清除該測試 schema，不使用 production dbo；未設定則明確 skip。

六個 case 包含 OOM、Cloud Run、空資料、矛盾、來源逾時與 prompt injection：

```powershell
$env:RCA_MODE = 'fixture'
agents-cli eval generate --dataset tests/eval/datasets/basic-dataset.json
uv run python tests/eval/offline_grade.py artifacts/traces/<產生的檔案>.json
```

本機 grader 直接評分 agents-cli 產生的 trace，要求所有 case 都存在、schema=1.0、evidence=1.0。agents-cli 1.17.0 的內建 eval grade 在本機 code metric 路徑仍要求 ADC；沒有 ADC 時可用這個本機 grader，不把它宣稱為真實模型品質通過。

要測公司模型的判斷能力，先配置 LLM Gateway 認證，再使用合成 MCP 資料：

```powershell
$env:RCA_MODE = 'eval'
agents-cli run 'fixture:gke-oom'
agents-cli eval run --dataset tests/eval/datasets/basic-dataset.json --config tests/eval/eval_config.yaml
```

最後一個命令還需 CLI Eval SDK 所需 ADC，且包含付費模型 judge。quality 門檻固定為 0.8；目前未執行此 live-model eval。eval mode 不連真實 MCP、DB 或 Pub/Sub；完整內網整合仍需另外驗證。

## 檔案入口與目前狀態

- `app/agents/`、`app/prompts/`：四個核心 Agent。
- `app/workflows/`：routing、有限調查、validation、CLI/API entry。
- `app/mcp/`：Gateway、allowlist、binding 與 response 限制。
- `app/services/`：model、evidence、budget、PostgreSQL repository。
- `app/worker.py`：durable ingestion、lease 與執行迴圈。
- [驗證紀錄](docs/validation.md)、[實作決策與待辦](docs/implementation-notes.md)、[已確認規格](.agents-cli-spec.md)。

已完成本機 prototype 與離線驗證；真實 PostgreSQL、Pub/Sub、內網 Gateway、模型品質與 Docker build 尚未驗證。Application、Network、Cloud Health、Compute 專用診斷與歷史 RCA memory 留在 Phase 2。
