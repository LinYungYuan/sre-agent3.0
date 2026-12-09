# 實作決策與 review 紀錄

2026-12-08。此專案為本機可驗證的 Phase 1 prototype，未部署。

## 實作決策

1. 在使用者指定的 checkout 建立 `rca-worker/`；`.git` 為唯讀，因此沒有建立 branch、worktree、commit 或 PR。檔案完整保留在工作目錄，供使用者檢查。
2. uv 與 agents-cli 安裝在 root `.tools/`，cache 在 `.cache/`，均被忽略。避免改動機器全域環境；其他電腦需自行安裝工具。
3. MCP 工具參數沒有真實 schema 可供驗證，故採 operator-verified binding profile 加 live schema 檢查。未設定 profile、缺 selector 或 schema 改變皆拒絕呼叫。代價是上線前需要一次實際 discovery 與 mapping。
4. Windows 沙箱阻擋 asyncio 使用的本機 socketpair；以 faulthandler 定位後，離線非同步測試在允許 loopback 的工具環境執行，沒有加入 production event-loop workaround。
5. 保留 agents-cli 的 FastAPI/A2A 機制；只新增 `OTEL_TO_CLOUD` 設定，預設 false，以免本機 import 要求 GCP tracing 認證。需要雲端 traces 時明確啟用。
6. 底層採目前 scaffold 安裝的 ADK 2.16.0、MCP 2.3.0、LiteLLM 1.109.5；對照安裝原始碼與 SDK 型別，未照抄舊版 API。
7. `RCA_MODE=eval` 讓真實 Gateway 模型分析合成 MCP 資料，不連 production DB/PubSub。`fixture` 使用離線模型；`live` 才允許實際事件。這個測試邊界避免評估成本與故障影響落到正式資源。
8. agents-cli 1.17.0 的 local code metric grading 仍初始化需要 ADC 的 Eval SDK；本次改以 `offline_grade.py` 評分同一份 CLI traces。這只驗證結構與引用，不能替代真實模型品質 eval。
9. run 的配額保存在既有 `worker_jobs.payload._rca_budget`，以持有 lease 的 DB 交易預留；不增加 schema。重試延續既有 job.started_at 的 deadline。代價是每次工具/模型呼叫增加一筆小型 DB 交易；預留後中斷不退還額度，採保守計數。
10. Phase 1 沒有可信因果確認規則，因此所有 `confirmed` 結論均拒絕；只能輸出 probable/undetermined。代價是需要後續加入可驗證的因果規則，才能自動確認根因。

## Review 修正

fresh reviewer 為唯讀檢查；Critical/Important findings 已以回歸案例處理：

- live schema 必須明列所有 bound arguments，且在實際 call session 重新確認 schema；阻止 stale profile 擴大查詢。
- 保留已知 location、namespace、workload、revision 等 selector；GKE logs/events 也需時間界線。
- 空集合/空 wrapper 回傳 empty 與缺口，不產生可支撐事實的 Evidence UUID。
- 區分 window 與 snapshot；resolved incident 不得只靠現在的 snapshot 宣稱歷史可能根因。
- 完全來源逾時保留可重試 failure code；第三次 attempt 耗盡結束為 FAILED。
- worker/workflow 使用相同絕對 deadline，保留程式收尾時間；model timeout 仍保存已取得證據。
- Basic/Bearer headers、quoted password、stringified JSON 的敏感欄位會遮蔽。
- 為 LiteLLM 明確建立依 TLS/CA 設定的 AsyncOpenAI/httpx client，並在呼叫完成關閉。
- 缺 MCP_AUTHORIZATION 時不開啟連線；實際 MCP SDK ExceptionGroup 保留 typed failure code。
- 永久 normalization failure 不進 waiting；backend prequeued/unclassified run 回到 waiting。
- evidence 所需 scope hierarchy 在進 Agent 前驗證，避免最後寫 DB 才失敗。
- fixture/eval 不落入 live DB 路徑，wire event 必須提供兩個 discriminator。
- source cap 取設定值與 5 的較小值，配額與時間不因重試歸零。

## Deferred minors

- 單一 waiter 取消時，仍可能取消與其他 waiter 共用的進行中 MCP 查詢。普通並行成功路徑會合併查詢並只計費一次；取消競爭可能增加 partial 結果，需要日後將 task 的取消生命週期集中到 broker。
- context adapter 對 workload 欄位也接受對應的 dotted-label fallback，範圍比原先列出的 mapping 多。所有值仍經 identifier 與衝突驗證；未來可將 fallback 收斂為明確固定名單，降低不同 Backend 格式混用。

## Review 未驗證項目

真實 PostgreSQL 競爭、公司內網端點、部署 IAM、實際模型品質未驗證。Validator 檢查的是來源、結構、引用與明列的因果規則，不能證明任意自然語言敘述為真。
