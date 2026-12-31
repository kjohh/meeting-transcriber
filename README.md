# Meeting Transcriber

個人用的會議逐字稿工具。錄製你的麥克風 + 電腦播放的聲音（線上會議對方的聲音），用 Whisper AI 即時轉成逐字稿。線上、實體、混合會議都能用。

產品頁與下載：https://apps.kylehsia.com/meeting-transcriber/

支援兩種轉錄後端，可隨時切換：

| Backend | 模型 | 速度（10s 音訊） | 隱私 | 需要 |
|---|---|---|---|---|
| 🌐 Cloud (Groq) | `whisper-large-v3-turbo` | 0.5–1s | 音訊經 Groq server | 免費 Groq API key |
| 🔒 Local (whisper.cpp) | `large-v3-turbo-q8_0` / `breeze-q8` | 1–3s（Apple Silicon Mac） | 完全本機 | 內建基本模型，開箱即用；中文強化模型背景自動下載 |

Local 模式預設用通用 Whisper turbo 處理所有語言；當你在「開始錄音」下面把語言切成「中文」時，才會自動換用 **Breeze ASR 25**（聯發科繁中強化版），辨識中文 / 中英夾雜場景顯著優於通用 Whisper。

## 安裝（給使用者）

**直接下載**：[Meeting.Transcriber.dmg](https://downloads.kylehsia.com/meeting-transcriber/latest/Meeting.Transcriber.dmg)
(永遠指向最新版,不用換連結)

或先看 [Releases 頁面](https://github.com/kjohh/meeting-transcriber/releases/latest) 的版本說明。

下載後 → 打開 dmg → **把 App 拖到「應用程式」資料夾** → 雙擊。

⚠ **不要直接在 dmg 視窗裡打開**。macOS 對下載中的 .app 會啟動 App Translocation(放在唯讀隨機路徑跑),導致權限永遠卡住 — App 會跳一個視窗提醒你這個問題,但最好一開始就拖到應用程式資料夾避免麻煩。

App 已用 Developer ID 簽章並經 Apple 公證，第一次打開只會看到一般的「從網路下載，確定要打開？」確認，按「打開」即可。

**需求**：macOS 14.4 以上，**僅支援 Apple Silicon Mac**（M1 以後）。Intel Mac 無法執行。

第一次打開會帶你走 onboarding：
1. 解釋工具用途
2. 開啟「系統音訊錄製」與麥克風權限（含即時音量測試），不需要螢幕錄製權限
3. 選擇雲端 / 本機模式（雲端模式會請你填 Groq 金鑰並即時驗證；本機模式用內建模型馬上能錄，中文強化模型在背景下載，下載完下一場會議自動換上）
4. 完成 → 按 ● 開始錄音


> 💡 **建議戴耳機**。不戴耳機時，線上會議對方的聲音會從喇叭播出、又被你的麥克風收一次，造成回音與重複收音，辨識品質會下降。戴耳機可避免（工具沒有回音消除）。

## 開發 / 從原始碼 build

```bash
# 1. Python 套件（Homebrew Python 3.13）
/opt/homebrew/bin/python3.13 -m pip install --user --break-system-packages -r requirements.txt

# 2. 編譯 Swift 錄音 binary（Xcode Command Line Tools）
cd native && swift build -c release && cd ..

# 3. 本地開發跑 source mode
/opt/homebrew/bin/python3.13 app.py
# 或打包成 .app 用
./scripts/build-app.sh
# 產出在 dist/Meeting Transcriber.app
```

## 發佈

```bash
./scripts/release.sh v0.1.0            # upload notarized dmg to Cloudflare R2 + GitHub Releases
```

發佈用的 build 要帶 Developer ID 跟公證 profile，才會產出公證過的 dmg：

```bash
DEVELOPER_ID="Developer ID Application: HAO HSIANG HSIA (R7RB39B5XN)" NOTARY_PROFILE=mt-notary ./scripts/build-app.sh
```

`release.sh` 會先用 `spctl` 確認 dmg 已公證（沒過就中止），再把 dmg 傳到 Cloudflare R2（`downloads.kylehsia.com`，第一次要先 `npx wrangler login`），同時以固定檔名 `Meeting Transcriber.dmg` 用 `gh release create` 上傳一份到 GitHub 當備份。README 的「直接下載」指向 R2 的 `latest/`，因此永遠是最新版。從台灣下載 GitHub 只有約 0.1 MB/s，R2 約 8 MB/s。

**App 內更新（Sparkle）**：發版那台電腦第一次要先跑一次 `./scripts/sparkle-keys.sh`，建立更新用的簽章金鑰（私鑰留在那台的鑰匙圈，記得另外備份），並把產生的 `sparkle_public_key.txt` commit 進 repo。之後每次 `release.sh` 會用私鑰簽 dmg、產生 `appcast.xml` 一起上傳；已安裝的 App 每天檢查一次，有新版會跳出視窗，按「安裝更新」就會自動下載、驗證、替換並重新開啟。

## 主要功能

- **會議清單**：每次錄音或匯入都是一場會議，自動存檔，可以搜尋、改名、刪除（移到垃圾桶）
- **保留錄音**：點一句就從那裡播放，也可以整場重新轉錄。可以改成只留 30 天或不保留
- **分得出誰說的**：線上會議每一句標上「我」或「對方」。同一邊的不同人分不出來
- **錄音時不佔畫面**：主視窗收起，改在瀏海顯示時間，也可以換成只有時間或字幕
- **三種語言模式**：`自動`（預設，Whisper 逐段自動偵測，純英文 / 純中文 / 混合都不用先設定）/ `強制中文`（force `language="zh"` + bilingual prompt 範例 prime decoder + 本機換 Breeze ASR，適合中文 / 中英夾雜會議）/ `強制英文`
- **Silence-aware chunking**：句子不會被死板的計時器切兩半。25 秒上限或 1.5 秒靜音偵測才切片
- **Repetition trim**：Whisper 經典的「同句重複 N 次」hallucination 自動截斷為最多 2 次
- **自訂詞彙表**：UI 內編輯 → `.vocab.local`（gitignored）→ 每次 chunk 即時讀取，prime Whisper 認識專有名詞 / 品牌 / 縮寫 / 人名
- **Backend 切換**：UI dropdown 一鍵切雲端 / 本機，敏感會議走本地
- **金鑰即時驗證**：填寫 Groq 金鑰時直接打 API 測試，無效不存；金鑰存在 macOS 鑰匙圈，不寫進設定檔
- **模型 cache 共用 lazy-take-notes**：本機若已裝過 [lazy-take-notes](https://github.com/CJHwong/lazy-take-notes)，模型不會重複下載
- **匯出給 AI 整理**：App 本身不做摘要。匯出時可以附上會議資訊（名稱、時間、詞彙、行事曆上的名稱和受邀的人）和「給 AI 的整理說明」，貼給 Claude 就能寫出摘要、決定和待辦
- **原生 Save 對話框**：透過 pywebview JS API bridge 呼叫 macOS save panel
- **權限自動偵測**：onboarding 內 polling 系統音訊權限（helper `--preflight`）+ `AVCaptureDevice.authorizationStatus`，授權完成瞬間顯示綠 ✓

## 錄音中的操作

- **待機**：「開始錄音」或「匯入」。每一場都自動存進會議清單，不用另外存檔。
- **錄音中**：可以暫停、繼續、結束。轉錄方式會鎖住，結束後才能換；語言在本機模式也會鎖住，雲端模式可以換；詞彙隨時能加，下一句就生效；翻譯可以隨時開關。
- **結束後**：剩下的幾句在背景轉完，這時就可以開始下一場。

## 技術細節

- **系統音擷取**：Swift binary 用 Core Audio process tap (macOS 14.4+)，權限是「僅系統音訊錄製」，不需要 BlackHole 等虛擬音訊裝置
- **行事曆**（選用）：按「開啟」才會要求權限。開啟後每次錄音自動帶入行事曆上的會議名稱，並記下排定時間和受邀的人，存在這台 Mac 的會議檔案裡；設定頁可以關掉。只讀取，只帶入會議名稱、時間和人名，不含 email、備註、地點和連結
- **前端即時更新**：Server-Sent Events (`/events`)
- **設定儲存**：
  - Source mode：`./.config.json` + `./.vocab.local`（gitignored）
  - Bundle mode：`~/Library/Application Support/Meeting Transcriber/`
- **本地模型 cache**：`~/Library/Application Support/pywhispercpp/models/`（與 lazy-take-notes 共用）
- **簽章**：`scripts/sign-and-package.sh` 由內而外簽章 + hardened runtime。設 `DEVELOPER_ID`（+ `NOTARY_PROFILE`）會公證並產出 .dmg；沒設時是 ad-hoc 開發版（要清舊授權加 `RESET_TCC=1`）

## 未來計畫

詳細待辦見 [TODO.md](TODO.md)。

## 致謝

本工具的核心引擎 — **silence-aware chunker、HF Hub model resolver、Whisper + Breeze ASR 整合** — 借鑒自同事 [@CJHwong](https://github.com/CJHwong) 的 [lazy-take-notes](https://github.com/CJHwong/lazy-take-notes)。lazy-take-notes 是一個極優秀的 terminal-based 會議轉錄工具,本專案算是基於它的概念延伸出一個有 UI、有 onboarding、能打包成 .app 給非技術朋友安裝的版本。模型 cache 路徑刻意與 lazy-take-notes 共用,如果兩個工具都裝,模型不會重複下載。
