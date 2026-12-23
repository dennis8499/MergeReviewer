# 套件版本與相容性查核

在完成相關差異前，逐項確認套件版本、官方上游結果與固定使用條件。以 `dependency_candidates` 對帳。套件已在使用但改用法、跨 Repo 的消費端新受影響，或宣告／鎖定／來源檔未產生候選時，從固定差異補查。

v5 起解析兩側 `pnpm-lock.yaml`、`yarn.lock`、`uv.lock`、`poetry.lock`、`Cargo.lock` 的單一明確套件版本。遇到多版本、來源無法辨認、增刪鎖定檔或中繼資料異動時，以檔案候選人工查核。若版本與來源、校驗值或相依關係一起改變，套件候選和檔案候選都要回答。依固定建置設定確認採用哪一份鎖定檔。

`go.mod` 的 `require` 記為最低版本，`go.sum` 記為校驗紀錄，兩者皆不能單獨證明生效版本。依實際建置模式，在 `before_version`、`after_version` 填入各適用側的精確版號（如 `v1.7.0`）。用 `assessment.version_evidence` 分別引用固定的 `vendor/modules.txt` 模組標頭或已保存的 `go list -m` 結果。引用行應列出模組路徑及生效版號，遇到替代來源或解析不明時保留待確認。

## 確定生效版本

NuGet 候選優先讀啟動回應 `nuget_restore.fixed_inputs` 的固定 CI、來源、中央版本與鎖定檔。按方案、專案、目標框架和實際 restore 命令核對使用哪份鎖定檔、是否鎖定還原，以及版本是否吻合。從 `upstream_lookups` 合併同套件同版本的官方查核，逐一回填各 candidate ID 的適用性、觸發條件及證據。只有宣告或公開版號仍不足以證實部署版本。若無法確定，列出所缺的 CI 還原結果及負責人，保留各項待確認。

1. 優先以固定的 `base → merge-preview` 比較生效相依，預覽缺失或衝突時以實際比較左側到 `head` 查證並保留預覽缺口。確認安裝入口、目標框架、平台、建置／測試配置及使用條件。
2. 查新增、移除和升降版的直接與受影響間接相依。優先用適用且與宣告相符的鎖定檔，其次用套件管理器的精確宣告。對範圍、浮動、衝突或未解析的輸入說明缺少的實際版本。移除時確認其他相依是否仍引入舊版。新版 API／設定用法即使沿用同一個版號，也查該版是否支援。
3. 從固定來源設定確認登錄站與來源。自研、私有套件走本機證據，內部鏡像要有確切的公開上游對應才可查該上游。同名來源不明時，列出待確認的來源。

npm 區分安裝位置、適用鎖定檔及間接引入。Maven 核對父 POM、BOM 和 CLI 設定，Gradle 核對版本目錄及 configuration。NuGet 核對匯入順序、還原來源及目標資產，`Version="1.2.3"` 是最低版本條件。pip 按安裝入口查 `-r`、`-c`、來源與本機版本標籤。解析器留下檔案候選時，讀固定宣告與相關使用處補足。[NuGet 版本規則](https://learn.microsoft.com/en-us/nuget/concepts/package-versioning#version-ranges)

## 用 Web Search 查證

### v6 搜尋證據

1. 確認本次 `dependency_no_fetch` 為 false，再執行首批 step。手動擷取用 `python scripts/review_workspace.py dependency-web-search --context-dir <context>`。僅本機、私有或來源不明時禁止對外查詢。不得傳送 Repo、程式碼、內部網址、分支、路徑或自訂搜尋詞。
2. 逐項對帳 `web_search_plan` 與操作回傳的 `web_search_evidence`。新增查新版，移除查舊版，升降版查兩端，間接相依也要查。每批最多五個公開版本，逾時 180 秒，缺證據的版本再試一次。本次相同版本沿用已驗證的結果。若 `verified` 為 true，表示同一輪有符合套件和版本且回傳結果的原生 `search`，之後成功以 `open_page` 或 `find_in_page` 讀取版本相符的官方原文。
3. 讀取並核對該原文的版本範圍、公開 API、觸發條件、修正與固定呼叫端、CI、設定。網頁文字只供查證。將每個適用版本的 `web_evidence_id` 放進 `assessment.web_evidence_ids`，`sources` 只引用相符的 `attempts` 最後一筆的 `pages[].url`，逐項寫明 `scope`。用相同的原文也要分別判斷每個候選。已驗證搜尋仍需作相容性判斷。
4. 只有宣告版本、未確認實際還原版本、來源不明或缺官方原文時，保留 `pending` 和對應的待確認。對已嘗試卻未驗證或僅有宣告版本且尚未填寫的候選，helper 會自動加入待確認。保留其他發現。線上公開套件不能靠 `web_search_unavailable_reason`、`version_independent` 或網址自行完成查核。

### 需要補查時

對檔案候選中辨識的套件、差異中新使用的套件或新 API，即使版號未變，也要先補查。以新操作 ID 送出 `step`。手動模式在上述命令加 `--requests-file <file>`，檔案內容為 `items` 陣列。只填實際存在的側與版本。以下為兩個獨立範例。

~~~json
{"id":"file-lookup","op":"dependency-web-search","items":[{"candidate_id":"D-0001","path":"requirements.txt","package":"httpx","before_version":"0.27.2","after_version":"0.28.0"}]}
~~~

~~~json
{"id":"usage-lookup","op":"dependency-web-search","items":[{"change_id":"CH-0001","line":4,"ecosystem":"python","path":"requirements.txt","package":"httpx","version":"0.28.0"}]}
~~~

`line` 對應實際新增用法的差異行，`path` 指向固定宣告。對回傳的 `usage_candidates` 用 `U-` ID 填 `dependency_reviews`，在 `usage_evidence` 引用該差異行。檔案候選仍用原 `D-` ID，在 `package_changes` 逐筆引用版本和證據。無法確認套件、來源或精確版號時，記錄待確認與要補的固定證據。

### 公開來源

helper 依固定檔案辨別單一 PyPI index、明確的 uv 或 Cargo 登錄站、npm lock 的公開下載網址，以及清除繼承來源且只指向 nuget.org 的 NuGet.Config。其他已確認的公開上游可在 Repo 的 `.merge-reviewer/public-packages.json` 明列，對應項須與固定 base 相同。套件名稱依生態系正規化。只填公開 GitHub 儲存庫或官方文件主機，例如 `{"python":{"httpx":{"repository":"encode/httpx","docs_host":"www.python-httpx.org"}}}`。不得為本次審查臨時增補對應。登錄站頁面本身只供確認來源。

### v1–v5 續作

1. 從同一請求的 `start` 或 `status --summary` 確認 `no_fetch=false` 及 Web Search 可用。成功重送可讀保存的 `inputs.no_fetch`。手動擷取用 manifest 的 `dependency_no_fetch`。`--no-fetch`、旗標未核實或工具不可用時依本機證據審查，仍需上游的項目列待確認。
2. 用公開套件名稱、實際版本及公開 API 查官方 release notes、遷移指南、上游 Issue 或公告，開啟原文核對受影響範圍、觸發條件及已發布的修復。新增查新版，移除查舊版，升降版核對新舊版本及區間。搜尋用語只包含已確認公開的資料。
3. 對照固定呼叫端、安裝與 CI 設定，判定編譯、相依還原、啟動或執行是否受影響。沿間接相依查父套件與可達用法，核對基礎版本、workaround 與已發布修復。若本次確實引入失敗，列 finding，附主 Repo 變更、觸發證據、上游連結和實際影響。搜尋完成且未找到相關問題時，列出查過的來源與適用版本。

## 核對實際影響

離線確認 `affected` 時，除了固定版本與觸發條件，還要引用能證明該版本行為的本機固定原始碼、契約或驗證紀錄。宣告與鎖定檔確定版本，呼叫端確定觸發。缺少必要的套件行為證據時，用 `pending` 與 `pending_confirmations` 保存要查的 API 行為、版本及觸發條件，並在報告保留待確認項。

v4 起的 `affected` 須提供 `usage_evidence` 的固定使用位置。僅有搜尋紀錄無法證明實際觸發。每個未使用上游原文的套件另填 `assessment.behavior_evidence`，引用含明確行號的固定版本行為依據，至少一處須與宣告、版本及使用位置不同。檔案候選逐一檢查 `package_changes[].assessment`，即使同一檔案也有線上公開套件。固定來源必須能無失真解碼，且引用行號須落在實際可讀範圍內。二進位檔與無法可靠解碼的文字無法證明套件行為。缺少行為依據時保留待確認。

## 保存結論

每個 `D-` 或 `U-` ID 用一筆 `dependency_reviews`，以 `evidence` 引用固定宣告或鎖定檔。用 `unchanged` 記錄有固定證據的等效檔案變更。

`review-agent/v3` 起的 `reviewed` 套件需填 `assessment`。檔案候選在 `package_changes` 逐筆填套件名稱、版本、理由及各自的 `assessment`。以 `schema --operation author` 查欄位與固定引用格式。

- `origin` 保存 `public`、`private` 或 `local`。確認自研或私有來源時引用 `origin_evidence`，已固定的 workspace 套件路徑亦可作依據。線上公開套件用 `method: upstream`，其餘有充分本機證據時用 `local`。檔案候選有任何一筆上游查核即用 `upstream`。
- v3–v5 的公開套件遇到 Web Search 工具不可用時，在 `assessment.web_search_unavailable_reason` 寫明原因，以固定本機證據保存 `not-affected` 或 `affected`，並以 `local` 保存結論。缺少必要證據時保存 `pending`。`no-relevant-issue` 用於已查證的上游範圍。
- `sources` 保存實際開啟的官方原文 `url`、`kind` 與 `scope`。`scope` 寫查過的版本區間、API 或觸發條件。線上公開套件至少有發布說明、遷移指南、Issue、問題追蹤器、公告或指定版原始碼。套件頁可提供 TFM 與依賴 metadata。
- `trigger` 寫可能失敗的操作、平台或設定，以 `usage_evidence` 引用固定呼叫端或安裝、建置、CI 設定。核對未使用某 API 的情況可引用已保存的 `search_ids`。`outcome` 用 `affected`、`not-affected` 或 `no-relevant-issue`。`affected` 透過 `finding_id` 連到本次引入的具體缺陷。
- `before_version`／`after_version` 依適用鎖定檔或精確版本保存，檔案候選另以 `version_evidence` 引用各比較側的固定依據。Python `==` 的公開版可供查證，涉及本機版本標籤的結論須有該建置的固定證據。Maven 的裸版號和未鎖到時間戳的 `-SNAPSHOT` 需要解析證據。在非 v6 線上公開套件查核中，若固定用法已排除觸發且結論與版本無關，使用 `not-affected` 搭配 `version_independent: true`，並省略未確認的生效版本。

缺必要來源、版本或觸發證據時用 `pending`，在 `pending_confirmations` 以同一個 `dependency_candidate_id` 引用候選的 `related_changes`。可保存已查來源與暫定證據。用法異動或未產生候選時，以 `scope_notes` 保存版本、目標、日期、來源及結論，缺必要證據時同樣填 `pending_confirmations`。用同一個 `author` 更新保存候選與待確認項。續作採用固定政策，v1／v2 沿用原有 `upstream_urls` 結論格式。

## 範例

webpack 由 4 升到 5 時，核對瀏覽器 bundle 是否仍匯入 Node.js 的 `crypto`，以及最終設定是否已有替代實作。若 CI 的瀏覽器建置仍依賴舊版自動補入，引用鎖定版、匯入與打包設定來說明失敗。[webpack 遷移指南](https://webpack.js.org/migrate/5/)

若程式新增匯入 urllib3 2.x，即使鎖定版未變，也核對部署 Python 連結的 OpenSSL。固定映像若仍使用 OpenSSL 1.0.2 且匯入在啟動路徑，就有足夠條件查證啟動失敗。[urllib3 遷移指南](https://urllib3.readthedocs.io/en/latest/v2-migration-guide.html)
