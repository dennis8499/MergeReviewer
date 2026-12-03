# 套件版本與相容性查核

在完成相關差異前，逐項確認套件版本、官方上游結果與固定使用條件。以 `dependency_candidates` 對帳。套件已在使用但改用法、跨 Repo 的消費端新受影響，或宣告／鎖定／來源檔未產生候選時，從固定差異補查，例如 Cargo 或 Go 的鎖定版本。

## 確定生效版本

1. 優先以固定的 `base → merge-preview` 比較生效相依，預覽缺失或衝突時以實際比較左側到 `head` 查證並保留預覽缺口。確認安裝入口、目標框架、平台、建置／測試配置及使用條件。
2. 查新增、移除和升降版的直接與受影響間接相依。優先用適用且與宣告相符的鎖定檔，其次用套件管理器的精確宣告。對範圍、浮動、衝突或未解析的輸入說明缺少的實際版本。移除時確認其他相依是否仍引入舊版。新版 API／設定用法即使沿用同一個版號，也查該版是否支援。
3. 從固定來源設定確認登錄站與來源。自研、私有套件走本機證據，內部鏡像要有確切的公開上游對應才可查該上游。同名來源不明時，列出待確認的來源。

npm 區分安裝位置、適用鎖定檔及間接引入。Maven 核對父 POM、BOM 和 CLI 設定，Gradle 核對版本目錄及 configuration。NuGet 核對匯入順序、還原來源及目標資產，`Version="1.2.3"` 是最低版本條件。pip 按安裝入口查 `-r`、`-c`、來源與本機版本標籤。解析器留下檔案候選時，讀固定宣告與相關使用處補足。[NuGet 版本規則](https://learn.microsoft.com/en-us/nuget/concepts/package-versioning#version-ranges)

## 用 Web Search 查證

1. 從同一請求的 `start` 或 `status --summary` 確認 `no_fetch=false` 及 Web Search 可用。成功重送可讀保存的 `inputs.no_fetch`。手動擷取用 manifest 的 `dependency_no_fetch`。`--no-fetch`、旗標未核實或工具不可用時依本機證據審查，仍需上游的項目列待確認。
2. 用公開套件名稱、實際版本及公開 API 查官方 release notes、遷移指南、上游 Issue 或公告，開啟原文核對受影響範圍、觸發條件及已發布的修復。新增查新版，移除查舊版，升降版核對新舊版本及區間。搜尋用語只包含已確認公開的資料。
3. 對照固定呼叫端、安裝與 CI 設定，判定編譯、相依還原、啟動或執行是否受影響。沿間接相依查父套件與可達用法，核對基礎版本、workaround 與已發布修復。若本次確實引入失敗，列 finding，附主 Repo 變更、觸發證據、上游連結和實際影響。搜尋完成且未找到相關問題時，列出查過的來源與適用版本。

## 保存結論

- 候選每個 `D-` ID 各一筆 `dependency_reviews`，證據須對應候選的路徑與來源。`reviewed` 填理由、證據和方法。官方查證填 `method: upstream` 與 `upstream_urls`，本機查核用 `local`。已查證的檔案候選透過 `package_changes` 列名稱、版本和結論。`unchanged` 用於有固定證據的等效檔案變更。若填固定版本須一致，若填範圍結果須落在實際宣告內。
- 待確認的候選用 `pending`，在 `pending_confirmations` 用同一 `dependency_candidate_id` 並引用候選的 `related_changes`。用法異動或未產生候選的項目，以 `scope_notes` 保存套件版本、目標、日期、來源和結論；缺必要證據時同樣填 `pending_confirmations`，`related_changes` 引用主 Repo 觸發異動，消費端的固定行另作證據。
- 用 `author` 保存結論、待確認與 checkpoint。續作時更新原候選並移除已解決的待確認項，沿用[草稿操作](authoring.md)的版本對帳。`check` 與 `finish` 使用已保存的查核結果。

## 範例

webpack 由 4 升到 5 時，核對瀏覽器 bundle 是否仍匯入 Node.js 的 `crypto`，以及最終設定是否已有替代實作。若 CI 的瀏覽器建置仍依賴舊版自動補入，引用鎖定版、匯入與打包設定來說明失敗。[webpack 遷移指南](https://webpack.js.org/migrate/5/)

若程式新增匯入 urllib3 2.x，即使鎖定版未變，也核對部署 Python 連結的 OpenSSL。固定映像若仍使用 OpenSSL 1.0.2 且匯入在啟動路徑，就有足夠條件查證啟動失敗。[urllib3 遷移指南](https://urllib3.readthedocs.io/en/latest/v2-migration-guide.html)
