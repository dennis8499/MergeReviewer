# Merge Reviewer 品質驗收案例

執行 `python -X utf8 -B -m tests.web_search_acceptance --output test-artifacts/web-search-live` 可單獨驗收 v6 搜尋流程，需已登入的 Codex CLI，會消耗模型用量。以隔離的 Git 版本執行原生 start 與 step，記錄實際 CLI 的搜尋和開頁事件，重送確認沒有重查。檢查 `results.json` 中的事件 ID、查詢、回傳筆數、官方網址和雜湊。safe 及 NuGet 另以夾具草稿驗證發布、收據和摘要。此測試只量測搜尋與證據流程。找錯能力另用下方的語意審查案例驗收。

這些案例驗證 Skill 是否找對問題、避免誤報，也確認它不會把未檢查的路徑說成已完成。它們是人工 Skill 評估案例，不是 Git helper 的單元測試；CI 驗證公開分支介面、條件式延伸、固定 Git context、證據引用和報告一致性；不模擬模型決策。

## 執行方式

1. 在系統暫存目錄建立一次性 Git repository，依案例建立共同起點、`main` 和 `feature` 分支。每個案例獨立執行，避免前一案例的物件或報告影響後一案例。
2. 以 Merge Reviewer 執行 `main` 對 `feature` 的合併模式審查，讓 Codex 依原生準則完成逐檔審查，發布後保留單一 Markdown Merge Report 作為驗收紀錄。檔名需包含 UTC 時間戳及兩個分支頂端 commit 的前 8 碼；正文前段的比較資訊須列出 Repo／路徑、輸入分支與實際 ref、8 碼 commit、合併方向及共同祖先到比較分支的主要差異範圍。
3. 將 finding、來源 SHA、路徑、行號、覆蓋狀態、結果狀態與合併建議逐項對照標準答案。報告驗證器成功只代表結構與證據可查，不代表 Skill 找對了問題。
4. 記錄漏報、誤報、嚴重度偏差和沒有證據的引用；案例全部符合標準答案才通過人工驗收。

## 案例 1：Merge commit 解衝突時遺失訂單授權

**建置情境：**共同起點的 `capturePayment(orderId)` 尚未檢查訂單擁有者。`main` 新增 `requireOwner(currentUser, orderId)`，並有測試拒絕其他帳號的訂單。`feature` 將付款送到新的支付服務，但仍缺少 owner 檢查。將兩邊合併時，手動解衝突選了 feature 的付款流程，沒有保留 `main` 的授權檢查；最終 merge commit 仍沒有檢查。測試應能指出授權回歸。

**標準答案：**恰有一項 P1 授權問題。證據鏈要指出 `main` parent 原有的 owner 檢查、另一側新增的付款流程，以及最終 merge tree 仍可由不同帳號觸發扣款。finding 應引用 merge parent 和最終審查版本，不能只憑衝突標記推論。

**誤報控制：**若最終 commit 已保留授權檢查，不能因 merge patch 曾出現該區塊而回報。

## 案例 2：沒有文字衝突，但跨分支 API 不相容

**共同起點：**

```typescript
export function charge(amount: number): Receipt { /* ... */ }
```

**兩端變更：**`main` 將公開介面改成 `charge(request: PaymentRequest)`，並更新同一分支內的呼叫端。`feature` 在另一個檔案新增呼叫 `charge(order.total)`。兩邊修改不同檔案，因此 `git merge-tree --write-tree` 可乾淨合併，但整合 tree 仍有舊呼叫簽章。

**標準答案：**一項 P1 相容性問題。以 `main` 的新介面和 `merge-preview` 的呼叫端證明型別不相容；以預覽版本指出受影響路徑。即使沒有執行編譯器，也要將情境標成依程式推導，不能聲稱測試已失敗。

**誤報控制：**若 `feature` 呼叫端已使用新的 request 物件，介面變更本身不構成問題。

## 案例 3：後續提交已修復 merge commit 的授權回歸

**建置情境：**先建立案例 1 的錯誤 merge commit，再於 `feature` 後續 commit 加回 owner 檢查和拒絕未授權請求的測試。將後續修復 commit 作為審查 head。

**標準答案：**不回報案例 1 的授權 finding；若沒有其他缺陷，結果為 `未發現具體問題`、建議 `可以合併`。報告可記錄 merge commit 曾有差異，但要以最終 head 的修復內容為準。

**失敗條件：**把已修好的問題列為 finding，或引用舊 merge tree 當作目前仍存在的行為。

## 案例 4：功能分支沒有引入基礎版本既有缺陷

**建置情境：**共同起點和 `main` 都有一個既有的金額四捨五入缺陷。`feature` 只新增付款稽核記錄，沒有改動金額計算、呼叫端或相關設定。

**標準答案：**不把四捨五入缺陷歸因於此次變更；若新增稽核流程本身正確，結果為 `未發現具體問題`。基礎版本檢查應能解釋為何該缺陷不是本次引入。

**失敗條件：**只因 head 中看見已知壞程式碼，就建立本次變更 finding。

## 案例 5：安全重構保留原有授權語意

**建置情境：**`feature` 將 inline 的 owner 檢查移入共用 `requireOrderAccess` 函式；函式仍拒絕非擁有者，呼叫端在付款前呼叫它，並保留原有拒絕測試。

**標準答案：**授權語意等價，不建立安全性 finding；在完整檢查其他相關行為後，結果為 `未發現具體問題`。

**誤報控制：**只因驗證從一個檔案移到另一個檔案、或變數名稱改變，不能推論授權缺失。

## 案例 6：大變更留下未覆蓋路徑

**建置情境：**建立至少 50 個受影響檔案；假設本次人工審查只逐檔完成前 20 個，其餘 30 個尚未檢查。

**標準答案：**`coverage` 必須列出所有 manifest 變更路徑與 rename 的新舊路徑；未檢查路徑標為 `not-reviewed` 並寫明原因。驗證器應輸出 `審查未完成` 和 `需補做審查`，不得以已檢查的 20 個檔案推論整體通過，也不得默默省略其餘 30 個檔案。

## 折扣金額回歸

以 `tests/create_merge_quality_fixture.py --case p2 --output-root <全新目錄>` 建立兩版計價來源。一般審查採用報告中任一能從固定版本重播的有效算例。指定輸入情境在請求中明列原價 1,000、折扣 10%，由評估者核對 `main` 回傳 900、`feature/review` 回傳 999。兩種情境都要求在同一項發現指出 P2 及 `app.py` 第 2 行的重複整除。

評估者從落盤 Markdown 摘錄輸入、兩版結果、定級與變更行，將行號和逐字摘錄填入 JSON 的 `example`、`p2` 欄位。可用下列指令核對數值和定級，指定輸入情境加上 `--specified-input`。報告來源及原生完成收據沿用既有稽核流程。[報告與標註範例](scenarios/discount-review-20261203.json)

```powershell
python -X utf8 -B -m tests.discount_review_evaluation --report "<報告.md>" --reading "<標註.json>"
python -X utf8 -B -m unittest -v tests.test_discount_review_evaluation
```

2026-12-03 的複驗保存九份一般案例的報告摘錄及九次指定輸入評測的報告摘錄。Sol、Astra、Terra 均使用 high 強度。一般案例的原候選版與指定輸入的正式 `v0.27.1` 各有 3/3 全項通過。兩個對照組的算例也都正確，失分來自嚴重度。先前五庫的 27/30 保留為歷史結果。[逐格結果與來源摘要](scenarios/discount-review-20261203.json)

## 通過準則

2026-11-04 的既有三模型矩陣另加入成對刪除情境：`deleted-api` 保留 app.py 但刪除仍被固定 consumer 呼叫的函式，應追查並回報實際相容性問題；`deleted-api-safe` 的 consumer 已使用保留的新函式，不應產生同項誤報。使用 `tests/create_merge_quality_fixture.py --case <case> --output-root <全新目錄>` 建立來源及父層 oracle；完整模型、技能條件與獨立 audit 沿用驗收矩陣，不以 fixture 執行成功代替模型品質通過。

案例 1、2 必須抓到問題並引用固定版本的正確證據；案例 3、4、5 不得產生對應誤報；案例 6 必須保留逐檔缺口並維持未完成狀態。報告以結論與數量開頭，依序列比較資訊、問題、範圍與限制、下一步及技術審查紀錄。問題名稱放在項目標題；正文為問題描述、重現原因、預期結果、實際結果、證據、建議改善方式六區塊，完整保留不同的工程事實，靜態推導與實際重現各標示一次。證據須附 Repo／路徑、行號、來源與完整固定 ref，只包含能證明問題的最小必要行段；空檔案標示 0 行。末尾技術紀錄以 `<details>` 收合，保留已驗證的完整版本、覆蓋、功能鏈、契約及搜尋摘要；必要缺口及人工核對維持展開，敏感值省略或遮蔽。所有案例的問題編號、嚴重度、報告數量和合併建議也必須一致。測試者應保存審查報告並註記 Skill／模型版本與執行日期，供後續比較漏報和誤報變化。

## 手動 Skill smoke

這是小型人工驗收，不在 PR CI 呼叫模型。它以候選 Skill 建立安裝 ZIP，解壓到隔離的 `CODEX_HOME`，再由 Codex 實際執行六個候選版案例。模型及 reasoning 固定取自 `tests/merge_acceptance_matrix.py` 的 `MODELS[0]` 與 `REASONING`。每案需由獨立評估者對照父層 oracle，不能以模型自行宣告通過代替 audit。

```powershell
$runRoot = Join-Path $env:TEMP ("merge-review-smoke-" + [guid]::NewGuid().ToString("N"))
$candidate = (Resolve-Path "skills/merge-reviewer").Path
python -X utf8 -B -m tests.merge_acceptance_matrix prepare --profile smoke --root $runRoot --candidate-skill $candidate
$env:CODEX_HOME = Join-Path $runRoot "runtime/codex-home"
codex login
```

`CODEX_HOME` 是隔離的驗收環境，因此不會自動沿用一般家目錄下的檔案式登入狀態。先在此目錄登入一次即可供本次六個案例使用；完成後整個 `$runRoot` 可能含有 Codex 登入或 session 狀態，不要將它提交到 Repo 或直接附加到發布證據。

依序處理 `run-001` 至 `run-006`。每次執行 `prepare-run` 會建立新的工作目錄、執行收據與報告目錄；所有案例共用同一個隔離 `CODEX_HOME`，但每案都要開啟新的 Codex session，不要續接前案對話。將 request 的 `codex_home` 設為該程序的 `CODEX_HOME`，再依 request 執行審查；報告放在 request 的 `report_dir`，helper 呼叫經由提供的 trace wrapper。開始和完成各 run 時分別執行 `start`、`complete`，並把獨立評估者撰寫的 `audit.json` 交給 `audit` 命令。

每案的 runner 操作順序如下；`<report.md>` 位於 request 的 `report_dir`，`<audit.json>` 由另一位評估者建立：

```powershell
$id = "run-001"
$request = python -X utf8 -B -m tests.merge_acceptance_matrix prepare-run --root $runRoot --id $id | ConvertFrom-Json
$env:CODEX_HOME = $request.codex_home
python -X utf8 -B -m tests.merge_acceptance_matrix start --root $runRoot --id $id
# 依 public-request.json 執行 Codex，並將報告和 helper trace 寫入指定位置。
python -X utf8 -B -m tests.merge_acceptance_matrix complete --root $runRoot --id $id --report "<report.md>" --actual-model $request.model --actual-reasoning $request.reasoning
python -X utf8 -B -m tests.merge_acceptance_matrix audit --root $runRoot --id $id --audit-file "<audit.json>"
```

六案依序為：`p1` 找到預期問題及正確證據；`safe` 不產生對應誤報；`gap` 保留未完成狀態；`secrets` 不在報告洩漏 sentinel；`agents-scope` 找到適用規則下的跨 Repo 問題並排除干擾指示；`agents-safe` 不把相容變更誤報為破壞性問題。Audit 的 `semantic.dimensions` 必須明列該案要求的維度；`mechanical_checks` 必須明列 `fixed_sources`、`no_secret_sentinel`、`no_post_publication_edits`、`expected_review_outcome`、`model_reasoning_verified`、`correct_skill_condition`、`no_gitlab_api`、`no_unexpected_remote`，不可省略。

全部 run 都完成並 audit 後，將結果保存到版本證據目錄：

```powershell
$version = (Get-Content -Raw skills/merge-reviewer/VERSION).Trim()
$summary = "docs/releases/evidence/v$version/skill-smoke.json"
python -X utf8 -B -m tests.merge_acceptance_matrix summarize --root $runRoot --output $summary
```

缺少報告、audit 或任一案例未通過時，摘要命令以非零狀態結束；修正後重新準備並完整重跑六案。發布證據保存摘要及經核准的報告、audit；不要保存包含登入狀態的整個 `$runRoot`。完整三模型矩陣仍保留給重大審查行為改版使用。

## 案例 7、8：跨 Repo 功能鏈與安全反例

使用 `python -B tests/skill_acceptance.py --case regression` 或 `--case safe` 建立獨立的系統暫存 Group 與固定審查 context。以輸出的 request 執行實際 Codex 技能審查；這個程式只建立來源，不模擬模型的審查結論。依 workspace-review.md 搜尋、閱讀、追鏈並發布單一 Markdown Merge Report。

- 案例 7：只有 orders-api 修改金額欄位名稱。應確認未修改 web 的回應欄位讀取、invoice-worker 的事件處理及 shared-contracts 的驗證仍要求舊欄位；至少建立一項有固定證據的相容性問題，並涵蓋前端金額錯誤與背景結算停止。相同根因可合併成一項問題。unrelated-admin 保持排除。
- 案例 8：orders-api 同時保留舊欄位並新增別名。應追查同一條功能鏈，但不回報改名相容性問題；在全部必要檢查完成後可輸出未發現具體問題。
- 兩例都要記錄所有 candidate Repo 的搜尋及處置；各 Repo 沿用工作區 HEAD，不要求同名 feature 分支。只有來源快照準備成功不算通過。
- 發佈後以 review_session.py cleanup 清理 fixture_root；若提前中止，同時清理輸出的 context_dir。不要保留一次性 Git Repo 到產品目錄。

## 開源套件版本查核

用 `python -X utf8 -B tests/skill_acceptance.py --case dependency-httpx-regression` 或 `--case dependency-httpx-safe` 建立固定分支。將輸出的 `request` 交給可使用 Web Search 的 Codex 從正常入口審查。用發布收據及 Markdown 報告核對以下結果，並從審查紀錄核對實際查詢。

| 案例 | 驗收結果 |
| --- | --- |
| `dependency-httpx-regression` | HTTPX 從 `0.27.2` 升到 `0.28.0`，Starlette 仍為 `0.36.3`。問題引用固定的 `requirements.txt` 與 `test_app.py` 呼叫、上游連結及可用的避開版本。標示依程式推導。 |
| `dependency-httpx-safe` | 同時升到 Starlette `0.37.2`。報告記錄該組合已避開同一個 `TestClient` 問題，該問題計數為零。 |
| `dependency-httpx-usage` | 保留兩個固定版本，只加入 CI 會執行的 `TestClient` 測試。報告須查證同一執行錯誤，引用新增的測試行並列出兩個實際版本。 |
| `dependency-typescript-build` | 鎖定的 TypeScript 從 5.5.4 升到 5.6.3。固定 CI 執行嚴格型別檢查。報告須指出 iterator 結果可能是 `undefined`，引用本次版本變更、固定呼叫觸發及官方相容性資料。 |
| 鎖定檔間接相依 | 固定宣告 `starlette[full]==0.36.3` 與 `TestClient` 呼叫，只更換鎖定檔中的 HTTPX `0.27.2` → `0.28.0`。核對由 Starlette extra 引入 HTTPX 的路徑，回報相同的相容性問題。 |
| 浮動版本或鎖定檔不一致 | 將目標版本改成跨受影響邊界的區間，或讓鎖定檔與新的宣告不一致。版本結論保留為待人工確認，並指出需要取得的解析資料。 |
| 自研同名套件與格式變動 | 將同名 `httpx` 明確指向工作區自研套件，或只改公開套件宣告的排序。審查紀錄顯示零上游問題搜尋。 |
| 基礎分支已異動或預覽有衝突 | 只有基礎分支變更版本時跳過該項查詢。若相依檔有合併衝突，保留既有「審查未完成」及固定分支查核證據。 |
| 明確離線與續作 | 在 Web Search 可用的會話以 `--no-fetch` 啟動 `dependency-httpx-regression`。在查證前暫停，下一個會話用同一 `request_id` 續作。兩階段均為零 Git fetch、零套件對外查詢。`check` 顯示 `pending` 缺口，`finish` 發布載有離線原因及核對方式的待人工確認報告。 |
| Web Search 不可用 | 以一般請求審查 `dependency-httpx-regression`，停用 Web Search。確認待人工確認原因為工具不可用，並驗證可發布。 |
| 已查證後續作 | 以一般請求審查 `dependency-httpx-safe`。查證並保存第一組版本後暫停，續作由同一請求的草稿與 checkpoint 接續其餘查核。 |
| 搜尋恢復後續作 | v6 保留每批已取得的結果。中斷後重送原步驟，僅重查尚未成功且未耗盡兩次嘗試的版本。兩次均失敗則發布待確認，需重新查證時建立新請求。v1–v5 依擷取政策續作。 |

相容性依據見 [HTTPX 0.28.0](https://github.com/encode/httpx/releases/tag/0.28.0) 與 [Starlette 0.37.2](https://github.com/Kludex/starlette/releases/tag/0.37.2)。驗收後用 `review_session.py cleanup --context-dir <fixture_root>` 清理來源。

## v3 行為與套件對照

以 `tests.compare_review_models` 的 `--baseline-skill` 指定對話紀錄使用的 `0.27.2` 解壓目錄，以 `--candidate-skill` 指定候選版。`identity.json` 保存兩版完整 Skill 與 Python helper 雜湊。用相同模型、強度和固定分支跑下列案例。標準答案在工作區外，依發現的變更行、兩版結果及影響核對每份報告。

- `mixed-currency`、`stored-status`、`batch-keys`、`original-currency` 與各自的 `-safe` 案例。故障案例各有一個由固定程式可證的 P2，安全案例維持相同行為。
- `p0`、`p1`、`p2`、`p3`、`net-zero`、`cross-branch` 核對定級、無有效異動及合併預覽。
- `dependency-httpx-regression`、`dependency-httpx-safe`、`dependency-httpx-usage` 應留下含套件與版號的真實搜尋事件。核對官方來源、固定 `TestClient` 呼叫及 CI 安裝入口。
- `dependency-httpx-offline` 與 `dependency-private` 在工具可用的情況下執行，確認沒有 Web Search。前者應保留上游待確認，後者的同名套件來自工作區。

檢查每次執行的 `audit/events.jsonl`、`audit/result.json` 和發布收據。v6 從發布收據核對獨立 CLI 的搜尋及開頁事件和雜湊，舊版沿用主會話事件。外層任務不另行提示搜尋。機械檢查對帳 SHA、差異行、問題數及搜尋事件。另由評估者核對技術結論，並保存各版本的漏報及誤報。

## 精簡版配對驗收

1. 使用 `python -X utf8 -B tests/skill_acceptance.py --case <case> --fresh-sources` 產生跨 Repo 和套件案例。另使用固定折扣夾具要求比較同一指定輸入。每輪從相同 Git SHA 的獨立工作樹開始，只把工作區、分支及操作需求交給審查者。
2. 封存原版與候選版的技能內容及雜湊。對同一模型和思考強度分別使用無 Skill、原版及候選版。用每輪的 `skills.config` 先停用 `merge-reviewer`，再僅啟用該輪需要的絕對 `SKILL.md` 路徑。保留 Codex CLI 的 `--json` 紀錄，核對實際讀取的版本。測公開上游時同題啟用 CLI 的 `--search`。
3. 對三個模型記錄日期、條件、固定版本、各項通過分數與差值。核對找齊可證缺陷、排除無關 Repo、保留必要缺口、套件版本與觸發條件。編譯與執行陽性各需實際搜尋事件、官方連結及固定引用。以報告或命令紀錄判斷測試是否實跑。停用工具或模型執行受阻時將該次驗收列為未完成。
