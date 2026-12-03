# 固定證據審查操作

所有 session 命令使用安裝套件的 `scripts/review_session.py`。工作台提供綁定啟動命令時沿用它，直接使用則以以下命令為入口。路徑與 ID 取自實際請求。

## 開始與恢復

~~~powershell
python "<skill-dir>/scripts/review_session.py" capabilities
python "<skill-dir>/scripts/review_session.py" preflight --workspace "<root>" --project "<Repo>" --base main --head feature/review --runtime-root "<runtime>" --draft-format compact
python "<skill-dir>/scripts/review_session.py" start --workspace "<root>" --project "<Repo>" --base main --head feature/review --runtime-root "<runtime>" --draft-format compact
~~~

例如只審查 `orders-api` 的折扣修正時，把 `--workspace` 和 `--project` 都指向該 Git 根目錄。用本機 `main` 和 `feature/review` 的固定差異驗證算式，報告引用實際有誤的行。已儲存的多根工作區加 `--workspace-file`。runtime 放在宣告的 Git Repo 外。短分支名比對本機 ref，明確遠端名才觸發同步。離線用 `--no-fetch`，需要重新同步指定遠端 ref 時用 `--refresh`。

能力宣告支援 `compact` 時使用它。依能力宣告執行 `preflight`，確認 `valid=true` 再啟動。記下 `runtime_root`、`request_id` 和 `tool_identity`；工作台傳入的 request、認證範圍與工作區設定沿用原值。續作從 `status --summary` 的 `next_action` 開始，較舊 helper 用 `status`。既有 v3 草稿依[證據契約](workspace-review.md)。

## 同輪有序操作

~~~powershell
python "<skill-dir>/scripts/review_session.py" step --runtime-root "<runtime>" --request-id "<id>" --requests-file "<operations.json>"
python "<skill-dir>/scripts/review_session.py" schema --operation author
~~~

首輪傳 `initial_hunk_reads_file` 或 `initial_reads_file`。把獨立的固定讀取、適用指示和搜尋放同一批。依 `schema --operation <name>` 查欄位與範例。跨 Repo 先[註冊契約](contract-boundaries.md)，再搜尋、讀固定消費端、補影響鏈。用 [`author`](authoring.md) 原子保存證據、判斷與 checkpoint。

## Artifact 續讀

用啟動回應的 `review_policy.artifact` 讀固定準則。一般 `view` 可用 `--artifact <id> --pointer /rules`。遇到 `paging_requests_file` 原樣傳回 `view --requests-file`，逐次保存續頁狀態。批次、舊版 continuation 與已讀管理見[分頁指引](paging-workflow.md)。需要唯讀查詢時可用工作台的 `view`，或在有 `read_only_inspection` 的版本加 `--read-only`。

## 完成、取消與錯誤

~~~powershell
python "<skill-dir>/scripts/review_session.py" check --runtime-root "<runtime>" --request-id "<id>"
python "<skill-dir>/scripts/review_session.py" finish --runtime-root "<runtime>" --request-id "<id>"
~~~

`check` 先回傳 `expected_outcome` 與 `blocking_gaps`。針對可修正缺口補證據或草稿，再重跑 `check`。必要來源確實無法取得時，`finish` 可發布保留缺口的報告。`finish` 重驗固定來源；以其收據的 `review_outcome` 判斷完整性。

- Exit 0 保存了報告；`cleanup_pending=true` 時沿同一 ID 完成清理。
- Exit 3 依診斷續讀、修稿或修復輸出位置，然後重試同一操作。
- Exit 2 回報終止診斷。若保存了 render 錯誤，可由 status／唯讀 view 查閱並用 `cancel` 清理。主動放棄請求使用同一 ID 的 `cancel`。

## 刪除契約與影響圖

刪除或更換符號時，從實際比較左側的移除行註冊舊契約。分支差異使用 ref 等於 `diff_base` 的來源，預覽差異使用固定 `head`。從最終內容的 coverage 接到舊符號的固定影響節點，再追查 peer HEAD 的消費端。詳細證據欄位見[證據契約](workspace-review.md)，鎖、快取與獨立 CLI 見[操作與負載](runtime-controls.md)。
