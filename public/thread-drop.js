/* 跨会话线程引用：把侧栏会话拖进输入框，在光标处插入 sage-thread 引用。
   机制对齐 DeepSeek Harness v0.3.0-alpha.1 的 session drop（ui-reference/session-drop.ts）：
   - 源：侧栏历史行 a[href^="/thread/"] 设 draggable，dragstart 写入
     'application/x-sage-thread' 自定义类型（值是 thread id）。
   - 跟踪：文档级 dragstart 监听 → 对 composer 卡片做中心命中测试
     （elementsFromPoint，排除遮罩/抽屉挡住的场景）→ 记录在途拖拽。
   - 落点：body portal 渲染半透明覆盖层提示「释放以引用该会话」。
   - 落盘：drop → focus 恢复光标 → setRangeText 插入 mention → 手动派发
     input 事件（React 受控 textarea 同步 value）。
   服务端负责 mention 解析、owner 校验、考试模式禁用与有界投影；本文件
   只做输入路径，不携带任何越权能力（拖拽 payload 只有列表里可见的 id）。 */

(function () {
  "use strict";

  var DRAG_TYPE = "application/x-sage-thread";
  var dropState = { threadId: null, composer: null, zone: null };

  function composerCard() {
    return document.getElementById("message-composer");
  }

  function composerInput() {
    var composer = composerCard();
    return composer ? composer.querySelector("#chat-input") : null;
  }

  /* composer 卡片必须可见且可命中：移动抽屉打开时遮罩盖住 composer，
     elementsFromPoint 的中心点命中的是遮罩自身 → 命中测试自然失败。 */
  function composerHitTest() {
    var composer = composerCard();
    if (!composer) return false;
    var rect = composer.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    var center = document.elementsFromPoint(
      rect.left + rect.width / 2,
      rect.top + rect.height / 2
    );
    if (!center.length) return false;
    return center.some(function (el) {
      return el === composer || composer.contains(el);
    });
  }

  function ensureZone() {
    if (dropState.zone && dropState.zone.isConnected) return dropState.zone;
    var zone = document.createElement("div");
    zone.id = "eg-thread-drop-zone";
    zone.className = "eg-thread-drop-zone";
    zone.setAttribute("aria-hidden", "true");
    zone.innerHTML =
      '<span class="eg-thread-drop-hint">' +
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<path d="M3 15a4 4 0 0 0 4 4h9"/><path d="M13 8l4 4-4 4"/></svg>' +
      "释放以引用该会话</span>";
    var portal = document.getElementById("eg-composer-motion-portal");
    if (!portal) {
      portal = document.createElement("div");
      portal.id = "eg-thread-drop-portal";
      document.body.append(portal);
    }
    portal.append(zone);
    dropState.zone = zone;
    return zone;
  }

  function positionZone() {
    var zone = ensureZone();
    var composer = composerCard();
    if (!composer) return;
    var rect = composer.getBoundingClientRect();
    zone.style.left = rect.left + "px";
    zone.style.top = rect.top + "px";
    zone.style.width = rect.width + "px";
    zone.style.height = rect.height + "px";
  }

  function showZone() {
    positionZone();
    dropState.zone.classList.add("eg-thread-drop-active");
  }

  function hideZone() {
    if (dropState.zone) dropState.zone.classList.remove("eg-thread-drop-active");
  }

  function clearDrag() {
    dropState.threadId = null;
    dropState.composer = null;
    hideZone();
  }

  function threadIdFromLink(link) {
    var href = link.getAttribute("href") || "";
    if (href.indexOf("/thread/") !== 0) return null;
    var id = href.slice("/thread/".length);
    return id ? decodeURIComponent(id.split(/[?#]/)[0]) : null;
  }

  function titleFromLink(link) {
    var node = link.querySelector(".truncate, [class*='truncate']");
    var title = node ? node.textContent : link.textContent;
    return (title || "").replace(/\s+/g, " ").trim();
  }

  /* —— 侧栏行：dragstart 写入 thread id —— */
  function enhanceRow(link) {
    if (link.dataset.egThreadDragBound) return;
    link.dataset.egThreadDragBound = "1";
    link.setAttribute("draggable", "true");
    link.addEventListener("dragstart", function (event) {
      var threadId = threadIdFromLink(link);
      if (!threadId || !event.dataTransfer) return;
      // 同工作区 reorder 拖拽（Chainlit 原生会话拖拽排序若存在）不冲突：
      // 本类型独立命名空间；text/plain 兜底便于跨应用/降级环境。
      event.dataTransfer.setData(DRAG_TYPE, threadId);
      event.dataTransfer.setData("text/plain", titleFromLink(link));
      event.dataTransfer.effectAllowed = "copy";
    });
  }

  function enhanceSidebarRows() {
    document
      .querySelectorAll('a[href^="/thread/"]:not([data-eg-thread-drag-bound])')
      .forEach(enhanceRow);
  }

  /* —— 文档级拖拽跟踪：命中 composer 才显示落点 —— */
  function installTracking() {
    document.addEventListener("dragstart", function (event) {
      var types = event.dataTransfer && event.dataTransfer.types;
      if (!types || Array.prototype.indexOf.call(types, DRAG_TYPE) === -1) return;
      var threadId = null;
      try {
        threadId = event.dataTransfer.getData(DRAG_TYPE);
      } catch (_) {
        /* Firefox 在 dragstart 内读自定义类型可能抛错：留空，drop 时再读。 */
      }
      dropState.threadId = threadId || "__pending__";
      dropState.composer = composerHitTest() ? composerCard() : null;
      if (dropState.composer) showZone();
      /* dragover 期间持续跟随 composer 位置（会话切换/滚动场景）。 */
    }, true);

    document.addEventListener("dragover", function (event) {
      if (!dropState.threadId) return;
      var overComposer =
        event.target instanceof Node &&
        composerCard() &&
        composerCard().contains(event.target);
      if (overComposer || dropState.composer) {
        event.preventDefault(); // 允许 drop
        if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
        if (!dropState.zone || !dropState.zone.classList.contains("eg-thread-drop-active")) {
          if (composerHitTest()) {
            dropState.composer = composerCard();
            showZone();
          }
        }
      }
    });

    document.addEventListener("dragleave", function (event) {
      if (
        dropState.threadId &&
        event.target === document.documentElement
      ) {
        hideZone();
      }
    });

    function finish() {
      clearDrag();
    }
    document.addEventListener("drop", finish, true);
    document.addEventListener("dragend", finish, true);
    // 拖拽异常中断（dragend 丢失）兜底：松开鼠标即清理。
    document.addEventListener("mousemove", function (event) {
      if (dropState.threadId && event.buttons === 0) clearDrag();
    });
  }

  /* —— 落盘：在光标处插入 mention —— */
  function insertMention(threadId, label) {
    var input = composerInput();
    if (!input) return false;
    /* 与服务端 canonical 校验完全一致：base64url(UTF-8(thread_id))，
       去填充（对齐 thread_reference.encode_thread_reference_uri）。 */
    var payload = null;
    try {
      var bytes = new TextEncoder().encode(threadId);
      var binary = "";
      bytes.forEach(function (b) {
        binary += String.fromCharCode(b);
      });
      payload = btoa(binary)
        .replace(/\+/g, "-")
        .replace(/\//g, "_")
        .replace(/=+$/, "");
    } catch (_) {
      /* TextEncoder/btoa 不可用（极老浏览器）：放弃插入而不是发出服务端
         必然拒绝的畸形引用。 */
      return false;
    }
    var escapedLabel = label.replace(/[\\\]]/g, function (ch) {
      return "\\" + ch;
    });
    var mention = "@[" + escapedLabel + "](sage-thread:" + payload + ")";

    input.focus();
    var start = input.selectionStart;
    var end = input.selectionEnd;
    if (start === null || start === undefined) {
      start = end = input.value.length;
    }
    var before = input.value.slice(0, start);
    var after = input.value.slice(end);
    var pad = before && !/\s$/.test(before) ? " " : "";
    input.value = before + pad + mention + after;
    var caret = (before + pad + mention).length;
    input.setSelectionRange(caret, caret);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    return true;
  }

  function handleDrop(event) {
    var threadId = null;
    try {
      threadId = event.dataTransfer.getData(DRAG_TYPE);
    } catch (_) {
      threadId = null;
    }
    /* 先捕获 drop 时刻的 composer 引用再清理状态：clearDrag 会置空
       dropState.composer，顺序反了会让命中判断永远失败。 */
    var composer = composerCard();
    var overComposer =
      event.target instanceof Node && composer && composer.contains(event.target);
    var tracked = dropState.composer;
    clearDrag();
    if (!threadId) return;
    if (!overComposer && event.target !== tracked) return;
    event.preventDefault();
    var link = document.querySelector('a[href^="/thread/' + threadId + '"]');
    var label = link ? titleFromLink(link) : "会话";
    if (!insertMention(threadId, label || "会话")) return;
    /* 轻量视觉反馈：composer 短暂高亮（复用 custom.css 的动画类）。 */
    if (composer) {
      composer.classList.add("eg-thread-drop-flash");
      window.setTimeout(function () {
        composer.classList.remove("eg-thread-drop-flash");
      }, 600);
    }
  }

  function init() {
    enhanceSidebarRows();
    installTracking();
    document.addEventListener("drop", handleDrop, true);
    // 侧栏列表由 React 异步渲染/重渲染：用观察器持续补挂 draggable。
    new MutationObserver(enhanceSidebarRows).observe(document.body, {
      childList: true,
      subtree: true,
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }
})();
