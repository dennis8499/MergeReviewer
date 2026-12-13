# 固定證據審查操作

Session 命令使用安裝套件的 `scripts/review_session.py`。工作台沿用綁定命令、工作區及認證範圍。

## 開始與恢復

v4 將搜尋格式 `git-grep-z/v1` 固定在 `review_policy.search_format`。若收到 `use-original-helper`，請用原先綁定的套件續作，或保留舊請求並重新擷取。不要修改 manifest 或混用不同格式的紀錄。

~~~powershell
python "<skill-dir>/scripts/review_session.py" start --workspace "<root>" --project "<Repo>" --base main --head feature/review --runtime-root "<runtime>" --draft-format compact
~~~

同版套件直接用 `start`，內建啟動預檢。舊版用 `capabilities` 確認格式，既有 v3 草稿依[證據契約](workspace-review.md)。續作以 `runtime_root` 和 `request_id` 查 `status --summary` 的 `next_action`，較舊 helper 用 `status`。

單 Repo 可將 `--workspace` 和 `--project` 都指向 Git 根目錄。多根工作區加 `--workspace-file`。runtime 放在 Repo 外，Windows 報路徑過長時改用較短路徑。短分支名用本機 ref，遠端名觸發同步。離線用 `--no-fetch`，重同步用 `--refresh`。

## 同輪有序操作

~~~powershell
python "<skill-dir>/scripts/review_session.py" step --runtime-root "<runtime>" --request-id "<id>" --requests-file "<operations.json>"
python "<skill-dir>/scripts/review_session.py" schema --operation author
~~~

首輪傳 `initial_hunk_reads_file` 或 `initial_reads_file`。將獨立的固定讀取、指示及搜尋併成一批。跨 Repo 先[註冊契約](contract-boundaries.md)，再查固定消費端及影響鏈。用 [`author`](authoring.md) 保存草稿與 checkpoint，欄位依 `schema --operation <name>`。

## Artifact 續讀

查閱舊版搜尋或 patch 時，若收到檢視版本不相容的提示，請用新操作 ID 重新查閱。v1–v3 搜尋只顯示可對應原生紀錄的命中，無法完整對應時會標為 `unresolved`。父提交補丁可顯示凍結的中間合併內容，finding 仍須引用最終變更的固定證據。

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
