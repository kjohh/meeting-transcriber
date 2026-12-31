# Claude Guidelines — Meeting Transcriber

個人用會議逐字稿工具。使用者介紹 / 安裝在 `README.md`。本檔聚焦 AI 進入此 repo 該知道的架構決策、設計理由、踩過的坑。

## ⚠️ 發佈規則（Kyle 2026-06-23 lock，絕不違反）

**沒有 Kyle 當下明確說「發佈 / 發版 / release / 發 vX.Y.Z」,絕對不要跑 `scripts/release.sh` 或 `gh release create`。** 發到 GitHub Releases = 使用者會下載的對外動作,一律等他明說。

- 修 bug / 做功能 / `build-app.sh` build 進 `dist/` 給他本機測 → 可以做。
- commit / push 到 branch → 修正流程的一部分可做,但別過度。
- **不開 PR**：改完確定做好（build／測過）就直接 push 到 `main`（Kyle 2026-10-14）。
- **release(發新版本)→ 一定等 Kyle 當下明確指令,不要「修好順手發版」。**

（2026-06-23 因連續自作主張發 v0.1.9 / v0.1.10 被糾正。Kyle 只在 v0.1.8 說過「推上去發布」,後面兩版我擅自發了。）

## 檔案佈局

```
app.py                                     ← Flask + pywebview entry，錄音、轉錄、HTTP API
meetings.py                                ← 會議庫：每場一個資料夾（meeting.json、versions/），舊草稿搬移
meeting_audio.py                           ← 會議錄音：邊錄邊寫 WAV、轉 m4a、當機復原、保留期限
calendar_events.py                         ← 讀 macOS 行事曆：挑出跟錄音重疊最多的那一筆（EventKit，用到才載入）
speakers.py                                ← 誰在講話：麥克風 vs 系統音、回音判斷、把文字切給講者
mainwindow.py                              ← 主視窗的上緣：拿掉標題列、紅綠燈位置、拖動視窗
strip.py                                   ← 開會時浮在畫面上的那一條，或貼在瀏海上：原生視窗（NSPanel + WKWebView）
swallow.py                                 ← 開始錄音時主視窗被吸進瀏海（或那一條）：全螢幕的透明視窗，播完就關
static/index.html、app.css、app.js         ← 主視窗
static/strip.html                          ← 那一條的頁面
static/swallow.html                        ← 吸進去的動畫（WebGL），整頁內嵌載入，不經過伺服器
static/aurora.js                           ← 兩個視窗共用：配色、WebGL 漸層與聲波
static/text.js                             ← 介面上所有的字，中英各一套；伺服器回的中文訊息也在這裡對照英文
setup.py                                   ← py2app 打包設定
requirements.txt                           ← Python deps
native/Sources/coreaudio_tap/main.swift    ← Core Audio process tap 系統音擷取（+ --preflight / --request 權限查詢）
native/Sources/coreaudio_tap/Clock.swift、Convert.swift
                                           ← 不碰裝置、可以離線測的部分：時鐘怎麼選、轉成 16 kHz 單聲道
native/.build/release/coreaudio_tap        ← 編譯後的 binary（不進 git，但 py2app 會 bundle 進 .app）
scripts/build-app.sh                       ← 完整 build：icon → 內建模型（checksum）→ Swift → py2app → sign-and-package
scripts/sign-and-package.sh                ← 由內而外簽章 + hardened runtime；DEVELOPER_ID 時公證 + dmg
entitlements.plist / entitlements-dev.plist ← release 最小集（麥克風、行事曆）/ ad-hoc 開發版多 disable-library-validation
THIRD_PARTY_NOTICES.md                     ← 第三方授權（App 內「設定 → 關於」顯示）
tests/test_pure.py                         ← 純函式 unittest：python3.13 -m unittest discover -s tests
tests/test_live.py                         ← 停止時轉錄還沒跟上、聲波數值、介面設定、匯出
tests/test_meetings.py / test_recording.py / test_speakers.py / test_files.py
                                           ← 會議庫、錄音到存檔、講者標示、上傳與重新轉錄（_app.py 是共用工具）
tests/test_calendar.py                     ← 用行事曆命名會議、匯出的行事曆資訊與整理說明（用假的 EventKit，不碰真的行事曆）
tests/test_capture.py                      ← 電腦聲音的 capture 斷掉、卡住、重連、一直斷時的警告、停止時不留 helper（用假的 helper）
tests/test_mic.py                          ← 錄音中麥克風裝置不見、換一個接手、補靜音（用假的 PortAudio）
tests/test_tap.py                          ← 編譯 helper 裡不碰裝置的部分來跑（fixtures/tap_check.swift）
tests/test_store.py                        ← 不能掉資料的情況：磁碟滿、斷電後壞掉的檔案、開了第二份 App、還在忙就結束
tests/test_page.py（_page.py 是共用工具）  ← 真的頁面接真的伺服器，用一個從不顯示的視窗裡的 WKWebView 跑
tests/test_strip.py                        ← 那一條放開時會不會吸到瀏海
tests/test_swallow.py                      ← 吸進去的動畫每一刻的位置、原生視窗的先後、失敗時改成淡出（視窗是真的，但什麼都看不到）
tests/test_speech.py                       ← 語音偵測、斷句、時間戳、本機解碼參數（用 fixtures/jfk.wav）
build-cache/ggml-small-q5_1.bin            ← 內建基本模型（build 腳本下載 + SHA256 驗證，gitignored）
scripts/build-icon.sh                      ← 1024×1024 PNG → icon.icns (用 sips + iconutil)
scripts/release.sh                         ← 檢查 dmg 已公證 → 傳到 R2（下載用）→ gh release create（備份 + appcast）
assets/icon.png、icon.svg                  ← 1024×1024 來源圖與向量原稿。本體 824，四周留給陰影（macOS 的規格）；平面、單色底
assets/ggml-silero-v6.2.0.bin              ← 語音偵測模型（Silero VAD，0.9 MB，MIT，直接進 git）
~/Library/Logs/Meeting Transcriber/        ← app.log（rotating）+ whisper.log
meetings/<id>/                             ← 會議庫（同 .config.json 的目錄規則，source mode 已 gitignore）
.lock                                      ← 一次只有一份 App 能用這個資料夾（flock，見「會議庫」），內容是那一份的 pid
.draft.json                                ← 0.1.16 以前的自動存檔，啟動時搬進會議庫後刪除
.config.json                               ← backend + onboarding flag 等設定（Groq 金鑰在鑰匙圈，不在這裡）（git-ignored，source mode 在 project root；bundle mode 在 ~/Library/Application Support/Meeting Transcriber/）
.vocab.local                               ← 自訂詞彙（git-ignored，同上規則）
.vocab.local.example                       ← 詞彙範本
dist/Meeting Transcriber.app               ← py2app 產出（git-ignored）
icon.icns                                  ← build-icon.sh 產出（git-ignored）
```

## 架構速覽

```
sounddevice (mic) ─┐
                   ├──→ _mic_buf / _sys_buf ──→ silence-aware chunker ──→ _transcribe()
coreaudio_tap ─────┘                                                          │
(system audio)                                                                ├─→ _transcribe_cloud (Groq)
                                                                              └─→ _transcribe_local (pywhispercpp)
                                                                                            │
                                                            transcript line ←── trim repetition + dedup
                                                                              │
                                                                       _append_line → SSE → frontend
```

## 關鍵設計決策

### 介面

- **兩個視窗**：主視窗（pywebview）和開會時的那一條（`strip.py`）。兩邊各自連 `/events`，狀態以伺服器為準，互相不直接講話。
- **兩個視窗只出現一個**：開始錄音時主視窗被吸進瀏海（見下一條），再用 `NSApp.hide_` 收起（跟 ⌘H 一樣，焦點回到會議，Dock 和 ⌘Tab 叫得回來），那一條設 `canHide = False` 所以留著。規則只有一條：錄音中而且主視窗不在，才顯示那一條（`app.py` 的 `_which_window()`）。例外：沒有系統音權限時主視窗不收，因為警示和「打開系統設定」在上面。錄音期間持有 `NSProcessInfo` activity，免得收起的 App 被 App Nap 拖慢。
- **吸進瀏海**（`swallow.py`、`swallow.html`）：macOS 不能扭曲別的視窗，所以是拿主視窗的截圖，在一個全螢幕、透明、點得穿的視窗裡播，同時把主視窗變透明。
  - 截圖要約 0.1 秒，所以 `/start` 一開始就先準備（`_on_starting`），錄音跑起來才播。錄音不等它。超過 1 秒的截圖會重拍。
  - 順序：`shown`（截圖蓋住了，主視窗才變透明）→ `inside`（播到 62%，App 收起，那一條出現）→ `done`。時間點由頁面回報，不要用計時器：背景的 App 計時器會慢 0.15 秒。
  - 任何一步不行就照舊淡出：0.4 秒內沒準備好、沒有 WebGL、螢幕睡著、系統設定減少動態效果。
  - **macOS 呼叫的函式裡，例外跑出去會讓整個 App 結束，錄音也沒了**，所以都要經過 `_safe`（`mainwindow.py` 也有一個）。連要去哪裡都問不到時（例如沒有螢幕）也是淡出。
  - 播到一半錄音就停了，要呼叫 `mainwindow.stay()`：主視窗這時可能已經透明，而那一條不會出現，不叫回來就兩個都看不到。
  - 目的地是瀏海時尾端變黑，是浮動的那一條時變淡。不在同一個螢幕就吸向那一邊的邊緣。
- **會議清單**：右鍵選單、⌘ 加選、Shift 選一段（`pick()`），正在看的那一場算第一個，App 自己換過去的也算（`load()` 會設 `S.anchor`）。清單上看不到的不能留在選取裡，不然會刪到使用者沒看到的。有選取時 Delete 鍵和左下角都是刪除，會問一次。正在錄音或轉錄的不能刪，會留著並說明。刪掉正在看的那場後，跳到最近一場沒有要刪的（`going`）。
- **不要這場**：錄音中不放刪除按鈕（容易誤按，那一條也放不下）。結束後會議上方有一分鐘的「不要這場」，不用等轉完，也不再問，刪掉的在垃圾桶。伺服器對收尾中的會議只開放 `DELETE`：還沒轉的段落直接跳過，正在轉的那段轉完就丟，靠 `_library.exists()` 判斷，不另外記狀態。
- **沒有標題列**（`mainwindow.py`）：pywebview 會把標題列塗成灰色，而頁面延伸到頂之後，那一塊的點擊全被 WKWebView 收走，macOS 不會開始拖動。所以灰色要自己清掉，拖動由頁面判斷（`app.js` 的 `empty()`：空白處按住移動 3px 以上）再交給 `performWindowDragWithEvent_`。空的 NSToolbar 只是為了把紅綠燈往內移，全螢幕時要藏起來。新增的可點元件如果不是 button、input 這類，要加進 `empty()` 的排除清單。
- **那一條為什麼不用 pywebview 開**：它要蓋在全螢幕的會議上、點它不能把 App 叫到前面、沒畫東西的地方要讓點擊穿過去。非作用中 App 的 WKWebView 收不到 hover，所以由原生 timer 比對滑鼠位置，再呼叫頁面的 `hover()` 和 `point()`；按鈕的滑過樣式寫在 `.over`，寫 `:hover` 不會生效。頁面用 `{kind: 'area'}` 回報哪一塊算是那一條。
- **三種顯示方式**（`strip.html` 的 `style` 是使用者最後用的，`now` 是這個螢幕上實際的樣子）：`notch` 貼瀏海（預設）、`time` 只有時間、`caption` 字幕。改了就 `POST /strip` 存起來，下次一樣；設定頁改的走 SSE `strip` 過來。沒有瀏海的螢幕，`notch` 會變成 `time`，但設定不動，接回來就恢復。三種共用一個視窗：頁面送 `{kind: 'place', notch}`，`strip.py` 才搬視窗；`#one` 和 `#log` 也是搬過去共用，不要做兩份。
- **瀏海**：視窗上緣貼齊螢幕上緣、中線對瀏海中線，尺寸由 `NSScreen` 的 `safeAreaInsets` 和 `auxiliaryTop*Area` 算。`shape()` 自己算寬高，因為要同時告訴 `strip.py` 哪裡算滑到。拖到離上緣 56px 內吸上去、從瀏海往下拉 60px 拿下來，都不用放開滑鼠；字幕下緣可以拉，1 到 5 行。拖曳、拉高的滑鼠位置都由原生 timer 給，不要改用頁面的 pointermove。子元素設了 `visibility: visible` 會蓋過外層的 hidden，所以裡面的規則都要帶 `.notch`。
- **展開對話**：那一條往上長高約 4 行、可以往回捲，沒有外框，用同一片霧（shader 的 `up`）。視窗固定 880×320，那一列的中線永遠離底邊 110px（`strip.py` 的 `BASE` 和 `strip.html` 的 `BASE` 要一致）。靠近螢幕上緣時展開會先往下讓位，收起再回去。
- **聲波**：`_bands` 每 100ms 算三個頻段（0 到 1），走 SSE `level`。播放錄音時的波是照文字時間模擬的，不是分析音檔。
- **漸層**：一個 fragment shader。背景每秒約 12 格、視窗不在前面就停；那一條只在顯示時畫。淡色用高斯往外散，不要加 blur 或遮罩（會切出直邊）；沒聲音時波要淡掉，不要壓成一條線。
- **一直成立才顯示的提示**：伺服器呼叫 `_notice(key, on)`，兩個視窗都會顯示，之後才連上的頁面從 `init` 的 `notices` 拿到。key 的說明在 `app.py`，字在 `text.js`，對照表在 `app.js` 和 `strip.html` 的 `NOTES`。`_set_status` 只送 `status` 事件，新介面沒有顯示它，所以會影響資料的事不能只靠它。
- **頁面的內容以伺服器為準，但不打斷使用者**：
  - `open()` 是使用者自己要去看某一場；App 自己換的一律用 `load()`，同一場內容變了用 `renew()`。後兩個不會把人從設定頁拉走，也不會重畫正在改的那一句（`stale` 記著，離開那一句才畫）。
  - 每一句帶著 `index`。跟頁面上的下一個位置不同就重抓，不能直接接在後面，否則之後的修改會寫到別句。
  - 視窗收起時動畫不會前進也不會結束，要等動畫就用 `anim()` 回的 `finished`，它最多等到動畫該結束的時間。
- **改字**：打字停 0.25 秒就存（按下 ⌘ 馬上存），所以結束 App 不會掉字。`PATCH` 帶著 `was`（那一句原本的 `text`、`tr`、`start`），對不上伺服器就回 409 而且不寫；頁面把使用者打的字留在提示列，可以複製。沒帶 `was` 的呼叫照舊直接寫入，由呼叫的人自己確定 index 是對的。標題打到一半存過（`retitled`），離開時就算改回原樣也要再存一次；沒存過就不能存，會蓋掉行事曆剛換上的名稱。`renew()` 要等存檔做完才去抓，不然頁面會退回舊的那一句，下一次修改就對不上。
- **文字**都在 `static/text.js`，加字要兩種語言一起加（測試會比對）。不寫死在 HTML 或 JS。選單列與系統對話框的字在 `app.py`（`UI_LOCALIZATION*`、`MENU_EN`）。
- 所有互動都要有過場；`prefers-reduced-motion` 時關掉。文字對比至少 4.5:1，六組配色都要過。

### UI 為什麼是 Flask + pywebview，而非 tkinter

macOS 系統 Python 的 Tk (8.5) 在 dark mode 下渲染全黑，故走 Flask + pywebview。Flask 在 daemon thread 啟動，pywebview 用 WKWebView 打開 `http://localhost:<隨機 port>/?t=<token>`，視窗關閉 = process 結束。pywebview 也提供 JS API bridge 讓前端能呼叫 native macOS API（權限查詢與請求 / 打開系統設定 / 存檔對話框 / 顯示記錄檔）。

### Source mode vs bundle mode 的路徑分流

`_is_frozen_bundle()` 判斷是否在 py2app bundle 內跑（`sys.frozen` 或 `RESOURCEPATH` env）。
- `_resource_dir()` → bundle: `Contents/Resources/`，source: project root。用來找 Swift binary 跟 static/。
- `_user_data_dir()` → bundle: `~/Library/Application Support/Meeting Transcriber/`，source: project root。用來寫 config / vocab（bundle 內部 read-only）。

### 系統音：Core Audio process tap（macOS 14.4+）

原本用 ScreenCaptureKit，要「螢幕錄製」權限、macOS 15 起每月重問。改成 `CATapDescription` + private aggregate device，權限是「僅系統音訊錄製」（`NSAudioCaptureUsageDescription`），不讀畫面。Swift binary 把 float32 PCM 16kHz mono 從 stdout 噴出，stderr 協定 `READY` / `ERROR:` / `NOTE:`（寫進 app.log）/ `DROP:`（錄到一半斷掉，helper 自己重建）/ `SILENT <秒數>`（有程式在放音，錄到的卻全是零，每 30 秒一次）。tap 是立體聲，轉單聲道要 `downmix = true`，不然只剩左聲道。

**aggregate device 的時鐘不能綁正在用的耳機。** AirPods 同時當麥克風和輸出時，綁在它上面的擷取約 2 秒就斷，重開又斷：2026-12 有一場 57 分鐘的會議斷了 814 次，對方的聲音少一半（最可能是每次開始擷取都讓系統重新發布耳機裝置，這點是推論，沒有直接看到）。所以時鐘固定用內建喇叭（tap 錄的是所有程式的輸出，跟時鐘是誰無關），輸出裝置怎麼換都不用重開。有程式在放音卻錄到全零時，helper 依序換 `tap-only`、`output`（預設輸出裝置）；錄到過聲音的時鐘就固定用，「錄到過」只算在那個時鐘上。**`output` 是藍牙時，不會因為全零而輪到它**：提早進會議、大家還沒講話時也是全零，第一句話剛好落在那段就會固定在耳機上。只有另外兩個都建不起來或完全沒有 callback 時才用。3 秒沒有 callback 或取樣率變了就在程序內重建（從頭到尾沒有 callback 的時鐘直接換下一個），空窗補靜音，跟麥克風對齊。取樣率要讀 aggregate 的，不能只信 `kAudioTapPropertyFormat`。app.log 會寫用了哪個時鐘、實際取樣率、有聲音的比例、輸出入裝置的變化（只寫類型和編號，不寫名稱和 UID）。

只有綁 `output` 時，輸出裝置換掉 helper 才會以 exit 2 結束，由 `_sys_capture_supervisor` 重新 spawn。每次重啟對方的話會少約 1 秒，所以已經開始過的 capture 斷掉時立刻重 spawn，並把跑了多久、exit code、stderr 寫進 app.log（`system audio: capture ended after …`）。30 秒內斷 3 次就廣播 `sys_audio {ok: false, why: "unstable"}`，視窗和字幕條會說「電腦的聲音一直中斷」：聲音缺一半時 Whisper 會編出不相干的句子，看起來像模型很差，實際上是沒錄到。連續 15 秒沒斷才解除。helper 在程序內重建（`DROP:`）也算一次。

helper 自己重建後，會把中斷的時間整段補成零送出來。中斷期間 chunk worker 照樣依麥克風的長度往前切，所以切掉但對方那路還沒到的長度記在 `_sys_owed`，之後收到的先扣掉，否則同一段時間算兩次，之後的時間都會偏晚。**只有超過 0.3 秒沒收到資料才算中斷**：兩個裝置的時鐘本來就會慢慢拉開，那種差距 helper 不會補，當成欠的去扣，每一段都會丟掉對方的聲音。切的當下還分不出來時先記在 `_sys_short`，等下一筆資料來了才決定。重新 spawn 的不會補，由 `_align_sys_buf` 對齊，同時把 `_sys_owed` 歸零。

其他情況（都在 `_sys_capture_supervisor` 和 `SysAudio`）：

- **卡住**：沒有程式放音時 helper 也會送零，所以 8 秒 stdout 和 stderr 都沒有東西就是卡住，砍掉重開。權限還沒決定時等 60 秒，因為 macOS 的詢問可能還開著。
- **連續失敗 6 次**：告訴使用者只剩麥克風，之後每 45 秒再試；暫停再繼續會馬上重試。這段時間記在會議的 `sys_lost_at`，恢復後移到 `sys_gaps`（[開始, 結束] 秒數），那段的行不標是誰講的。
- **每場錄音一個 stop `Event`**（`Session.stop`）：迴圈、讀取、等待都看它，不看 `_recording`。以前看 `_recording`，在重連的等待中按停止再開始，舊的 thread 會在新的一場繼續寫。helper 一律由開它的 thread 收掉。
- **沒有權限的警示**：READY 不會解除它（沒權限時 tap 照樣會跑），真的錄到聲音才解除。
- **有程式放音卻全是零**：廣播 `notice` 的 `sys_silent`。這場還沒錄到過聲音時 90 秒才說，錄到過之後要 180 秒，因為提早進會議、別人都靜音時看起來一樣；文字也只說「如果對方已經在說話」。

- 權限查詢走 TCC SPI（同 insidegui/AudioCap 做法），在 helper 內：`--preflight` 不跳視窗、`--request` 跳系統對話框。TCC 把 helper 歸屬到 responsible process（.app），所以從 terminal 直接跑 helper 會以 terminal 的身分查，測試要用 .app。
- 沒權限時 tap 不報錯，只會給全零的聲音，所以 `/start` 先 preflight，denied 就直接顯示警示。
- `stop()` 不能在 IO queue 上呼叫（`AudioDeviceStop` 會等 IOProc → deadlock），開關裝置都在 `control` queue。

### 本機轉錄子程序

`LocalWhisperWorker` 用單一 process 的 `ProcessPoolExecutor`（spawn）。initializer 把 whisper.cpp 的 C 輸出導到 whisper.log、檢查 ggml magic 後載入模型；每段音訊是一個 task。逾時或子程序死掉就把 worker 標成失效，下次 `_ensure_local_worker` 重建。

### App 內更新（Sparkle）

Sparkle 2.10.0（`build-app.sh` 釘版本 + SHA256 下載到 build-cache）包進 `Contents/Frameworks`，拿掉 XPCServices（非 sandbox App 不需要）。簽章順序：所有 Mach-O → `Updater.app` → `Sparkle.framework/Versions/B` → Python.framework → App。

- Info.plist：`SUFeedURL` 指向 latest release 的 `appcast.xml`，`SUPublicEDKey` 讀 repo 根目錄的 `sparkle_public_key.txt`（公開金鑰，要 commit）。沒有金鑰時 App 不啟動 Sparkle，退回原本的 GitHub 新版橫幅；正式 build（有 `DEVELOPER_ID`）沒有金鑰會直接失敗。
- 私鑰只在發版那台的鑰匙圈：`scripts/sparkle-keys.sh` 建立（重跑會沿用既有的）。私鑰遺失 = 已安裝的版本再也無法 App 內更新，要另外備份（`generate_keys -x`）。
- `release.sh` 用 `sign_update` 簽 dmg、產生只含最新一版的 `appcast.xml`，跟 dmg 一起上傳。
- **dmg 從 Cloudflare R2 下載，不是 GitHub**（2026-10-14 實測台灣下載 GitHub release 0.06–0.12 MB/s，R2 約 8 MB/s）。bucket `kylehsia-downloads`、網域 `downloads.kylehsia.com`：`meeting-transcriber/<版本>/` 每版一份（immutable），`latest/` 給 README（快取 5 分鐘）。appcast 的 enclosure 指向 R2 的版本路徑，**appcast 本身留在 GitHub**——已安裝的 App 的 `SUFeedURL` 寫死在 GitHub，換掉舊版就找不到更新。R2 只留最近 5 版（免費額度 10GB），發版時刪掉第 6 新的。`sparkle:version` 對應 CFBundleVersion（= APP_VERSION）。
- **產品頁**在另一個 repo `kylehsia-apps`（`site/meeting-transcriber/`，刻意不放首頁）。每次發版都要在它的 `changelog/index.html` 加一段 `<section id="v版本號">`，Sparkle 更新視窗的「完整說明」連到那裡。
- `start_sparkle()` 在主執行緒啟動 `SPUStandardUpdaterController`；選單「檢查更新…」呼叫 `checkForUpdates:`。Sparkle 的介面用 App 的 zh_TW。
- 本機測試：`MT_SPARKLE_PUBLIC_KEY` / `MT_SPARKLE_FEED_URL` 覆寫金鑰與更新來源；用 `generate_keys --account <測試名>` 做拋棄式金鑰，測完從鑰匙圈刪掉。

### 本機 API 保護

Flask 綁隨機 port（`make_server(..., 0)`，不再 sleep 等啟動）。每次啟動產生 `SESSION_TOKEN`，視窗開 `/?t=<token>` 換成 HttpOnly + SameSite=Strict cookie，之後每個 request 都要帶。加上 Origin 檢查，網頁與本機其他程式都打不進來。log 會 redact token 與 `gsk_` 金鑰。debug 用瀏覽器開頁面時設 `MT_NO_TOKEN=1`。

### 金鑰：macOS 鑰匙圈

Groq 金鑰存 Keychain（generic password，service `Meeting Transcriber`），舊版 `.config.json` 裡的會自動搬過去並刪除。前端只拿 `has_key`。啟動時背景讀取（`preload_api_key`），因為 ad-hoc 重新 build 後簽章變了，讀鑰匙圈會跳「允許存取」視窗並卡住該 thread；Developer ID 簽章穩定就不會。

### 為什麼是 silence-aware chunking 而非固定秒數

原本是固定 10s 切片，但「我覺得這個 component 的 hover state 太 subtle 了」這種句子被切到中間，後半段會變成新句子轉錄，看起來不連貫。

借用 [lazy-take-notes](https://github.com/CJHwong/lazy-take-notes) 的 VAD heuristic：

- **`CHUNK_DURATION = 25.0`** — 滿 25s 強制切（避免長句無限累積）
- **`PAUSE_DURATION = 1.5`** — 前面有人講話、尾部連續 1.5s 沒有人聲才認定句末（`PauseDetector`，見「語音偵測」）
- **`MIN_SPEECH = 2.0`** — buffer 至少 2s 才考慮 silence-trigger
- buffer 長度看麥克風與系統音**較長的那個**：系統音中途斷掉會留一小段殘留，只看它的話，麥克風錄到的要到 `/stop` 才會送出去
- **`OVERLAP = 1.0`** — 僅「hard-cap」trigger 保留 overlap tail；silence-trigger 句子已結束，不保留（避免 stale audio 拖到下一輪觸發鬼影 chunk）。保留的 1s overlap 會被轉錄兩次，由 `_dedup_boundary` 在 append 前砍掉接縫重複（見下）

**麥克風裝置會不見**（AirPods 斷線、沒電）：PortAudio 不報錯，只是不再呼叫 callback。`_mic_supervisor` 發現 2 秒沒有 callback（暫停時 callback 照樣會來，所以不會誤判），就用當下的預設裝置重開；開不起來廣播 `notice` 的 `mic_lost`，最慢每 10 秒再試。

- PortAudio 只在啟動時列一次裝置，所以 `/start` 和重開之前都要重新初始化（`_refresh_devices`）。**有任何 stream 開著時不能做**：設定頁的麥克風預覽會先被關掉。開關、列出裝置都要拿 `_devices()`。
- 空窗補靜音，長度照時鐘和絕對位置（`_buf_cut`）算，不能只看 buffer 長度：這段時間 chunk worker 照樣在切系統音，會切掉比麥克風現有還多的量。
- 麥克風 stream 開好之後歸這個 thread 管，也由它關，而且**只關自己開的**：裝置卡住超過 `STOP_WAIT` 時，它會活到下一場開始之後，那時 `_mic_stream` 已經是別場的。開好後還要再看一次錄音是不是已經結束。

**停止時先停來源，再告訴 chunk worker**（`_recording = False`）：反過來的話，裝置裡最後 0.1 到 0.4 秒收不到。裝置卡住時 `/stop` 最多等 `STOP_WAIT`（6 秒），沒收完的 thread 自己收，不會碰到下一場。

**`_chunk_worker` 只在拿 snapshot 與移除已用掉的 sample 時持有 `_buf_lock`** — 麥克風 callback 每 100ms 要拿一次這把鎖，語音偵測掃完整段也要約 100ms，包在鎖裡可能掉音。能分兩次上鎖，是因為錄音中只有這個 thread 會從 buffer 移除東西（callback 只 append，`/pause` 的 flush 也由它做）；不要另開 thread 清 buffer。

### 為什麼有 `_BILINGUAL_PROMPT` 跟 prompt chain

Whisper 的 `prompt` 參數**不是 instruction，是 conditioning context**。中英夾雜場景：

1. 強制 `language="zh"`（中文 decoder 天然支援 latin token interleaving）
2. `_BILINGUAL_PROMPT` 提供典型中英夾雜「範例句」prime decoder 模仿這種風格
3. Prompt chain 把上一段 transcript 最後 80 字元加進去，給跨 chunk 連續性

Prompt chain 太長會誘發 Whisper 進入 **repetition loop**（複製 prompt 內容當輸出）。所以 chain 只留 1 段、上限 80 字元；偵測到輸出有 repetition loop 時不更新 chain。

### `_trim_repetition` / `_is_repetition_loop` / `_dedup_boundary`

Whisper 經典 hallucination：對沒信心的 audio（靜音 / off-script / repetitive priming）會吐出同一句話 N 次。後處理：連續相同 sentence > 2 次截斷；≥ 3 次視為 loop 不更新 prompt chain。

`_dedup_boundary` 是 **cross-chunk** 去重（與 `_trim_repetition` 的 chunk 內去重不同）：找「上一行結尾」與「這段開頭」的最長字級重疊（≥5 字、限 60 字窗），砍掉重複前綴。專治 hard-cap 保留的 1s overlap 被轉兩次的接縫重複。同樣套用在 `/upload` 的整檔結果上。

### `_drop_hallucinations` 的語言鎖判斷（雙向對稱）

- **`language="zh"`**：整段無中文字時，**只丟**落在 `_EN_HALLUCINATION` 清單的 stock filler（"thank you"、"thanks for watching"…），不無條件丟英文 —— 真正的英文句子（"let me share my screen"）保留。
- **`language="en"`**：出現 CJK / 假名（`_CJK_KANA_PUNCT_RE`）= Whisper drift / 幻覺（強制英文不該有中文）。strip 掉那些字,留下真英文,整段都是 CJK 就丟。**這同時讓 prompt chain 保持乾淨,是斷「一個靜音幻覺 chunk 把整場後半雪球成中文亂碼」的關鍵**（長 session 經典失敗模式）。
- **`auto`**：兩邊都不動（使用者沒宣告語言,中英夾雜可能是真的）。

### 停止錄音與下一場

每個 chunk 記著切下來當時的語言和轉錄方式（`ChunkInfo`），停止後馬上換語言，只影響下一場。`/language` 要拿 `_lifecycle_lock`，才不會搶在最後一段切下來之前。下一場的語言、轉錄方式或模型不同時，`/start` 會等上一場轉完。

**載入模型時不能拿著 `_lifecycle_lock`**（`/start` 自己除外）：暫停和停止都要等它，這段時間還在錄。檔案要用本機模型時拿 `_model_lock`，本機模式的 `/start` 也要先拿它，所以兩邊不會搶同一個 worker。順序固定是 `_model_lock` 先、`_lifecycle_lock` 後。

`/stop` 立刻廣播 `state`，會議變成 `finishing`，等這一場的 chunk 全部轉完（`Session.wait_drained`，不設上限）才算結束。慢的 Mac 可能要一陣子，所以下一場可以先開始：排隊中的 chunk 留在 queue，由同一個 consumer 接著處理，每個 chunk 自己記得屬於哪一場。以前是等 30 秒就放棄，下一次 `/start` 會把剩下的清掉。

### 語音偵測（Silero VAD）

「有沒有人在講話」一律問 Silero VAD（`_speech_frames`），**不看音量**。舊的 RMS 門檻會把 -38 dBFS 以下的講話整段丟掉，也會把偏小聲的連續講話當成停頓、切成 3.5–5 秒的碎片。用在三個地方：

- `PauseDetector`：兩路音訊分開看，每 0.3s 只掃新進來的音訊，成本不隨 buffer 變長。
- `_transcribe` 開頭：人聲不到 `MIN_ACTIVE_SPEECH`（0.1s）就不送 Whisper。Whisper 對沒人聲的音訊會亂編，Breeze 甚至會把 prompt 原文吐出來。
- `_stream_gain`：有人聲的那一路才拉音量。

實作用 pywhispercpp 內附的 libwhisper（`whisper_vad_*`），不加新套件。pywhispercpp 自己的 VAD binding 回傳型別沒註冊、不能用，所以走 ctypes。送進偵測前先把音量拉到 `VAD_TARGET_RMS`。ctypes 的 struct 是手寫的，所以 `requirements.txt` 把 pywhispercpp 版本固定住，升級時要對照 `whisper.h`。模型載入失敗才退回音量判斷（`SILENCE_THRESHOLD`）。

### 逐字稿的時間戳

每段記的是「人開始講話」的時間：chunk 第一個 sample 的時間 + 第一個有人聲的 frame。不要用轉錄當下的 `now()`，那會晚一整段（最多 25 秒）再加上排隊時間。

另外每段有 `start` / `end`：在這場錄音檔裡的秒數（暫停的時間不算）。位置由 `RecordingTrack.origin` 記，它是兩個 buffer 共同的最前端，所以**兩路每次都要切掉一樣多**；各切各的，每段會差一個 callback，越錄越歪。`clock` 記每次開始與繼續的時鐘時間，重新轉錄時用它把秒數換回幾點幾分。

### pywhispercpp 的參數會留到下一次呼叫

`Model.transcribe()` 的參數會一直留著，而 `language` 預設是 `en`。所以 `_pool_transcribe` 每次都要明確傳 `language`（自動偵測傳 `"auto"`）跟 `initial_prompt`（沒有就傳空字串），漏傳會變成固定英文或沿用上一場的設定。

### EN→ZH 即時翻譯（opt-in）

「開始錄音」下面的「翻成中文」開關（預設關，存 config `translate`，錄音中可以切，純後處理不碰 ASR pipeline）。開啟後 `_transcribe` 在 append 前對轉出的文字呼叫 `_translate_lines`（一個 chunk 切成幾行也只送一次）→ `_maybe_translate` → `_translate_text`（Groq chat，`TRANSLATE_MODEL`，system prompt = 會議口譯英→台灣繁中、保留專有名詞、已是中文則原樣）。畫面上每一句是上面原文、下面翻譯，那一條也是兩行。

關鍵限制:翻譯**一律走 Groq**(需金鑰),與 ASR backend 無關 —— 本機 ASR + 雲端翻譯仍會把文字上傳 Groq。Whisper 內建 translate 只能 X→英文,做不到英→中,所以走 LLM。延遲 = ASR + 翻譯,逐句非逐字。`_format_line` 統一 save/download 的雙語輸出格式。

### 本機模型：內建小模型 + 背景下載

`ggml-small-q5_1.bin`（190 MB）打包在 `Contents/Resources/models/`，所以本機模式裝好就能錄。`resolve_local_model(language)`：想要的模型（`zh` → `load_zh_model()`，預設 breeze-q8；`en` / `auto` → large-v3-turbo-q8_0）已下載就用它，否則用內建小模型。每次 `/start` 重新決定，所以下載完成後從下一場會議生效，錄音中途不換。onboarding 完成、每次啟動、切到本機或切語言時，`auto_download_preferred_model` / `ensureWantedModel` 會在背景下載缺的模型。

下載（`download_model`）是自己寫的 HTTP Range 續傳（不用 huggingface_hub）：寫到 `<file>.part`，進度從磁碟上的位元組算，SHA256（HF 的 X-Linked-ETag）對了才改名就位，失敗重試 4 次。`model_local_path` 只做檔案大小檢查（完整 SHA256 只在下載完跑一次）。

### 模型 cache 路徑

`pywhispercpp.constants.MODELS_DIR` = `~/Library/Application Support/pywhispercpp/models/`。**與 lazy-take-notes 共用**。

### 上傳檔案

`decode_to_wav16k` 用 macOS 內建 `afconvert`（mp3/m4a/wav/aiff/flac/mp4/mov），失敗才找 ffmpeg（webm/ogg 等）。雲端且 ≤ 24 MB 直接傳原檔；其他情況切成約 10 分鐘一段（在最後 15 秒內最安靜的 100ms 切），逐段轉錄、帶上一段結尾當 prompt，時間戳是檔案內的位置（00:10:00）。

上傳也會切成多行（講者停頓 1.5 秒或滿 25 秒），每行有 `start` / `end`。

### 會議庫

每次錄音或上傳都是一場會議，存在 `meetings/<id>/meeting.json`，每新增或編輯一行就原子寫入（0600）。

- `_lines` 是「頁面上看到的」：上次 `/clear` 之後每一場的行接在一起。裡面放的是會議裡**同一個 dict**，所以從頁面或從 API 改都會改到同一行。`/clear` 只清頁面，不刪會議。
- 正在用的會議由 `MeetingStore` 發同一個 dict（live），其他的從磁碟讀。讀改寫都在 `_library.lock` 裡；這把鎖會做磁碟 I/O，**不能在音訊 callback 或持有 `_buf_lock` 時拿**。
- chunk 自己帶著所屬的會議，晚到的結果不會寫進下一場。
- 舊的「草稿」變成會議上的 `unsaved` 標記。新介面不再詢問要不要恢復（會議都在清單裡），啟動時直接拿掉標記。
- **存不進去**（磁碟滿）：錄音中的會議留在記憶體，每 10 秒重試，結束 App 前再試一次，期間顯示 `not_saved`。不在記憶體裡的會議就直接回 507。`write_json` 在改名前用 `F_BARRIERFSYNC` 把內容送進磁碟；macOS 的 `fsync` 不保證順序，斷電可能留下空檔。
- **讀不出來的 `meeting.json`**：`get()` 會丟 `MeetingDamaged`，所以自動跑的程式都不會碰它；清單和頁面用 `look()`，拿到標了 `damaged` 的替身。使用者要求重新轉錄（或換回舊版本）成功後才寫新的，壞掉的那份留成 `meeting.damaged.json`。
- **一次只有一份 App**：啟動時先用 `flock` 鎖住資料夾裡的 `.lock`，拿不到就把已經開著的那份叫到前面，然後結束，什麼都不寫。以前第二份會把正在錄的會議當成當機，轉檔後刪掉還在寫的 WAV。程式當掉時 macOS 會自己放開這把鎖。資料夾所在的磁碟不支援鎖時照常開，但不做復原、整理和清暫存檔。
- 刪除一律移到垃圾桶。`MeetingStore` 只碰 `<root>/<id>/<固定檔名>`，root、id、檔名都會檢查；程式與測試都沒有遞迴刪除，不要加。
- 還沒做完就關視窗：`_before_quit` 依 `_unfinished()`（沒存到、錄音中、收尾、匯入、重新轉錄）切換 pywebview 的 `confirm_close`（它在關閉當下才讀），不要用 closing handler 開 dialog（會 deadlock）。問句在 `QUIT_WORDS`；pywebview 先讀文字才通知要關閉，所以由 `WindowWords` 在被讀的當下決定。

### 保留錄音

chunk worker 每 0.1 秒把 buffer 裡新的部分寫進 `audio.wav`（16 kHz 立體聲，左麥克風、右系統音），結束後用 `afconvert` 轉成 m4a（立體聲 48 kbps，1 小時約 18 MB），轉失敗就留 WAV。當機後檔頭的長度是舊的，啟動時依檔案大小修正再轉。設定 `audio_retention`：`keep`（預設）、`30d`（啟動時刪 30 天前的錄音，不動逐字稿）、`off`（不寫）。

重新轉錄（`_retranscribe_meeting`）先收齊新的行，成功才換；換掉的那份連同使用者的修改存進 `versions/`。選單列出每一個跟目前內容不同的版本；還原本身也會多存一版，所以不能固定還原最新的那一個。本機轉錄只有一個 worker，錄音優先：錄音中，或剛結束的會議還有幾段沒轉完時，上傳與重新轉錄會等。

轉檔後音檔換了一個，頁面的網址帶著檔名（`?file=`），換了就重新載入並接著原本的位置播；要舊檔名的請求回 404，不會拿到另一個檔案的位元組。

### 誰在講話

兩路音訊分開錄、混音後只轉錄一次（分開轉錄會讓 Groq 的每日次數加倍）。每段文字再對回兩路音訊，看當時是誰在講，換人就切成兩行，`source` 是 `mic` / `sys` / `""`。

- **回音**：沒戴耳機時對方的聲音會從喇叭進麥克風。用波形的互相關（GCC-PHAT）判斷：同一個聲音會有尖峰（實測 6 以上，多半 10–12），兩個人同時講不會（5.7 以下）。有回音時估它的音量，麥克風要明顯更大聲才算有人在講。
- **切點**：Whisper 常把一來一往併成一段，時間也不準，所以照兩邊講話長度的比例把字分過去，優先切在標點（`_deal`）。
- 整塊判斷完才切：幻覺、迴圈的過濾看整個 chunk，不然單獨一句「OK.」會被當成幻覺丟掉。
- **面對面開會**：系統音沒有人聲（`in_person: true`），大家都在麥克風上，`mic` 不等於「我」，介面不能標。系統音放棄期間（`sys_lost_at`、`sys_gaps`）的行 `source` 是空的。

### 匯出：App 不做摘要

使用者把逐字稿連同背景資料貼給 AI，由它寫摘要、決定和待辦。背景資料（行事曆、人名、詞彙）會讓人名和用詞更準。兩個開關預設都關，不動的話匯出跟以前一樣，開關只記到 App 關閉為止：

- **會議資訊**（`details`）：名稱、時間、詞彙，加上行事曆那一筆的名稱、排定時間、受邀的人。
- **給 AI 的整理說明**（`brief`）：放在最前面，並把內容分成「背景資料」和「逐字稿」。只提這次匯出真的有的東西（沒有標「我／對方」就不解釋）。介面上不要用 agent 這個字。

行事曆（`calendar_events.py`）：

- **自動命名**（設定 `calendar`：`on`／`off`／空的是還沒決定）：開啟後，每場錄音在收到第一段聲音、`clock` 有了時間時查一次（`/start` 回應的當下還沒有，查不到；會議中就看得到名稱，當成至少錄 15 分鐘來挑，免得提早開始時選到上一場），結束後用實際長度再查一次。開啟時和 App 啟動時，把還沒查過的錄音補上。關著的時候完全不載入 EventKit（載入約多 21 MB）。
- 結果存在會議的 `event`（`None` 沒查過、`{}` 沒有對到）和 `event_title`。`event_guess` 表示只在剛開始時查過，當機後下次啟動會用實際長度再查。名稱只在它是預設名稱或 `event_title` 時才換，所以使用者改過的不會動；清空名稱會回到行事曆的名稱。`event` 有受邀的人，不放進清單的 API。
- 還沒決定時，有錄音可以命名就在畫面上問一次；關掉那一列等於 `off`。在匯出選單允許也會開啟，但不會蓋過 `off`。
- 用 pyobjc 的 `objc.loadBundle` 讀 EventKit，沒有新套件。自動命名開著，或匯出勾了「會議資訊」，才 import 和載入。
- 匯出時會議有存 `event` 就用它，沒有才查。依錄音時間找，改會議名稱不影響。時間只信 `clock`，匯入的檔案和舊草稿沒有，就不查。
- 挑選：重疊最多的；差距在兩成以內算一樣好，依序看使用者有沒有受邀、人數、時間吻合。整天的、取消的、使用者拒絕的都不算。
- 只帶名稱、時間、人名。名稱裡的連結和 email 會拿掉，只有 email 的人取 @ 前面那段，會議室不列。
- 任何問題（沒權限、沒有事件、失敗、超過 3 秒）都只是不附行事曆，匯出照常。選單會說明這次有沒有附。
- 只有按「開啟」（提示列、設定頁或匯出選單）才會跳 macOS 的詢問。Info.plist 沒有用途說明時（source mode）不會問，選單顯示讀不到。

### 金鑰驗證

`POST /key` 收到金鑰時打 Groq `models.list()` 驗證；失敗回中文錯誤訊息，不存 invalid key。前端 `validateAndSaveKey()` 統一 onboarding 跟 Settings 兩處的 save+test 流程。

### Onboarding flow

四步 wizard：歡迎 → 系統音訊＋麥克風權限（含 polling 偵測 + mic live waveform 測試）→ 選 backend（雲端有 inline key input）→ 完成。Flag 存 `.config.json` 的 `onboarding_completed`。Settings 內「重新看引導」可繞 flag 重跑。

權限偵測純查詢（不觸發系統 prompt）：
- 系統音訊：`coreaudio_tap --preflight`（TCC SPI，在 helper 內查）
- 麥克風：`AVFoundation.AVCaptureDevice.authorizationStatusForMediaType_('soun')`

Mic 偵測 fallback：若 `_micTestRunning`（sd.InputStream 已成功開），即使 AVFoundation 回 not-granted 也視為已授權（stream 開得起來表示授權真的有）。

## 錄音中的操作

- **待機**：「開始錄音」或「匯入」。每一場都自動存進會議清單，不用另外存檔。
- **錄音中**：可以暫停、繼續、結束。轉錄方式會鎖住，結束後才能換；語言在本機模式也會鎖住，雲端模式可以換；詞彙隨時能加，下一句就生效；翻譯可以隨時開關。
- **結束後**：剩下的幾句在背景轉完，這時就可以開始下一場。

`recording` 在錄音中和暫停中都是 `true`，鎖定規則在 `app.js` 的 `locked`。

## 開發注意事項

### Python 環境

- **必須**使用 Homebrew Python 3.13：`/opt/homebrew/bin/python3.13`
- 系統 Python 3.9 無法裝 pyobjc-core（pywebview 依賴）
- `pip install` 必須加 `--user --break-system-packages`（brew Python 走 PEP 668 鎖外部安裝）

### Flask 設定

- `tests/test_page.py` 的頁面在 `document.hidden` 的狀態下跑（跟錄音中一樣）。要看得到的樣子、真的按鍵，用無頭 Chromium 接同一個伺服器。
- `MT_DATA_DIR` 可以把設定、會議庫、log 全部指到別的資料夾，測試與試跑一律要設，不要碰到真的會議
- 隨機 port（`MT_PORT` 可指定），threaded，daemon thread

### Build / 簽章流程

跑 `./scripts/build-app.sh`：icon → 內建模型（checksum）→ Swift helper → py2app → `sign-and-package.sh`。

- 簽章由內而外逐一簽每個 Mach-O（dylib、.so、`MacOS/python`、Swift helper）→ Python.framework → app，全部開 hardened runtime。不用 `--deep`（公證會擋沒 runtime / timestamp 的巢狀 binary）。
- `DEVELOPER_ID="Developer ID Application: …"` 時加 timestamp、用 `entitlements.plist`（麥克風和行事曆）；再設 `NOTARY_PROFILE`（`xcrun notarytool store-credentials` 建的 profile）會公證 app + dmg 並 staple。
- 沒設時是 ad-hoc 開發版，用 `entitlements-dev.plist`：ad-hoc 沒有 Team ID，hardened runtime 會拒絕載入 Python.framework（"different Team IDs"），所以開發版多一個 disable-library-validation。開發版每次 build 簽章都變，build 腳本會 `tccutil reset AudioCapture / Microphone`。
- `RESET_ONBOARDING=1 ./scripts/build-app.sh` 才會清 onboarding flag；`RESET_TCC=1` 才會清權限（會連 /Applications 的正式版權限一起清，因為是同一個 Bundle ID）。
- Bundle ID（`setup.py` 的 `BUNDLE_ID`）第一個公證版發出後就不能改，改了使用者要全部重新授權。

### 全域 audio state

`_recording`, `_paused`, `_backend`, `_language`, `_sys_buf`, `_mic_buf`, `_prompt_chain`, `_chunk_worker_thread`, `_mic_stream`, `_mic_test_stream` 都是 module global。多執行緒共用，buffer 寫入要持 `_buf_lock`。

### `_chunk_worker_thread` join 機制

`/stop` 必須 `join()` 等 chunk_worker 完整退出（含最後 flush transcribe），否則 `newSession`（前端） chain `stop → clear → UI reset` 會被 late `_append_line` race，殘留文字到下一個 session 的 transcript。

### Pause 會釋放系統音擷取

`/pause` 期間 `_sys_capture_supervisor` 會 terminate Swift proc 並 idle（不持有 audio tap），resume 時自動重 spawn。代價：resume 後系統音有 ~1s 重連空窗。`_read_sys_stdout` 在 `_paused` 時也會 return（迴圈條件是 `not _paused`），這正是觸發 supervisor 釋放的訊號。麥克風 stream 不釋放（很輕、resume 要立即可用）。

## 已知坑與限制

### macOS TCC 跟 ad-hoc 簽章

ad-hoc 簽章每次 build 都不同，TCC 與鑰匙圈都把它當新 app：權限要重給、讀金鑰會跳允許視窗。Developer ID 簽章後就穩定。App 內原本的「重新授權」modal 與 `tccutil reset` 補救已移除。

### Whisper hallucination

Mitigations 已寫進 code：silence trigger 不保留 overlap、Silero VAD gate（沒有人聲就不送）、repetition trim + loop 偵測 + 隔離 prompt chain、cross-chunk `_dedup_boundary`、zh-lock 只丟 stock-filler 英文。

### Groq 隱私

Services Agreement 明訂禁止用客戶 input 訓練。但音訊仍會經 Groq server 處理。敏感會議切 Local backend。

## 未來計畫（已知，別主動做）

- 換 fancy 名字
- Speaker diarization（目前只分麥克風與系統音兩邊，分不出同一邊的不同人）
- 匯出 docx
- Chunk 參數 UI 化（CHUNK_DURATION / PAUSE_DURATION 等）
