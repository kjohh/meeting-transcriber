# TODO

工具：個人會議轉錄。輕量 task list，不用 Jira / Issues。動了什麼勾掉 / 改狀態即可。

狀態：`TODO`（要做）/ `WIP`（進行中）/ `Done` / `Maybe`（再考慮）

## 0.2.1 還沒用真的環境試過

| 類型 | 描述 | 狀態 |
| --- | --- | --- |
| 驗證 | 戴真的藍牙耳機（AirPods）開會，對方的聲音不會中斷 | TODO |
| 驗證 | 用真的行事曆帶入會議名稱、匯出「會議資訊」（目前只用假的 EventKit 測過） | TODO |
| 驗證 | 錄音中拿下或關掉 AirPods，換一支麥克風接手（目前只用假的裝置測過） | TODO |
| 驗證 | 只從右聲道出來的聲音也錄得到、錄得完整（目前只離線測過轉換） | TODO |
| 驗證 | 還在轉最後幾段時按 ⌘Q，會先問再結束 | TODO |
| 驗證 | 吸進瀏海的動畫順不順（外接螢幕、全螢幕、沒有瀏海也看一下） | TODO |

## 下一階段（自己主導）

| 類型 | 描述 | 狀態 |
| --- | --- | --- |
| Rebrand | 換 fancy 一點的產品名稱(目前還叫 Meeting Transcriber) | TODO |

## 等使用者回饋

| 類型 | 描述 | 狀態 |
| --- | --- | --- |
| Bug / 優化 | 等實際給朋友試之後再回收回饋,排優先序 | — |

## 產品功能（跟「給誰用」無關,純功能擴充)

| 類型 | 描述 | 狀態 |
| --- | --- | --- |
| Feature | LLM summary / action items 整理(可走 Ollama 本地或 Groq) | Maybe |
| Feature | Speaker diarization(多人會議區分發言者) | Maybe |
| Feature | 匯出 docx(.txt 和 .md 已經有) | Maybe |
| Feature | Chunk 參數做成 UI 設定(CHUNK_DURATION / PAUSE_DURATION) | Maybe |

## 已知 bug / 觀察

| 類型 | 描述 | 狀態 |
| --- | --- | --- |

(暫無)

## Done

### 0.2.1
- 改字不會寫到別句，打字途中就存
- 電腦聲音左右聲道都錄；擷取中斷後兩路仍然對齊
- 麥克風裝置不見時自動換一支
- 磁碟滿、斷電、太早結束 App 都不會掉逐字稿，有問題會一直提示
- 錄音一開始就用行事曆命名
- 開始錄音時視窗吸進瀏海
- 會議清單可以按右鍵、選多場一起刪
- 錄完可以馬上「不要這場」

### 0.2.0
- 整體 UI 重新設計、新 icon、六種配色、中英介面
- 會議清單、保留錄音、重新轉錄、標示「我／對方」
- 錄音時改用瀏海、只有時間或字幕
- 匯出可附會議資訊、行事曆、給 AI 的整理說明

### 原本的 UX 待辦
- 錄音中關視窗會先確認(0.1.13)
- 鎖住的設定會說明原因(「錄音中不能改，結束後再換」)
- 不再需要:New 的確認、Save / New 的視覺輕重(每場自動存，沒有 New 了)、模型下載視窗(改成背景下載)、macOS 月度授權提醒(0.1.13 起不用螢幕錄製權限)
- Developer ID 簽章 + 公證(0.1.13)

### 安裝 / 打包
- py2app 打包成 self-contained .app(139MB,不含模型)
- `scripts/build-app.sh` 一鍵 build + deep codesign + TCC reset + onboarding flag reset
- `scripts/build-icon.sh` 從 PNG 生 .icns
- `scripts/release.sh` gh release create 上傳 GitHub Releases(原本 ditto-zip,改為上傳 Developer ID 簽章 + 公證過的 dmg)
- App icon(placeholder,之後 rebrand 換)
- 修 sounddevice libportaudio.dylib 在 zip 內 dlopen 失敗的問題(`packages` 加 sounddevice)

### Onboarding
- 4-step first-launch onboarding modal(自動跳 + 用 Settings「重新看引導」可手動觸發)
- Step 2 螢幕錄製 + 麥克風授權都在同一頁
- 一鍵授權按鈕(spawn coreaudio_tap 觸發 macOS 對話框)
- 「打開系統設定」捷徑(x-apple.systempreferences URL scheme)
- 即時 polling 偵測授權狀態(CGPreflight + AVFoundation,不觸發 prompt)
- 麥克風授權後 live 波形預覽
- Step 3 雲端 inline key input + 即時驗證 + 已存的 key 自動 pre-fill

### Settings 介面
- ⚙ 齒輪 icon 入口
- API Key section(填寫 + 即時驗證)
- 本機模型 section(下載 + 進度)
- 說明 section(重新看引導)

### 核心功能
- Local backend 透過 pywhispercpp,自動從 HF Hub 下載模型
- 模型 cache 與 lazy-take-notes 共用路徑
- 強制中文模式使用 Breeze ASR 25（預設「自動」模式用通用 Whisper turbo）
- Silence-aware chunker(取代死板 10s 切片)
- Repetition trim + loop detection(解 Whisper hallucination)
- Voice activity ratio gate
- Prompt chain(跨 chunk 上下文連續)
- 自訂詞彙表 UI(Vocab modal + `.vocab.local`)
- Native macOS save dialog(pywebview JS API bridge)
- 系統音失敗警告 banner(僅 mic recording 時提醒)
- 雲端模式無 key 時即時警告 banner

### UI / UX
- 全 UI 台灣繁中
- 工具列簡化:Pause/Stop 合併成單一錄音 toggle + New session
- 鎖定 selector(錄音中不可改 lang/backend)
- 小型 RAF-driven 音訊波形
- AA 對比度連結色(--link variable)
- (i) tooltip 自製(WKWebView title= 不可靠)
- /pause 進入時 flush 避免漏字
- /stop 等 chunk worker join 完成,New 不再 race 殘留文字
