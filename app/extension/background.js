// FreeDL 浏览器扩展：把链接转给本机 127.0.0.1:8765 的下载服务
const API = "http://127.0.0.1:8765/api/download";

async function send(url, opts) {
  const res = await fetch(API, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ urls: [url], opts: opts || {} }),
  });
  return res.json();
}

function notify(title, message) {
  try {
    chrome.notifications.create({
      type: "basic",
      iconUrl: "icon128.png",
      title,
      message,
    });
  } catch (e) {
    /* 通知不可用就算了 */
  }
}

// 右键菜单：链接 / 页面
chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: "freedl-link",
    title: "用 FreeDL 下载此链接",
    contexts: ["link"],
  });
  chrome.contextMenus.create({
    id: "freedl-page",
    title: "用 FreeDL 下载此页面",
    contexts: ["page", "video", "audio"],
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const url = info.linkUrl || info.srcUrl || (tab && tab.url) || "";
  if (!/^https?:/i.test(url)) return notify("FreeDL", "这个链接不支持：" + url);
  try {
    await send(url);
    notify("已交给 FreeDL", url.slice(0, 80));
  } catch (e) {
    notify("FreeDL 未运行", "请先双击桌面 FreeDL 图标");
  }
});

// 点工具栏图标：下载当前标签页
chrome.action.onClicked.addListener(async (tab) => {
  const url = (tab && tab.url) || "";
  if (!/^https?:/i.test(url)) return notify("FreeDL", "这个页面不能下载");
  try {
    await send(url);
    notify("已交给 FreeDL", url.slice(0, 80));
  } catch (e) {
    notify("FreeDL 未运行", "请先双击桌面 FreeDL 图标");
  }
});

// 可选：接管浏览器里所有下载（默认关闭）
chrome.downloads.onCreated.addListener(async (item) => {
  const { intercept } = await chrome.storage.local.get("intercept");
  if (!intercept) return;
  const url = item.url || item.finalUrl || "";
  if (!/^https?:/i.test(url)) return;
  if (item.byExtensionId === chrome.runtime.id) return;
  if (item.filename && /freedl/i.test(item.filename)) return;
  try {
    chrome.downloads.cancel(item.id);
    chrome.downloads.erase({ id: item.id });
    await send(url);
    notify("已转给 FreeDL", url.slice(0, 80));
  } catch (e) {
    /* 失败就让浏览器自己继续 */
  }
});
