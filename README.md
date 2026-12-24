# MergeReviewer

依 Codex Code Review 準則審查一個 Git Repo 的已提交分支。固定基礎與比較分支的 SHA，沿證據查證受影響的 Repo 與套件版本，產生一份繁體中文 Merge Report。

## 安裝與使用

需要 Python 3.10 以上、Git 和支援 Skills 的 Codex。從 [GitHub Releases](https://github.com/dennis8499/MergeReviewer/releases) 下載完整 ZIP，或從工作樹封裝：

~~~powershell
$version = (Get-Content -Raw skills/merge-reviewer/VERSION).Trim()
python scripts/package_release.py --tag ("v" + $version)
~~~

封裝以套件內的 `VERSION` 核對標籤。正式 ZIP 的 SHA-256 取自 CI 驗證的成品，同一來源的本機重建雜湊可隨壓縮器版本而異。

將套件內的 `merge-reviewer` 目錄安裝到 `$CODEX_HOME/skills`，未設定時使用 `~/.codex/skills`。GitlabWorkSpace 可以直接以工作台的 Repo、基礎分支與比較分支啟動。直接在 Codex 使用：

~~~text
$merge-reviewer 審查 OrderService 的 main 與 feature/payment
~~~

同名 Repo 使用完整路徑。本機分支用短名，遠端分支明寫 `origin/main`。跨 Repo 查證使用已宣告的工作區。[安裝、升級與執行方式](skills/merge-reviewer/references/usage.md)

## 審查與報告

- **範圍。** 單 Repo 檢查該 Repo 的差異及相關呼叫端。多 Repo 沿 API、事件、資料和套件契約查證受影響的消費端。[契約邊界](skills/merge-reviewer/references/contract-boundaries.md)
- **套件。** 按生效版本及平台檢查編譯、相依還原與執行。首批 step 透過獨立 Codex CLI 對已確認公開的版本執行 Web Search，另計模型用量。核對搜尋和官方原文事件後，將觸發條件對照固定呼叫端或 CI。搜尋失敗保留待確認。`--no-fetch` 使用本機證據。[套件查核](skills/merge-reviewer/references/dependency-review.md)
- **交付。** 報告存於選定 Repo 的 `review-reports/`，列出固定分支、優先程度、差異行、影響與缺口。用 request ID 續作或查詢發布結果。[操作指引](skills/merge-reviewer/references/session-workflow.md) · [報告格式](skills/merge-reviewer/references/report-style.md)

新請求使用 `review-agent/v6`。審查者要核對文字差異行，針對業務邏輯記錄同一輸入在兩版的結果。`status --summary` 可查問題數量、覆蓋、套件與跨 Repo 影響。需比較前次結果時，在 `start` 加 `--compare-with <已發布的 request ID>`。舊請求沿用擷取時的規則。[v0.29.1 版本說明](docs/releases/v0.29.1.md)

## 驗證

~~~powershell
python -m pip install -r requirements-dev.txt -r requirements-lint.txt
ruff check --config ruff.toml skills/merge-reviewer/scripts scripts
python -X utf8 -B -m unittest discover -s tests -v
python -X utf8 -B -m behave tests/features --tags="not @human-acceptance"
python -X utf8 -B scripts/test_release_ci.py -v
~~~

CI 在 Windows 的 Python 3.10 與 3.14 檢查證據、既有 CLI、覆蓋與報告契約。[模型與 Web Search 驗收](tests/review_quality_cases.md)以隔離夾具另行檢查實際審查結果。

## 獨立發版

1. 核對本庫的 `skills/merge-reviewer/VERSION`、版本說明與上方驗證結果。變更審查規則或搜尋流程時，按[驗收案例](tests/review_quality_cases.md)另外記錄模型與 Web Search 結果。
2. 同一提交通過 main 的兩個 Python 環境後才建立對應的 `vX.Y.Z`。tag 工作流程會檢查同提交的完整 CI 證據，七天內符合條件就沿用，否則重跑。發布後核對正式 ZIP 與 CI 留存的 SHA-256。
3. WorkflowKit 可自行決定何時更新。CI 以 `scripts/verified_tests.py` 執行完整單元測試，僅在指定案例確實通過時記錄 `review.own-impact/v1`。此項只覆蓋影響證據來源不符的檢查。

本機可在 Skill 內容已提交時執行 `python -X utf8 -B scripts/verified_tests.py --preview-dir "$env:TEMP/reviewer-proof"`，只跑上述案例。另加 `--preview-archive <正式 ZIP 路徑>` 會逐檔比對並記錄該 ZIP 的 SHA-256。預檢供開發時使用，24 小時內有效，CI 不採用。
