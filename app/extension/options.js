const cb = document.getElementById("intercept");
const state = document.getElementById("state");

chrome.storage.local.get("intercept").then((r) => {
  cb.checked = !!r.intercept;
});

cb.addEventListener("change", async () => {
  await chrome.storage.local.set({ intercept: cb.checked });
  state.textContent = cb.checked ? "已接管：浏览器下载会转给 FreeDL" : "已关闭接管";
});

// 探测本机 FreeDL 是否在跑
fetch("http://127.0.0.1:8765/api/config")
  .then((r) => r.json())
  .then((c) => {
    state.textContent = `FreeDL 在线 · yt-dlp ${c._version || "?"} · 保存到 ${c.download_dir}`;
  })
  .catch(() => {
    state.textContent = "连不上 FreeDL，请先双击桌面上的 FreeDL 图标";
    state.style.color = "#ff5c6c";
  });
