# SRE Agent 3.0

架構：Grafana Alert → Backend → Google Cloud Pub/Sub → RCA multi-agent。

RCA worker 已建立於 [rca-worker](rca-worker/README.md)，使用 agents-cli、Google ADK 與 PostgreSQL `dbo`。包含 Orchestrator、Infrastructure、Observability、RCA 四個 Agent，以及離線 demo、證據驗證、job lease 與重試。

請從 [啟動與整合說明](rca-worker/README.md)、[已確認規格](rca-worker/.agents-cli-spec.md) 與 [驗證紀錄](rca-worker/docs/validation.md) 開始。
