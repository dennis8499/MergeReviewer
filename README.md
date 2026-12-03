# Merge Reviewer

目前來源版本為 **0.27.1**。既有審查請求沿用原綁定套件，升級後的新請求使用新版。

Merge Reviewer 以 Codex 原生 Code Review 準則審查**單一 Repo、基礎分支與比較分支**。宣告工作區包含多個 Repo 時，只延伸檢查固定證據指出的相關契約及消費端，產生繁體中文 Merge Report。

預設沿用 [Concise 寫作規則](skills/merge-reviewer/references/report-style.md#共用-concise-規則)；只有使用者明確要求或選取 `output-style` 時，才載入其情境風格與本次必要參考。必要報告欄位、證據、缺口及錯誤資訊完整保留；要求詳解時完整說明。

首輪審查可優先讀取固定差異區段。審查中斷時，可依查詢結果接續原請求。詳見 [0.26.0 發布說明](docs/releases/v0.26.0.md)。

## 安裝與第一次使用

需求：Git（預覽需支援 `git merge-tree --write-tree`）、Python 3.10 以上，以及可載入 Codex skill 的環境。

正式版由 [Releases](https://github.com/dennis8499/MergeReviewer/releases) 下載。本機可用 `python scripts/package_release.py --tag v0.27.1` 建立 `dist/merge-reviewer-0.27.1.zip`。把 ZIP 中的 `merge-reviewer` 放到 `$CODEX_HOME/skills/merge-reviewer`。未設定 CODEX_HOME 時用 `~/.codex/skills/merge-reviewer`。原始碼安裝複製 `skills/merge-reviewer`。已有舊版時先依[升級說明](skills/merge-reviewer/references/usage.md#8-升級與舊入口遷移)處理，避免混入舊檔案。

在 Codex 對話輸入：

~~~text
$merge-reviewer 專案名稱=OrderService 基礎分支=main 比較分支=feature/payment
~~~

三個參數必填。名稱重複時用完整路徑；遠端分支明確寫 `origin/main`。本機功能分支不用先 push。

完整操作、PowerShell 安裝、工作區範例、報告及錯誤排除：[詳細使用指南](skills/merge-reviewer/references/usage.md)。

## 審查行為

- 核心準則及 P0–P3 採 Codex 原生 Code Review，套用適用的 `AGENTS.md` 背景；工具只準備固定證據及驗證覆蓋。
- 固定比較 `merge-base(基礎分支, 比較分支) → 比較分支`，另提供 preview 及 merge-parent 證據；不納入未提交內容。
- 新請求固定審查規則，並列出 NuGet、Maven／Gradle、npm、Python 常用格式的套件查核項目。允許對外查證時，搜尋公開版本的已知問題並核對專案用法。自研套件走本機審查。指定 `--no-fetch` 時，需上游查證的項目列為待人工確認。候選項漏填視為審查未完成。 [套件版本查核](skills/merge-reviewer/references/dependency-review.md)
- 開始前將固定版本及相關來源保存至自足 Git 證據庫；後續分支更新、force push 或原 Repo 清理不撤銷本次審查，也不自動重審。報告列出擷取時間，結論僅適用固定 SHA。
- 一個 Git 根目錄或只有一個 Repo 的容器停用跨 Repo 檢核；至少兩個宣告範圍內的不同根目錄才啟用。
- 永遠只有一個受審 Repo；其他 Repo 使用擷取時的 HEAD，不套用同名分支或本機修改。
- 不修改原始檔案、index 或目前分支；只同步指定遠端、建立 Repo 外的受管理證據及寫報告。
- 必要來源、預覽或影響鏈缺失時保持未完成，保留已有證據的問題。

新版使用一次 `review_session.py start`、必要輪數 `step`、一次 `finish`。每個成功同步的遠端 ref 可重用 300 秒，不同 head 可共用有效 base；peer pack 複製至獨立 context。群組工作區使用 `.review-runtime/`，單 Repo 設外部 runtime。以 request ID 查詢／取消，草稿與清理互不影響。完整 [流程、批次及恢復範例](skills/merge-reviewer/references/session-workflow.md)。

本版以 capabilities 宣告能力：`status --summary` 一次取得錯誤、缺口與下一步，`view --requests-file` 批次續讀固定 artifact。可恢復的報告輸出錯誤保留原 request／草稿／SHA，修復後沿同一 ID 重試 finish；工具版本及內容摘要保存在 session。回歸案例與配對重播見[Log 衍生流程驗收](docs/log-workflow-optimization.md)，不代表已完成模型品質或端到端加速驗收。

## 報告

~~~text
<所選Repo>/review-reports/merge-review-<時間戳>-<基礎分支commit前8碼>-<比較分支commit前8碼>.md
~~~

新報告直接產生工作台五個 H2：審查結論、問題總攬、問題詳情（工程師參考）、範圍與限制、技術審查紀錄（工程師參考）。由執行 Skill 的 agent 統一依 Codex Code Review 準則判斷，不另呼叫原生審查引擎，也不設定產品預設模型。

每項問題以編號、優先程度與名稱為標題，正文為問題描述、重現原因、預期結果、實際結果、證據、建議改善方式六區塊。完整工程內容與最小固定證據保留；新草稿工程欄位必填，舊草稿缺少時顯示「未提供」。完整版本、覆蓋、功能鏈、契約及搜尋摘要收合於同一份報告末尾；人工核對維持展開。設定值、私鑰、認證行與原始搜尋命中內容省略或遮蔽。

每次只產生一個 Markdown 檔案。時間戳為 UTC 發布時間，格式 `YYYYMMDDTHHMMSSffffffZ`（含微秒）；檔名依序使用擷取時基礎分支頂端與比較分支頂端 SHA 的固定前 8 碼，基礎分支取分支頂端而非共同祖先。同名時遞增時間戳，保留既有報告。

狀態為「發現具體問題」「沒有差異」「未發現具體問題」「待人工確認」「審查未完成」。證據不足的必要事項保留為待人工確認，不計入 P0–P3，也不能宣告通過。人工核對區可填核對人、日期與確認證據，固定審查結論保留。未發現問題不保證完全正確；未執行的專案測試不會寫成通過。

## 0.12.0 相容性

不支援 Stage、未提交、quick、直接比較、tag／commit／HEAD、多起點或 MR task。舊參數直接拒絕，不自動轉成其他審查。

公開 context/result 為 v3，見[證據與結果契約](skills/merge-reviewer/references/workspace-review.md)。GitlabWorkSpace 0.31.0 整合本版三階段入口與本機任務狀態；仍固定 MergeReviewer 0.11.0 的舊版工作台須更新完整 VSIX／組合包，不能直接替換其依賴 MR、Group quick 及收據 adapter 的技能目錄。

## 開發驗證與套件

~~~powershell
python -m pip install -r requirements-dev.txt
python -X utf8 -B -m unittest discover -s tests -v
python -X utf8 -B -m behave tests/features --tags="not @human-acceptance"
python scripts/package_release.py --tag v0.27.1
~~~

CI 使用 Windows 的 Python 3.10 與 3.14 兩個矩陣格；版本在 `skills/merge-reviewer/VERSION`，Release tag 需一致。ZIP 包含技能、使用指南、原生準則、風格、v3 契約及必要 Python helpers，不包含測試及舊收據 runtime。

main 與手動驗證會保存完整矩陣證據及 Windows／Python 3.14 的正式 ZIP，附件保留十四天。推送版本 tag 時，CI 只重用七天內、同一個最終 commit、工作流程及依賴識別均相同的 main 證據；證據或附件缺漏就重跑完整矩陣。

自動測試驗證介面、證據、延伸、報告及清理；[語意品質案例](tests/review_quality_cases.md)與[實際技能紀錄](tests/skill_acceptance_results.md)另行驗收。Helper 通過不代表模型審查品質已通過。

[helper 配對驗收工具](tests/benchmark_flow.py)以相同固定來源與實際審查草稿跑 cold／warm／staggered 五組配對，逐次比對證據、驗證結果與 finding 內容；baseline 必須使用驗收矩陣封存並核對 hash 的 `skills/baseline`。大型多 Repo 使用 `--large-multi-repo`，套用暖快取 ≤0.80、冷啟動與陸續啟動 ≤0.90 門檻；單 Repo 各情境門檻為 ≤1.05。這是 helper 效能量測，模型分析時間與語意品質另行驗收。低階固定 scenario 重播工具及參數見 `python -X utf8 -B tests/benchmark_review.py --help`。

[三階段效能重播](tests/benchmark_flow.py)比較凍結 baseline 與候選入口的冷啟動、暖快取及陸續啟動，逐次核對完整固定證據與問題內容。已有 facade 的 baseline 走相同入口；更舊版本才走相容批次 CLI。歷史量測與品質限制保留在 [0.18.0 驗收紀錄](tests/flow-acceptance-results.md)，不能代替新版驗收。

本輪逐 ref 與審查流程的結果及未完成門檻見[驗收紀錄](docs/acceptance-ref-sync.md)。[三模型驗收工具](tests/merge_acceptance_matrix.py)只準備盲測、計時與核對收據；實際模型執行與語意評分須由外部執行者完成。

同輪契約可按序批次註冊；finish 仍從固定物件重新驗證搜尋紀錄。新多 Repo context 按[契約邊界](skills/merge-reviewer/references/contract-boundaries.md)判斷實際影響；[精簡草稿](skills/merge-reviewer/references/authoring.md)可引用已讀取操作與行段，舊 v3 草稿及 context 維持相容。check 不執行 Git，也不宣告證據已驗證。

`review_report.py --retain-on-validation-error` 是選用的修稿模式：可修草稿錯誤回傳 exit 3 與診斷並保留 owned context，修正後重試；來源損毀、終止錯誤與發布失敗仍清理。舊呼叫預設的退出碼、報告格式及失敗清理行為保留，成功或最終放棄時須清理 context。

## 文件

- [技能流程](skills/merge-reviewer/SKILL.md)
- [詳細使用指南](skills/merge-reviewer/references/usage.md)
- [原生準則與證據](skills/merge-reviewer/references/review-rules.md)
- [報告風格](skills/merge-reviewer/references/report-style.md)
- [分支證據與 v3 契約](skills/merge-reviewer/references/workspace-review.md)

執行配額、快取及相容入口見 [操作與負載](skills/merge-reviewer/references/runtime-controls.md)；設計背景見 [執行最佳化](docs/runtime-optimization.md)。升級時使用完整 ZIP，避免混合不同版本的 helper。
## 完整審查效能與品質驗收

歷史完整矩陣仍以固定的 `e2430b69b005226a1d77402bb090289c74e31dc2`／MergeReviewer 0.20.1 為基準；不隨本輪增量比較變更。驗收排程採五組交錯配對；大型多 Repo 完整審查比值中位數須 ≤0.90，單 Repo 須 ≤1.05，helper 暖快取須 ≤0.80、冷啟動與陸續啟動須 ≤0.90。這些都是待量測的目標，須同時通過獨立語意稽核才算達標。

請在所有 Git Repo 之外準備全新驗收矩陣。預設會封裝指定 commit，並在建立案例前驗證技能內容雜湊：

```powershell
python -X utf8 -B tests/merge_acceptance_matrix.py prepare --root <fresh-matrix-root> --candidate-skill skills/merge-reviewer
```

量測及稽核門檻見 [acceptance-ref-sync.md](docs/acceptance-ref-sync.md)。CI 目前涵蓋 Windows 上的 Python 3.10 與 3.14。

本輪另固定 0.23.0 commit `5a255fc9f35643eb4164fc893826cec42737ccbe`。Helper 互動使用 `tests/replay_log_workflow.py --comparison-mode presentation --interaction-mode paging --repeats 5`，允許呈現調整但核對問題事實、引用、片段與結論；預設仍為 `strict`。`python -m tests.compare_review_models --help` 提供實際 Codex 配對入口，五個來源夾具與答案分離，凍結兩版內容、保留所有執行與失敗。機械核對通過仍須逐份審查語意，不能當成正式專案正確率。
