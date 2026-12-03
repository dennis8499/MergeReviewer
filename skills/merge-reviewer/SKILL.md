---
name: merge-reviewer
description: 審查一個 Repo 已提交的基礎分支與比較分支，從固定差異及受影響的消費端找出本次引入的 P0–P3 缺陷，交付繁體中文合併報告。
metadata:
  short-description: 固定版本的合併審查、必要影響追查與報告
---

# Merge Reviewer

取得恰一個 Repo、基礎分支、比較分支及宣告的工作區邊界。有歧義時補齊輸入。比對對象為已提交分支，支援本機分支名稱及明確遠端名稱。發 MR 前核對線性歷史與 Issue 走 Commit 準備流程，上版依賴走上版檢查。

## 1. start 固定版本與規則

由目前 agent 沿用選定模型及強度。從安裝的 `scripts/review_session.py capabilities` 查能力。工作台提供啟動參數時，沿用其 workspace、project、runtime、auth-scope 與 request ID。已儲存工作區加 `--workspace-file`。單 Repo 使用所有 Git Repo 外可寫的 `--runtime-root`。有 `launch_preflight` 時先以相同參數跑 `preflight` 並確認 `valid=true`。已存在的 request 直接恢復。

~~~powershell
python "<skill-dir>/scripts/review_session.py" start --workspace "<root>" --project "<Repo>" --base "<base>" --head "<head>"
~~~

能力列出 `compact` 時加 `--draft-format compact`，較舊 helper 使用 v3。短分支名只解析本機 ref。明確指定遠端 ref 才依五分鐘收據精確同步；`--refresh` 針對本次指定 ref。其他 Repo 固定本機 HEAD。`--no-fetch` 全程使用本機證據。分支審查的固定證據來自本機 Git，不呼叫 GitLab API。遇到 ownership 錯誤按[確切 Repo 修復](references/review-rules.md#確切-repo-的-ownership-修復)。

保存 `request_id`、`runtime_root`、context、草稿、固定索引及 `tool_identity`。開始或恢復時讀取本次 `review_policy` 指向的 artifact，以 `view --artifact` 續讀 `/rules`。舊請求讀[審查規則](references/review-rules.md)。逐層核對固定版本中涵蓋目標路徑的 `AGENTS.md`。

## 2. step 逐條審查與保存

~~~powershell
python "<skill-dir>/scripts/review_session.py" step --runtime-root "<runtime>" --request-id "<id>" --requests-file "<initial-read-file>"
~~~

1. 首次使用 `initial_hunk_reads_file`，缺少時用 `initial_reads_file`。逐一核對必要差異、呼叫端、base/head、適用的 merge-parent 與 merge-preview。刪除或改名從比較左側的行追查舊使用者，再讀最終版本。對二進位、失真解碼或未讀內容記錄缺口。
2. 合併當輪獨立讀取及搜尋。遇到 `paging_requests_file`，原樣交給 `view --requests-file`；舊版沿實際 continuation。依[分頁與恢復](references/paging-workflow.md)讀完必要頁面，再確認與保存。零命中本身不能結束追查。
3. 多 Repo 先讀[契約邊界](references/contract-boundaries.md)，用固定證據選 `repo-local`、`identified-repos` 或 `workspace`，逐項填 `boundary_reviews.outcome`。固定資料流留在受審 Repo 時用 `contained`，已跨 Repo 的契約用 `propagates` 並追查消費端，必要來源無法驗證時用 `unresolved`。每個其他 Repo 另依規則填 `repository_coverage.status`。
4. 有 `dependency_candidates` 或相依宣告、來源或鎖定檔變更時，依[套件查核](references/dependency-review.md)逐項保存 `dependency_reviews`。對外查證需要同一請求的 `no_fetch=false` 和可用的 Web Search。check 與 finish 只讀已保存結果。
5. 判斷本次變更、可達的觸發條件、實際或推導的結果與影響，核對安全反例。定級以固定證據支持的影響為界。數值回歸以兩版算式核對一般與邊界輸入，列出各自的預期值和實際值，優先沿用固定測試或契約中的範例。一般功能產生錯誤結果可列 P2，僅有低影響時可列 P3。升為 P1 要指出使影響嚴重的實際使用路徑或契約。只列可修正的 P0–P3，附修正方向與 Repo、source、SHA、路徑和行號。靜態推導標為 `code-derived`，證據遮蔽敏感值。每完成一條鏈便保存判斷、引用、待讀項與下一步。有 `atomic_authoring` 時依[精簡草稿](references/authoring.md)原子保存並回讀；既有 v3 草稿依[v3 契約](references/workspace-review.md)。

例如已讀到供應端刪除欄位，但固定快照缺少明載必要的消費端，已有程式缺陷照實列出，消費端仍列缺口。把必要證據缺口放入 `limitations`，未跑測試放入 `tests_not_executed`，宣告範圍說明放入 `scope_notes`。

## 3. check 核對，finish 交付

依[報告風格](references/report-style.md)完成草稿。只有使用者明確要求或選取 output-style，才載入該 Skill 與當次參考。

~~~powershell
python "<skill-dir>/scripts/review_session.py" check --runtime-root "<runtime>" --request-id "<id>"
python "<skill-dir>/scripts/review_session.py" finish --runtime-root "<runtime>" --request-id "<id>"
~~~

`check` 回傳 `expected_outcome`、`blocking_gaps` 及待補項，`evidence_verified=false`。先補可取得的證據；必要證據確實無法取得時，可以發布明列未完成的報告。`finish` 驗證固定證據，在所選 Repo 的 `review-reports/` 寫入五區塊報告。以收據的 `review_outcome.review_complete`、固定 SHA 與缺口決定回覆。交付本機報告連結、發現與必要限制。

| 結果 | 下一步 |
| --- | --- |
| exit 0 | 報告已保存。核對收據；`cleanup_pending=true` 時沿原 ID 重試清理。 |
| exit 3 | 沿原 ID 修稿、續讀或修復發布位置，再重試所指操作。 |
| exit 2 | 回報終止診斷。渲染、取消及清理依[恢復與發布](references/session-workflow.md#完成取消與錯誤)。 |

恢復時查 `status --summary`，舊版用 `status`。沿 `next_action` 和 checkpoint 從固定快照接續；`check_current=false` 時重跑 check。支援 `read_only_inspection` 時使用 `view --read-only`。重送批次、工具相容性與配額依[操作範例](references/session-workflow.md)和[操作與負載](references/runtime-controls.md)。
