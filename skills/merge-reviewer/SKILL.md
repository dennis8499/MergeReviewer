---
name: merge-reviewer
description: 合併審查 Git Repo 的基礎與比較分支。依 Codex Code Review 找出本次引入的缺陷，追查受影響的 Repo，透過 Web Search 查證套件版本相容性並交付繁體中文報告。
metadata:
  short-description: 固定分支差異、跨 Repo 影響與套件相容性審查
---

# Merge Reviewer

每次審查一個 Repo 的兩個分支。工作台使用綁定啟動命令與工作區範圍。直接使用依[操作指引](references/session-workflow.md)啟動，同名 Repo 指定路徑。

## 1. 固定證據

沿用目前模型與強度。新請求用 `start` 固定分支 SHA、差異、規則及套件候選。續作依 `status --summary` 的 `next_action`。讀 `review_policy.artifact` 的 `/rules` 及適用的固定 Repo 指示。舊請求缺 artifact 或有 Git ownership 錯誤時讀[審查規則](references/review-rules.md)。

## 2. 審查異動

- 以 `initial_hunk_reads_file`（舊版 `initial_reads_file`）讀完必要差異及[續頁](references/paging-workflow.md)。核對比較左側、最終呼叫端、適用的合併預覽與父版本。刪除或改名時沿舊路徑追查使用者。
- 單 Repo 查本機呼叫端。多 Repo 按[契約邊界](references/contract-boundaries.md)沿資料流查直接與間接消費端。已定位者直接查證，身分未明時用固定契約詞搜尋。
- 金額、狀態、批次配對、重試去重或契約異動，用同一個合法輸入比較兩版。v5 起在對應 coverage 標記 `behavior_required`，將案例、反證和固定證據存入 `behavior_checks`。
- 相依宣告、來源、鎖定檔或用法異動，依[套件查核](references/dependency-review.md)確認生效版本與觸發條件。v6 首批 step 自動查詢可確認公開的版本。檔案候選與新增 API 用法用 `dependency-web-search` 補查。核對本次搜尋與開頁證據，引用 ID 和原文，缺證據保留待確認。
- 找齊本次引入、可觸發且可修正的缺陷。每個根因一項，以最小差異行及影響證據定 P0–P3。靜態推導用 `code-derived`。v4 起的 `reproduced` 逐項附 `reproduction` 的步驟、環境和觀察結果。

每完成一條影響鏈，用[草稿操作](references/authoring.md)保存判定及證據。以 `coverage` 對帳必要差異，缺證據填缺口或 `pending_confirmations`，未跑測試填 `tests_not_executed`。

## 3. 核對與交付

對帳行為及套件查核，依[報告規則](references/report-style.md)用 `check` 核對變更行引用，補齊可取得的證據，再用 `finish` 發布。核對收據的完整性與固定 SHA，交付報告、問題及限制。遇到錯誤依[恢復指引](references/session-workflow.md#完成取消與錯誤)續作。
