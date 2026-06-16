/* 轻量 i18n：中文默认，可切英文。 */
(function () {
  const STRINGS = {
    zh: {
      brand: "视频字幕翻译",
      urlPlaceholder: "视频链接，或本地视频文件路径（如 E:\\videos\\demo.mp4）",
      urlTitle: "可输入：① 在线视频链接（YouTube/B站等）；② 本地视频/音频文件的完整路径（mp4/mkv/mov/webm/mp3/m4a 等）。也可点「选择文件」上传。",
      load: "加载",
      pickFile: "选择文件",
      pickFileTitle: "选择本地视频/音频文件",
      viewBoth: "双语",
      viewSource: "原文",
      viewTarget: "中文",
      settingsTitle: "翻译设置",
      themeTitle: "切换主题",
      fontSize: "字号",
      playbackSpeed: "倍速",
      emptyHint: "粘贴视频链接并点击「加载」开始",
      emptyTip: "视频下载后即可播放，字幕边播边出",
      placeholderHint: "请加载视频文件或链接",
      settingsModalTitle: "翻译模型设置",
      settingsHint: "在面板配置 Base URL、API Key 与模型（本地保存）；留空时回退 .env。",
      cfgBaseUrl: "Base URL",
      cfgApiKey: "API Key",
      cfgApiKeyNote: "留空保留已保存的 Key",
      cfgModel: "模型",
      cfgTemperature: "Temperature",
      cfgMaxTokens: "Max tokens",
      cfgBatchSize: "Batch size",
      settingsReset: "恢复默认",
      settingsCancel: "取消",
      settingsSave: "保存",
      // 动态文案
      statusQueued: "排队中…",
      statusDownloading: "正在进行视频下载，进度 {pct}%",
      statusTranscoding: "正在进行视频转码，进度 {pct}%",
      statusReady: "视频已就绪，可播放",
      statusTranscribingInit: "正在分析音频，准备转录…",
      statusSubtitle: "正在处理字幕，进度：转录 {tDone}/{tTotal} 段，翻译 {nDone}/{nTotal} 段，前 {readyMin} 分钟已就绪",
      statusGeneric: "正在进行{phase}，进度 {pct}%",
      statusDone: "完成 · 共 {n} 段字幕",
      statusError: "出错：{msg}",
      pendingTranslate: "（翻译中…）",
      submitting: "正在提交…",
      uploading: "正在上传文件…",
      submitFailed: "提交失败：{msg}",
      disconnected: "连接中断，正在重试…",
      noStt: "未配置云端 STT，无法转录。请在 ⚙ 设置或 .env 中配置。",
      saveOk: "已保存",
      saveFailed: "保存失败：{msg}",
      resetOk: "已重置",
      modelRequired: "请填写模型名",
      baseUrlRequired: "请填写 Base URL",
      apiKeyRequired: "请填写 API Key",
    },
    en: {
      brand: "Video Subtitle Translator",
      urlPlaceholder: "Video link, or local video file path (e.g. E:\\videos\\demo.mp4)",
      urlTitle: "Enter: (1) an online video link (YouTube/Bilibili, etc.); or (2) the full path to a local video/audio file (mp4/mkv/mov/webm/mp3/m4a, etc.). You can also click \u00abChoose file\u00bb to upload.",
      load: "Load",
      pickFile: "Choose file",
      pickFileTitle: "Choose a local video/audio file",
      viewBoth: "Bilingual",
      viewSource: "Source",
      viewTarget: "Chinese",
      settingsTitle: "Translation settings",
      themeTitle: "Toggle theme",
      fontSize: "Size",
      playbackSpeed: "Speed",
      emptyHint: "Paste a video link and click \u00abLoad\u00bb to start",
      emptyTip: "Plays right after download; captions stream in while playing",
      placeholderHint: "Please load a video file or link",
      settingsModalTitle: "Translation model settings",
      settingsHint: "Set Base URL, API Key and model here (saved locally); falls back to .env when empty.",
      cfgBaseUrl: "Base URL",
      cfgApiKey: "API Key",
      cfgApiKeyNote: "Leave blank to keep the saved key",
      cfgModel: "Model",
      cfgTemperature: "Temperature",
      cfgMaxTokens: "Max tokens",
      cfgBatchSize: "Batch size",
      settingsReset: "Reset defaults",
      settingsCancel: "Cancel",
      settingsSave: "Save",
      statusQueued: "Queued…",
      statusDownloading: "Downloading video, progress {pct}%",
      statusTranscoding: "Transcoding video, progress {pct}%",
      statusReady: "Video ready to play",
      statusTranscribingInit: "Analyzing audio, preparing transcription…",
      statusSubtitle: "Processing captions — transcribe {tDone}/{tTotal}, translate {nDone}/{nTotal}, first {readyMin} min ready",
      statusGeneric: "Processing {phase}, progress {pct}%",
      statusDone: "Done · {n} caption segments",
      statusError: "Error: {msg}",
      pendingTranslate: "(translating…)",
      submitting: "Submitting…",
      uploading: "Uploading file…",
      submitFailed: "Submit failed: {msg}",
      disconnected: "Connection lost, retrying…",
      noStt: "Cloud STT not configured. Set it in \u2699 Settings or .env.",
      saveOk: "Saved",
      saveFailed: "Save failed: {msg}",
      resetOk: "Reset",
      modelRequired: "Model is required",
      baseUrlRequired: "Base URL is required",
      apiKeyRequired: "API Key is required",
    },
  };

  let locale = localStorage.getItem("vt_locale") || "zh";

  function t(key, params) {
    const s = (STRINGS[locale] && STRINGS[locale][key]) || (STRINGS.zh[key]) || key;
    if (!params) return s;
    return s.replace(/\{(\w+)\}/g, (_, k) => (params[k] != null ? params[k] : `{${k}}`));
  }

  function setLocale(l) {
    locale = STRINGS[l] ? l : "zh";
    localStorage.setItem("vt_locale", locale);
    document.documentElement.lang = locale;
  }

  function getLocale() { return locale; }

  function applyPageI18n() {
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      el.textContent = t(el.getAttribute("data-i18n"));
    });
    document.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
      el.placeholder = t(el.getAttribute("data-i18n-placeholder"));
    });
    document.querySelectorAll("[data-i18n-title]").forEach((el) => {
      el.title = t(el.getAttribute("data-i18n-title"));
    });
  }

  window.I18n = { t, setLocale, getLocale, applyPageI18n };
})();
