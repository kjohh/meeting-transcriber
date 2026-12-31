/* Every word of the interface, in both languages. Meeting content is never
   translated by switching. A value that is a function takes numbers or names. */
let LANG = 'zh';
const TEXT = {
zh: {
  rec: '開始錄音', recording: '錄音中', imp: '匯入', impA: '匯入錄音檔', find: '搜尋會議內容', set: '設定', exp: '匯出', more: '這場會議的其他動作',
  menuL: '會議清單', title: '會議名稱', play: '播放', pause: '暫停', resume: '繼續', end: '結束', seek: '播放位置', undo: '復原', cancel: '取消', close: '關閉', ok: '好',
  me: '我', them: '對方', wait: '有人說話就會出現在這裡', paused: '暫停中', wrap: '正在收尾', talk: '展開對話', fold: '收起對話', newest: '回到最新', tuck: '收起視窗',
  caps: '字幕', capsOff: '收起字幕', small: '只留時間', big: '顯示字幕', taller: '往下拉高字幕，點一下切換一行或五行',
  sShow: '錄音時顯示', sShowH: '錄音時也能換，會記住最後用的那一種。沒有瀏海的螢幕會改用「只有時間」。', show: {notch: '瀏海', time: '只有時間', caption: '字幕'},

  qLang: '語言', qBe: '轉錄', qTr: '翻成中文', trOn: '開', qVoc: '詞彙', on: '開', off: '關',
  lzh: '中文', lzhS: '夾雜英文也可以', len: '英文', lenS: '只聽英文', lauto: '自動', lautoS: '其他語言，或不確定會講什麼',
  blocal: '本機', blocalS: '聲音不會上傳', bcloud: '雲端', bcloudS: '比較快，聲音會傳到 Groq',
  vocN: n => n + ' 個', vocP: '人名、產品名、縮寫放這裡，比較容易聽對。錄音中也能加，下一句就生效。', vocPh: '加一個詞', vocFix: '老是聽錯的字，可以寫成「錯的=>對的」。', add: '加入', rm: w => `移除「${w}」`,
  nTr: '文字會傳到 Groq，聲音不會', nBe: '聲音會傳到 Groq 轉錄', nBoth: '聲音和文字會傳到 Groq',
  locked: '錄音中不能改，結束後再換',

  today: '今天', yesterday: '昨天', week: '這一週', lastWeek: '上週', month: (y, m, same) => same ? `${m} 月` : `${y} 年 ${m} 月`,
  min: n => n + ' 分鐘', hour: (h, m) => m ? `${h} 小時 ${m} 分鐘` : `${h} 小時`, room: '現場', none: q => `找不到「${q}」`,
  interrupted: '上次沒有正常結束，內容保留到中斷前', meeting: '會議',
  noneYet: '還沒有會議', noneYetP: '按左邊的「開始錄音」，或匯入錄音檔。每一場都會自動存在這裡。', noLines: '這場沒有聽到有人說話', dropped: '略過',

  retr: '用目前的設定重轉', del: '刪除這場會議', restore: '換回重轉前的版本', stopRe: '停止重轉',
  p0: '會議結束，正在收尾', p1: '轉完最後幾句', p2: '存好逐字稿和錄音', p4: '可以先看左邊的逐字稿',
  up0: '正在轉錄檔案', upP: (a, b) => b > 1 ? `第 ${a} 段，共 ${b} 段（每段約 10 分鐘）` : '長的檔案要幾分鐘，可以先做別的事',
  re0: '正在重新轉錄', reP: (a, b) => b ? `完成 ${Math.round(a / b * 100)}%。做完才會換掉現在的內容` : '做完才會換掉現在的內容', reDone: '重轉好了，原本的版本還留著', reFail: '重轉沒有完成，內容沒有變',

  exH: '要一起匯出哪些？', exB: '中文翻譯', exD: '會議資訊', exDS: '名稱、時間、你的詞彙，可以加上行事曆', exI: '給 AI 的整理說明', exIS: '請它寫出摘要、決定和待辦', copy: '複製', save: '儲存檔案',
  calWait: '正在看行事曆', calHas: (t, n) => (t ? `會附上行事曆的「${t}」` : '會附上行事曆的時間') + (n ? `，和 ${n} 個受邀的人` : ''), calNone: '行事曆上這段時間沒有會議', calAsk: '要附上行事曆的會議名稱和受邀的人嗎？', calNo: '行事曆的權限是關閉的', bCal: '要自動帶入行事曆上的會議名稱嗎？', calOn: '開好了，之後錄音會自動帶入會議名稱', calOff: '這次讀不到行事曆，不會附上', calNever: '不知道這場是什麼時候開的，不會附上行事曆',
  tCopy: '已複製', tSave: '已儲存', tLearn: (a, b) => `之後聽到「${a}」都改成「${b}」？`, learn: '記住', tLearned: '記住了，已經加進詞彙', tBin: '已移到垃圾桶', tFail: '沒有成功，請再試一次',
  delH: '刪除這場會議？', delP: n => `「${n}」的逐字稿和錄音會移到垃圾桶。`, delB: '刪除',
  trH: '開啟翻譯？', trP: '翻譯會把逐字稿的文字傳到 Groq。聲音仍然只在本機轉錄。', trB: '開啟翻譯',
  keyH: '需要 Groq 金鑰', keyP: '雲端轉錄和翻譯要用 Groq 的金鑰，可以免費註冊。', keyGo: '去填金鑰',
  usage: n => `今天翻了 ${n} 段`, usageLow: '翻譯額度快用完了', usageOut: t => '翻譯額度暫時用完' + (t ? `，約 ${t} 後恢復` : '，晚點會恢復'),
  starting: '正在準備，第一次要幾秒鐘',

  sLead: '語言、轉錄、翻譯和詞彙，在「開始錄音」下面直接改。', done: '完成', sLook: '外觀', sPal: '配色', sUi: '介面語言',
  sRec: '錄音', sKeep: '保留錄音', sKeepH: '下一場開始生效，逐字稿一律會留著', keep: {keep: '一直保留', '30d': '保留 30 天', off: '不保留'},
  sCal: '帶入行事曆的會議名稱', sCalH: '也會記下受邀的人，匯出時可以附上。自己改過的名稱不會變', cal: {on: '開', off: '關'},
  sTrans: '轉錄與翻譯', sKey: 'Groq 金鑰', sKeyH: '雲端轉錄和翻譯才需要', keyGet: '免費註冊', keyPh: '貼上金鑰', keyHas: '已存在鑰匙圈，要換再貼新的', keyB: '儲存並測試', keyTest: '測試中', keyOk: '可以用了',
  sZh: '本機的中文模型', sZhH: '常夾雜英文時選多語通用', zhm: {'breeze-q8': '中文強化', 'large-v3-turbo-q8_0': '多語通用'},
  sCl: '雲端轉錄', sClH: '只影響錄音時的即時轉錄', clm: {'whisper-large-v3-turbo': '較快', 'whisper-large-v3': '較準確'},
  sModels: '語音模型', models: {'small-q5_1': ['基本', '內建，其他模型下載好之前用這個'], 'breeze-q8': ['中文強化', '1.5 GB，繁體中文最準'], 'large-v3-turbo-q8_0': ['多語通用', '834 MB，英文、其他語言、大量中英夾雜']},
  mOk: '可以用', mGet: '下載', mGoing: n => `下載中 ${n}%`, mFail: '下載失敗，可以再試一次', mReady: n => `${n}模型下載好了，下一場會自動使用`, mFallback: '更準的模型還在下載，這場先用基本模型',
  sFmt: '匯出格式', sFmtH: '儲存檔案時的預設', fmt: {txt: '純文字（.txt）', md: 'Markdown（.md）'},
  sHelp: '說明', hGuide: '重新看引導', hLogs: '顯示記錄檔', hNotices: '第三方授權',

  bSys: '錄不到電腦的聲音，現在只錄麥克風。對方說的話不會進逐字稿。', bSysS: '錄不到電腦的聲音，只錄到麥克風', bSysU: '電腦的聲音一直中斷，對方說的話會缺漏，這段逐字稿不準。', bSysUS: '電腦的聲音一直中斷，對方的話會漏掉', gapFail: '剛才那段沒有轉錄成功', gapSkip: '轉錄跟不上，略過了幾秒', bSysB: '打開系統設定', bQueue: n => `還有 ${n} 段等著轉錄，會慢一點出現`, bUpdate: v => `有新版本 ${v}`, bUpdateB: '前往下載',

  obOf: (a, b) => `第 ${a} 步，共 ${b} 步`, obNext: '下一步', obPrev: '上一步', obGo: '開始使用',
  ob1: '歡迎', ob1P: 'Meeting Transcriber 會同時錄你的麥克風和電腦播放的聲音，即時轉成逐字稿。線上、現場、混合會議都能用。', ob1Q: '接下來幾步完成設定。',
  ob2: '開啟錄音權限', ob2P: '需要兩個權限。按下按鈕後，在 macOS 跳出的視窗按「允許」。', ob2Tip: '建議戴耳機。用喇叭的話，對方的聲音會被麥克風再收一次，辨識會變差。',
  pSys: '電腦的聲音', pSysS: '錄到線上會議裡對方說的話。只錄聲音，不會讀取畫面。', pMic: '麥克風', pMicS: '錄到你說的話，或現場會議。', pOn: '已開啟', pGo: '開啟', pSet: '打開系統設定',
  pSysNo: '「系統音訊錄製」是關閉的。請打開系統設定，在「螢幕與系統錄音」開啟 Meeting Transcriber。', pMicNo: '麥克風是關閉的。請到系統設定的「隱私權與安全性」開啟 Meeting Transcriber。', pAsk: '請在 macOS 跳出的視窗按「允許」', pBoth: '兩個權限都開好了',
  ob3: '選擇轉錄方式', ob3P: '之後隨時可以在「開始錄音」下面換。', obL: '本機', obLS: '聲音不會上傳，適合敏感會議。裝好就能用，更準的中文模型（1.5 GB）會在背景下載。', obC: '雲端', obCS: '速度最快。聲音會傳到 Groq 處理，要有網路和免費金鑰。',
  ob4: '設定完成', ob4P: '按「開始錄音」錄第一場會議。開始後視窗會收起來，螢幕上方的瀏海會顯示時間。滑過去就能暫停、結束或打開字幕，也可以往下拖到任何地方。',
  loc: '請先把 App 移到「應用程式」', locP: 'App 現在是從「下載項目」直接打開的，macOS 會把它放在暫時的位置，權限可能無法生效。', locS: ['結束這個 App', '在 Finder 的「下載項目」找到 Meeting Transcriber', '拖到「應用程式」資料夾，再從那裡打開'],
},
en: {
  rec: 'Record', recording: 'Recording', imp: 'Import', impA: 'Import a recording', find: 'Search meetings', set: 'Settings', exp: 'Export', more: 'More for this meeting',
  menuL: 'Meetings', title: 'Meeting name', play: 'Play', pause: 'Pause', resume: 'Resume', end: 'End', seek: 'Playback position', undo: 'Undo', cancel: 'Cancel', close: 'Close', ok: 'OK',
  me: 'Me', them: 'Them', wait: 'Speech will appear here', paused: 'Paused', wrap: 'Finishing up', talk: 'Conversation', fold: 'Collapse', newest: 'Latest', tuck: 'Hide window',
  caps: 'Captions', capsOff: 'Hide captions', small: 'Time only', big: 'Show captions', taller: 'Drag down for more lines, click for one or five',
  sShow: 'While recording, show', sShowH: 'You can switch during a recording too; the last one used is kept. A screen without a notch shows the time only.', show: {notch: 'Around the notch', time: 'Time only', caption: 'Captions'},

  qLang: 'Language', qBe: 'Transcribe', qTr: 'Translate', trOn: 'To Chinese', qVoc: 'Vocabulary', on: 'On', off: 'Off',
  lzh: 'Chinese', lzhS: 'Mixed English is fine', len: 'English', lenS: 'English only', lauto: 'Auto', lautoS: 'Other languages, or when you are not sure',
  blocal: 'On device', blocalS: 'Audio is never uploaded', bcloud: 'Cloud', bcloudS: 'Faster, audio goes to Groq',
  vocN: n => n + (n === 1 ? ' word' : ' words'), vocP: 'Add names, products and acronyms so they are heard correctly. You can add more while recording; the next sentence uses them.', vocPh: 'Add a word', vocFix: 'For a word that keeps coming out wrong, write “wrong=>right”.', add: 'Add', rm: w => `Remove “${w}”`,
  nTr: 'Text goes to Groq, audio does not', nBe: 'Audio goes to Groq for transcription', nBoth: 'Audio and text go to Groq',
  locked: 'Can’t be changed while recording',

  today: 'Today', yesterday: 'Yesterday', week: 'This week', lastWeek: 'Last week', month: (y, m, same) => new Date(y, m - 1).toLocaleDateString('en-US', same ? {month: 'long'} : {month: 'long', year: 'numeric'}),
  min: n => n + ' min', hour: (h, m) => m ? `${h} h ${m} min` : `${h} h`, room: 'In person', none: q => `No results for “${q}”`,
  interrupted: 'Ended unexpectedly; everything up to then was kept', meeting: 'Meeting',
  noneYet: 'No meetings yet', noneYetP: 'Press Record on the left, or import a recording. Every meeting is saved here automatically.', noLines: 'Nobody was heard speaking in this one', dropped: 'Skipped',

  retr: 'Transcribe again with current settings', del: 'Delete this meeting', restore: 'Go back to the earlier transcript', stopRe: 'Stop transcribing',
  p0: 'Meeting ended, finishing up', p1: 'Transcribing the last lines', p2: 'Saving transcript and audio', p4: 'You can read the transcript now',
  up0: 'Transcribing your file', upP: (a, b) => b > 1 ? `Part ${a} of ${b}, about 10 minutes each` : 'Long files take a few minutes. You can do something else meanwhile',
  re0: 'Transcribing again', reP: (a, b) => b ? `${Math.round(a / b * 100)}% done. The current text is replaced only at the end` : 'The current text is replaced only at the end', reDone: 'Done. The earlier version is kept', reFail: 'Not finished; nothing was changed',

  exH: 'What to include', exB: 'Chinese translation', exD: 'Meeting details', exDS: 'Name, time, your vocabulary, and your calendar if you like', exI: 'Instructions for the AI', exIS: 'Asks it for a summary, decisions and to-dos', copy: 'Copy', save: 'Save file',
  calWait: 'Checking your calendar', calHas: (t, n) => (t ? `Adds “${t}” from your calendar` : 'Adds the time from your calendar') + (n ? `, ${n} invited` : ''), calNone: 'Nothing in your calendar at that time', calAsk: 'Add the event name and who was invited from your calendar?', calNo: 'Calendar access is off', bCal: 'Name meetings from your calendar automatically?', calOn: 'Done. Recordings will take their name from your calendar', calOff: 'Your calendar can’t be read right now, so it is left out', calNever: 'It is not known when this meeting took place, so no calendar',
  tCopy: 'Copied', tSave: 'Saved', tLearn: (a, b) => `Always change “${a}” to “${b}”?`, learn: 'Remember', tLearned: 'Remembered and added to vocabulary', tBin: 'Moved to Trash', tFail: 'That didn’t work. Please try again',
  delH: 'Delete this meeting?', delP: n => `The transcript and audio of “${n}” will move to Trash.`, delB: 'Delete',
  trH: 'Turn on translation?', trP: 'Translation sends the text of the transcript to Groq. Audio is still transcribed on device only.', trB: 'Turn on',
  keyH: 'Groq key needed', keyP: 'Cloud transcription and translation use a Groq key, which is free to get.', keyGo: 'Add the key',
  usage: n => `${n} pieces translated today`, usageLow: 'Translation quota is almost used up', usageOut: t => 'Translation quota is used up for now' + (t ? `, back in about ${t}` : ''),
  starting: 'Getting ready, the first time takes a few seconds',

  sLead: 'Language, transcription, translation and vocabulary are right below Record.', done: 'Done', sLook: 'Appearance', sPal: 'Colours', sUi: 'Interface language',
  sRec: 'Recording', sKeep: 'Keep audio', sKeepH: 'From the next meeting. Transcripts are always kept', keep: {keep: 'Always', '30d': 'For 30 days', off: 'Never'},
  sCal: 'Name meetings from the calendar', sCalH: 'Also notes who was invited, for exports. Names you typed stay', cal: {on: 'On', off: 'Off'},
  sTrans: 'Transcription and translation', sKey: 'Groq key', sKeyH: 'Only for cloud transcription and translation', keyGet: 'Get one free', keyPh: 'Paste your key', keyHas: 'Saved in your keychain. Paste a new one to change it', keyB: 'Save and test', keyTest: 'Testing', keyOk: 'Ready to use',
  sZh: 'On-device Chinese model', sZhH: 'Pick multilingual if you often mix in English', zhm: {'breeze-q8': 'Chinese', 'large-v3-turbo-q8_0': 'Multilingual'},
  sCl: 'Cloud transcription', sClH: 'Only affects live transcription', clm: {'whisper-large-v3-turbo': 'Faster', 'whisper-large-v3': 'More accurate'},
  sModels: 'Speech models', models: {'small-q5_1': ['Basic', 'Built in, used until another one is downloaded'], 'breeze-q8': ['Chinese', '1.5 GB, best for Traditional Chinese'], 'large-v3-turbo-q8_0': ['Multilingual', '834 MB, for English, other languages and heavy mixing']},
  mOk: 'Ready', mGet: 'Download', mGoing: n => `Downloading ${n}%`, mFail: 'Download failed, you can try again', mReady: n => `${n} model is ready and will be used from the next meeting`, mFallback: 'A better model is still downloading, using the basic one for now',
  sFmt: 'Export format', sFmtH: 'Default when you save a file', fmt: {txt: 'Plain text (.txt)', md: 'Markdown (.md)'},
  sHelp: 'Help', hGuide: 'Show the guide again', hLogs: 'Show log files', hNotices: 'Third-party licences',

  bSys: 'Can’t hear this Mac’s audio, recording the microphone only. The other side won’t be in the transcript.', bSysS: 'Can’t hear this Mac, microphone only', bSysU: 'This Mac’s audio keeps cutting out. Parts of what the other side says are missing, so the transcript is unreliable.', bSysUS: 'This Mac’s audio keeps cutting out', gapFail: 'The last part was not transcribed', gapSkip: 'Fell behind, a few seconds were skipped', bSysB: 'Open System Settings', bQueue: n => `${n} pieces waiting to be transcribed, text will take longer to appear`, bUpdate: v => `Version ${v} is available`, bUpdateB: 'Download',

  obOf: (a, b) => `Step ${a} of ${b}`, obNext: 'Next', obPrev: 'Back', obGo: 'Get started',
  ob1: 'Welcome', ob1P: 'Meeting Transcriber records your microphone and your Mac’s audio together and turns them into text as you talk. It works for calls, in-person and hybrid meetings.', ob1Q: 'A few steps and you are set.',
  ob2: 'Allow recording', ob2P: 'Two permissions are needed. Press each button, then choose Allow in the macOS window.', ob2Tip: 'Headphones work best. With speakers, your microphone picks up the other side again and accuracy drops.',
  pSys: 'This Mac’s audio', pSysS: 'To hear the other side of a call. Audio only, your screen is never read.', pMic: 'Microphone', pMicS: 'To hear you, or a meeting in the room.', pOn: 'Allowed', pGo: 'Allow', pSet: 'Open System Settings',
  pSysNo: 'System audio recording is off. Open System Settings and turn on Meeting Transcriber under Screen & System Audio Recording.', pMicNo: 'The microphone is off. Turn on Meeting Transcriber in System Settings under Privacy & Security.', pAsk: 'Choose Allow in the macOS window', pBoth: 'Both permissions are on',
  ob3: 'Where to transcribe', ob3P: 'You can switch any time, right below Record.', obL: 'On device', obLS: 'Audio is never uploaded, good for sensitive meetings. Works right away; a better Chinese model (1.5 GB) downloads in the background.', obC: 'Cloud', obCS: 'Fastest. Audio is processed by Groq, needs internet and a free key.',
  ob4: 'All set', ob4P: 'Press Record for your first meeting. The window then steps aside and the time shows around the notch at the top of your screen. Move over it to pause, end or turn on captions, or drag it down to anywhere.',
  loc: 'Move the app to Applications first', locP: 'The app was opened straight from Downloads, so macOS runs it from a temporary place and permissions may not stick.', locS: ['Quit this app', 'Find Meeting Transcriber in Downloads', 'Drag it to Applications and open it from there'],
}};
const PALETTE_NAMES = {zh: {mist: '晨霧', peach: '蜜桃', sea: '海水', lilac: '薰衣草', pearl: '珍珠', mono: '黑白'},
                       en: {mist: 'Mist', peach: 'Peach', sea: 'Sea', lilac: 'Lavender', pearl: 'Pearl', mono: 'Mono'}};
const tx = (key, ...args) => { const v = TEXT[LANG][key]; return typeof v === 'function' ? v(...args) : v; };

/* Messages the server writes are Chinese. What has no entry here is shown as
   it came. [start of the message, English] */
const SERVER_TEXT = [
  ['雲端模式需要 Groq 金鑰', 'Cloud mode needs a Groq key. Add it in Settings, or switch to On device.'],
  ['找不到語音模型', 'The speech model is missing. Please reinstall the app.'],
  ['找不到音訊擷取元件', 'The audio component is missing. Please reinstall the app.'],
  ['已經在錄音中', 'Already recording.'],
  ['本機語音模型啟動失敗', 'The speech model could not start.'],
  ['無法使用麥克風', 'Can’t use the microphone. Allow Meeting Transcriber in System Settings.'],
  ['這場會議還在錄音', 'This meeting is still being recorded.'],
  ['這場會議還在轉錄最後一段', 'The last part is still being transcribed.'],
  ['這個檔案還在轉錄', 'This file is still being transcribed.'],
  ['這場會議正在重新轉錄', 'This meeting is being transcribed again.'],
  ['另一場會議正在重新轉錄', 'Another meeting is being transcribed again.'],
  ['這場會議沒有錄音檔', 'This meeting has no audio.'],
  ['無法移到垃圾桶', 'Could not move it to Trash.'],
  ['找不到這場會議', 'This meeting can’t be found.'],
  ['已經有一個模型正在下載', 'Another model is being downloaded.'],
  ['沒有收到檔案', 'No file was received.'],
  ['無法連線到 Groq', 'Can’t reach Groq. Check your internet connection.'],
  ['金鑰是空的', 'Paste a key first.'],
  ['金鑰無效', 'This key doesn’t work. Check that you copied all of it.'],
  ['驗證失敗', 'The key could not be checked.'],
  ['本機模式錄音中無法切換語言', 'The language can’t be changed while recording on device.'],
  ['視窗尚未就緒', 'The window isn’t ready yet. Please try again.'],
  ['⚠ 略過約', '⚠ A few seconds were skipped: transcription fell behind.'],
  ['⚠ 這一段轉錄失敗', '⚠ This part could not be transcribed.'],
  ['⚠ 檔案轉錄失敗', '⚠ This file could not be transcribed.'],
];
const said = msg => LANG === 'zh' ? msg : (SERVER_TEXT.find(([zh]) => String(msg).startsWith(zh)) || [0, msg])[1];
