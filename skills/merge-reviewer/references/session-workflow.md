# 固定證據審查操作

Session 命令使用安裝套件的 `scripts/review_session.py`。工作台沿用綁定命令、工作區及認證範圍。

## 開始與恢復

PowerShell 以 `Get-Content -Raw -Encoding UTF8 -LiteralPath $file` 讀取文件。遇到 `launch.git-ownership`，依[確切路徑修復](review-rules.md#確切-repo-的-ownership-修復)核對執行身分及工作區。工作台回報 `launch.runtime-not-writable` 時核對拒絕寫入的路徑，修復權限後沿用原輸入檔、摘要與 request。

自 v4 起將搜尋格式 `git-grep-z/v1` 固定在 `review_policy.search_format`，重播時沿用擷取時的解碼規則。v5 起在 `review_policy.capture_format` 保存 `review-coverage/v2`。缺少此標記的開發版 v5 請求須用原套件續作或重新擷取。若收到 `use-original-helper`，請保留舊請求，不要修改 manifest 或混用不同格式的紀錄。

~~~powershell
python "<skill-dir>/scripts/review_session.py" start --workspace "<root>" --project "<Repo>" --base main --head feature/review --runtime-root "<runtime>" --draft-format compact
~~~

同版套件直接用 `start`，內建啟動預檢。舊版用 `capabilities` 確認格式，既有 v3 草稿依[證據契約](workspace-review.md)。續作以 `runtime_root` 和 `request_id` 查 `status --summary` 的 `next_action`，較舊 helper 用 `status`。

單 Repo 可將 `--workspace` 和 `--project` 都指向 Git 根目錄。多根工作區加 `--workspace-file`。runtime 放在 Repo 外，Windows 報路徑過長時改用較短路徑。短分支名用本機 ref，遠端名觸發同步。離線用 `--no-fetch`，重同步用 `--refresh`。

`review-agent/v6` 的 `start` 固定 `web_search_plan`。照常執行完整的 `initial_hunk_reads_file` 或 `initial_reads_file`。有公開版本時，首批 step 的 `dependency-web-search` 在隔離目錄啟動查詢專用的 Codex CLI，會增加模型用量。只執行 `start` 不會對外搜尋。查看操作結果中的 `web_search_evidence`，補查與填寫方式見[套件查核](dependency-review.md)。續作沿用本次紀錄。發布後 `status --summary` 的 `review_outcome.dependency_summary.web_search` 列版本數，完整 `status` 另含 `web_search_evidence` 和 `web_search_sha256`。舊收據缺紀錄時無從判定是否搜尋。

v5 起的 `coverage_ref` 是必要行段的分頁入口。`file_summaries` 提示大型、產生或套件檔案，仍可依原有讀取流程取得全文。`check` 不呼叫 Git，`finish` 會重新驗證固定版本、實際行號與搜尋結果。

### 比較已發布的審查

在 `preflight` 及 `start` 加 `--compare-with <previous-request-id>`，限同一 runtime 與同一 Repo。先確認前次報告和收據可驗證，再從 `previous_review` 讀索引。問題依 Repo、路徑、符號和根因匹配。缺少辨識欄位或同鍵重複時保留待確認。只有重新查證後才填 `comparison_reviews`，每列包含唯一 `previous_key`、`verification` 及本次最終版本同一路徑的 `evidence`。舊版收據缺索引時顯示無法比較。

發布後 `status` 的 `review_outcome` 保留 `priority_counts`、`coverage_summary`、`affected_repositories`、`dependency_summary` 及 `comparison_summary`。舊收據缺少的欄位表示未知。`--summary` 最多顯示三個 Repo 及歷次比較計數。工具耗時另見 `metrics`，未量測的模型用量維持未知。

## 同輪有序操作

~~~powershell
python "<skill-dir>/scripts/review_session.py" step --runtime-root "<runtime>" --request-id "<id>" --requests-file "<operations.json>"
python "<skill-dir>/scripts/review_session.py" schema --operation author
~~~

首輪傳 `initial_hunk_reads_file` 或 `initial_reads_file`。將獨立的固定讀取、指示及搜尋併成一批。跨 Repo 先[註冊契約](contract-boundaries.md)，再查固定消費端及影響鏈。用 [`author`](authoring.md) 保存草稿與 checkpoint，欄位依 `schema --operation <name>`。

## Artifact 續讀

從根節點檢視時省略 `--pointer`，避免 PowerShell 遺失空參數。分頁回應有 `next_action` 時，依 `apply-and-continue` 套用本批結果並續讀，`apply-and-review` 則保存最後一批並核對判斷。遇 `repair-view` 先保留已取得的頁面，再修正出錯位置。唯讀檢視失敗且 `session_unchanged=true` 時沿用原請求查 `status --summary`，按診斷修復。

混合編碼搜尋有 `search_scope` 時，核對可驗證命中、可驗證無命中數及 `unresolved_files` 的路徑、編碼和 blob。只沿可靠命中追查，另查無法解碼的檔案是否涉及契約。即使可靠命中為零，也不能把未解決的範圍判為無影響。

查閱舊版搜尋或 patch 時，若收到檢視版本不相容的提示，請用新操作 ID 重新查閱。v1–v3 搜尋只顯示可對應原生紀錄的命中，無法完整對應時會標為 `unresolved`。父提交補丁可顯示凍結的中間合併內容，finding 仍須引用最終變更的固定證據。

用啟動回應的 `review_policy.artifact` 讀固定準則。一般 `view` 可用 `--artifact <id> --pointer /rules`。遇到 `paging_requests_file` 原樣傳回 `view --requests-file`，逐次保存續頁狀態。批次、舊版 continuation 與已讀管理見[分頁指引](paging-workflow.md)。需要唯讀查詢時可用工作台的 `view`，或在有 `read_only_inspection` 的版本加 `--read-only`。

## 完成、取消與錯誤

~~~powershell
python "<skill-dir>/scripts/review_session.py" check --runtime-root "<runtime>" --request-id "<id>"
python "<skill-dir>/scripts/review_session.py" finish --runtime-root "<runtime>" --request-id "<id>"
~~~

`check` 先回傳 `expected_outcome` 與 `blocking_gaps`。新快照可依預存差異行段指出未命中變更的 finding。核對建議位置與根因，補上最短有效行段後重跑 `check`。無法可靠對齊的編碼仍由 `finish` 重驗固定來源。必要來源確實無法取得時，可發布保留缺口的報告。以收據的 `review_outcome` 判斷完整性。

- Exit 0 保存了報告；`cleanup_pending=true` 時沿同一 ID 完成清理。
- Exit 3 依診斷續讀、修稿或修復輸出位置，然後重試同一操作。
- Exit 2 先核對 `terminal` 與 `session_unchanged`。檢視參數錯誤可修正後續讀。若保存了 render 錯誤，可由 status／唯讀 view 查閱並用 `cancel` 清理。主動放棄請求使用同一 ID 的 `cancel`。

## 刪除契約與影響圖

刪除或更換符號時，從實際比較左側的移除行註冊舊契約。分支差異使用 ref 等於 `diff_base` 的來源，預覽差異使用固定 `head`。從最終內容的 coverage 接到舊符號的固定影響節點，再追查 peer HEAD 的消費端。詳細證據欄位見[證據契約](workspace-review.md)，鎖、快取與獨立 CLI 見[操作與負載](runtime-controls.md)。
