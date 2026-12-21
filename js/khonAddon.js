// ============================================================
// KHON168 • Addon Chọn Khung Giao Diện Widget
// Ghi URL khung Widget đã chọn trên web vào $persistentStore
// để forceGold.js áp dụng vào widget_frame_event.url.
// ============================================================
(function () {
  try {
    var frameUrl = "";
    if (typeof $argument === "string" && $argument.trim()) {
      frameUrl = $argument.trim();
    }
    if (typeof $persistentStore !== "undefined") {
      $persistentStore.write(frameUrl, "khon_widget_frame_url");
    }
  } catch (e) {}
  $done({});
})();
