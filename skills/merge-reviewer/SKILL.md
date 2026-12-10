---
name: merge-reviewer
description: 合併審查 Git Repo 的基礎與比較分支。依 Codex Code Review 找出本次引入的缺陷，追查受影響的 Repo，透過 Web Search 查證套件版本相容性並交付繁體中文報告。
metadata:
  short-description: 固定分支差異、跨 Repo 影響與套件相容性審查
---

# Merge Reviewer

每次指定一個 Repo、一個基礎分支和一個比較分支。使用 GitlabWorkSpace 時沿用啟動檔與工作區範圍。直接使用時依[操作指引](references/session-workflow.md)啟動。Repo 名稱有歧義時以明確路徑定位。

## 1. 固定證據

沿用目前模型與強度。以 `start` 取得固定分支 SHA、必要差異、`review_policy` 及套件候選。既有 request 從 `status` 指出的進度續作，沿用原快照與已保存的規則。先讀 `review_policy.artifact` 的 `/rules`。舊請求缺少 artifact 或有 Git ownership 錯誤時讀[審查規則](references/review-rules.md)。逐路徑核對固定的 Repo 指示。

## 2. 審查異動

- 依 `initial_hunk_reads_file` 讀完必要差異，舊回應用 `initial_reads_file`。核對比較左側、最終呼叫端及必要的合併預覽與父版本。刪除、改名從舊路徑追查使用者。遇到續頁，依[分頁指引](references/paging-workflow.md)讀完必要內容。
- **Repo 範圍。** 單 Repo 只追查本機呼叫端。多 Repo 用[契約邊界](references/contract-boundaries.md)確認輸出是否跨 Repo。已定位的消費端直接查證，身分未明時先用固定契約詞定位，再沿資料流追查直接、間接消費端。已知必要來源缺失時保留缺口。
- **行為對照。** 金額、狀態、批次配對、重試去重或契約異動，先依固定規則比較兩版同一個可觸發的案例。保存結果與呼叫端證據後，再標記該影響鏈已審查。
- **套件相容性。** 有相依宣告、來源、鎖定檔或套件用法異動時，依[套件查核](references/dependency-review.md)確認生效版本。允許連網時用 Web Search 開啟官方上游原文，將版本與觸發條件套回固定呼叫端、設定或 CI，保存對照結果。
- **缺陷判定。** 找齊本次引入、可觸發且可修正的問題。每個根因列一項，引用最小差異行與影響證據，依固定證據定 P0–P3。未執行的重現標為 `code-derived`。

每完成一條影響鏈，用[草稿操作](references/authoring.md)保存判定、證據與待查項目。以 `coverage` 對帳所有必要差異。無法取得的必要證據使用既有缺口或 `pending_confirmations`，未執行的測試列在 `tests_not_executed`。

## 3. 核對與交付

回看行為對照及套件候選。依[報告規則](references/report-style.md)用 `check` 核對剩餘項目，補足可取得的證據，再用 `finish` 發布。查收據的 `review_outcome.review_complete` 與固定 SHA。交付本機報告連結、問題與必要限制。遇到修稿或發布錯誤按同一 [request 的恢復指引](references/session-workflow.md#完成取消與錯誤)處理。
