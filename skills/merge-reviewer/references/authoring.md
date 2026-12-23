# 精簡草稿

單 Repo 的 `impact_coverage` 和 `coverage[].impact_ids` 用空陣列，本機支援引用放入 coverage 或 finding。跨 Repo 依固定契約建立可連通的影響鏈。

支援 `atomic_authoring` 時，用 `step` 保存已完成的判斷。`updates` 的 coverage／boundary／parent／Repo／impact／finding 依對應鍵合併，`dependency_reviews` 依 `candidate_id` 合併，其餘陣列整體替換。`expected_draft_sha256` 取自 status 或上次 author，衝突時先讀目前草稿。

~~~json
[{"id":"save-chain-1","op":"author","expected_draft_sha256":"<目前草稿 SHA-256>","updates":{"summary":"本次固定變更的工程結論","coverage":[{"change_id":"<change ID>","status":"reviewed","reason":"已核對適用路徑與安全反例。","evidence":[{"read_id":"<已保存 read ID>","line_start":1,"line_end":3}]}]},"checkpoint":{"completed_operation_ids":["<已保存 operation ID>"],"unread_evidence":[],"open_questions":[],"next_action":"檢查下一條契約鏈。"}}]
~~~

支援 `replace_findings` 時，撤回或重新排序用 `updates.replace_findings` 一次送出完整陣列（依嚴重度排列，編號自 F-001 連續）。清空用 `{"replace_findings":[]}`。同筆不能再傳 `findings`，單獨傳 `findings: []` 仍維持既有項目。刪除、改寫或重用已引用的編號時，須同筆明確更新受影響的 `dependency_reviews[].assessment` 或整筆 `package_changes`，重新核對引用。驗證失敗時草稿與 checkpoint 均保留原狀。

新請求使用 `review-agent/v6`。實際重現須在 finding 附 `reproduction`，例如 `{"steps":"執行 pytest tests/test_total.py","environment":"Python 3.14，固定 head","observed":"預期 30，回傳 13"}`。靜態推導用 `code-derived` 並省略該欄。修改先前紀錄時可傳 null 清除。

### 套件證據

`author`、`check`、`finish` 都會核對同一份搜尋紀錄。依[套件查核](dependency-review.md)將每個公開套件的 `web_evidence_ids` 及相符的 `sources` 填在該套件的 `assessment`。原文網址、事件或雜湊不能由草稿自行建立。補查失敗的項目可留給 helper 加入待確認，仍要保存其他缺陷與行為檢查。

### v5 起的行為與影響

業務規則變更在對應 `coverage` 列標記 `behavior_required: true`。文件、純改名或同等重構可省略。`behavior_checks` 和 `comparison_reviews` 都是整份陣列替換。先以 `coverage_ref` 核對必要行段。每個案例引用兩側存在且非空的版本。分支比較用 `merge-base` 和 `head`，整合差異用 `head` 和 `merge-preview`。同一個 ref 可用同路徑別名。實際重現另附 `reproduction`。

~~~json
{"behavior_checks":[{"change_id":"CH-0001","input":"單價 10，數量 3","before":"30","after":"13","verdict":"數量由乘法改成加法","counterevidence":"數量為 1 時也會多算 1","scenario_source":"code-derived","evidence":[{"read_id":"left","line_start":2,"line_end":2},{"read_id":"right","line_start":2,"line_end":2}]}]}
~~~

`impact_coverage[].effect` 省略時按 `related` 處理。查證相容可填 `compatible`。確認受影響填 `affected`，必須另有 finding 引用同一 Repo、固定來源及路徑，且行段與該消費端證據重疊。同檔案有多個消費端時，逐一引用各自的行段。尚待確認填 `unknown`，會保留缺口。搜尋命中僅供追查。

問題可填穩定的 `symbol` 與 `root_cause` 供後續比對。用一般 `updates.findings` 修改已引用的問題，也須同筆更新對應套件判斷。

以 `saved=true` 確認保存，留存回應的 hash 與 checkpoint。同 ID／同內容可重送。checkpoint 記錄續作進度，coverage 由草稿操作更新。`checkpoint_current`／`check_current` 表示對應目前草稿，完整診斷用 `check`。summary 寫工程結論。

能力列出 `paging_state` 時，`checkpoint.paging` 可原子保存完整分頁狀態，並要求 `author.expected_checkpoint_revision`；首次為 0，後續沿實際 `checkpoint_revision`。分頁狀態更新有獨立 revision，不能只以未變的草稿 hash 判斷是否可覆寫。成功重送只回原收據，較新的 checkpoint 保留；省略 paging 時保留既有狀態。完整操作見[分頁與恢復](paging-workflow.md)。摘要只保留完整 `paging_ref`、revision 與計數，恢復時沿引用讀取全文，不使用被截短的預覽清單。

`merge-reviewer-authoring/v1` 是 [compact 草稿](session-workflow.md#開始與恢復)格式。既有 v3 草稿使用[證據契約](workspace-review.md)。

每筆 `coverage` 可用 start 回傳的 `boundary_changes[].id` 作 `change_id`，helper 展開為原有變更鍵。`evidence` 可使用 `{"read_id":"<step 操作 ID>","line_start":1,"line_end":3}`；行號以 1 起算且包含兩端，必須已包含在該次 `read` 結果內。若舊 checkpoint 沒有 read 操作種類，先以新 ID 重新讀取。helper 從已保存的操作補入固定 Repo、source、ref 和 path；finish 仍重讀固定物件、校驗來源及行號。

依 `check` 的 `errors[].pointer` 修稿。`read_id` 用已保存的讀取操作 ID。依 `available_line_ranges` 選已讀行段，或以新操作補讀。找不到 ID 時查 `available_read_ids`。compact 與展開欄位衝突時保留一份工程事實。

多 Repo 填 `boundary_reviews`、`repository_coverage`，影響跨 Repo 才依[契約邊界](contract-boundaries.md)建立所需 impact 節點。精簡格式的 impact 節點若省略 `repo/source/path`，從首筆 evidence 補入；parent 模板會帶入固定最終來源的 `final_ref`。reviewed parent 必須同時引用對應 parent 與最終來源的必要路徑；`check` 和 `finish` 使用相同規則。待確認的 `related_changes` 可使用 change ID。所有 status、理由、判斷、測試與必要缺口都由 agent 明確提供。

每條鏈完成後保存草稿，用 `check` 核對 `expected_outcome` 與 `blocking_gaps`。`limitations` 記必要缺口，`tests_not_executed` 記未跑測試，`scope_notes` 記範圍說明。補查可取得的證據後再發布。JSON 請求使用陣列，單筆也保留 `[]`。

reviewed coverage 的既有 `reason` 缺值或 null 視為未提供文字，仍須有合法固定證據；布林、數字、陣列及物件為草稿型別錯誤。未完成 coverage 必須有非空理由。helper 不自動補造判斷理由。

純刪除變更可用比較左側實際包含該符號的固定來源作初始錨點；helper 會核對 anchor 路徑、ref、行號及本次 diff 的刪除行。若來源不是 UTF-8，helper 會標出 `encoding`；只有 `lossy=false` 的內容可作契約錨點。二進位讀取僅提供位元組大小與 SHA-256，應保留為 coverage 缺口並說明無法檢視內容。

每個 finding 寫一次情境、觸發、證據說明、預期與實際、影響及修法。範例的文字、操作 ID 及行號必須換成實際內容：

~~~json
{
  "id":"F-001", "priority":"P1", "title":"事件欄位變更使既有消費端失敗",
  "scenario":"建立訂單後處理事件", "trigger":"新版事件缺少舊欄位",
  "explanation":"固定的消費端驗證路徑仍要求舊欄位。",
  "expected":"既有消費端可處理事件", "actual":"驗證器拒絕事件",
  "impact":"既有訂單無法結算", "fix":"保留欄位別名並加入契約測試。",
  "owner":"開發", "scenario_source":"code-derived",
  "evidence":[{"read_id":"read-change","line_start":18,"line_end":24}]
}
~~~

helper 將 `scenario` 展開為 `operation_scenario`，`trigger` 同時用於 `technical_trigger`，`explanation` 對應 `technical_explanation`，`impact` 同時用於 `impact_scope`，`fix` 同時用於 `recommendation` 與 `engineering_fix`。這些欄位的具體內容仍須由 agent 提供；`code-derived` 與實際 `reproduced` 不可混用。`check` 和 `finish` 使用相同轉換，轉換後走完整 v3 驗證；helper 不自動標記 reviewed 或可以合併。

範例只描述格式；必須閱讀相關固定證據並填入實際 finding。完整 v3 欄位、測試、缺口與人工核對方式見 [v3 契約](workspace-review.md)。
