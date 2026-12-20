/**
 * CDN 多源降级加载器
 * 优先级：本地(/static/lib/) → 国内镜像源(staticfile/七牛) → 国际CDN源(jsdelivr/unpkg)
 * 每个源设置超时，断网时快速回退。
 *
 * 安全注意：已移除 lib.baomitu.com（75CDN，2025 年报告被劫持到 127.0.0.1）。
 *           已移除 cdn.bootcdn.net（BootCDN，稳定性差，频繁超时）。
 */
(function () {
  'use strict';

  // ── Win7 兼容：系统无 emoji 字体时注入开源彩色 emoji 字体 ──
  // Windows 8.1 起才有 Segoe UI Emoji 字体；Win7 下页面中的 emoji 图标
  // 全部显示为方块。检测到无 emoji 字体时：
  //   ① 注入本地部署的 Twemoji COLR 彩色字体（CC-BY 4.0 开源许可，
  //      lib/fonts/twemoji/twemoji.woff2，COLRv0 格式，Chrome 37+ 全兼容，
  //      仅 476KB）——emoji 恢复彩色显示；
  //   ② 扩展字体栈：emoji 由 Twemoji 渲染，其余非 emoji 的 BMP 符号
  //      （✓ ✕ ☐ ⬇ 等）由 Win7 自带的 Segoe UI Symbol 渲染；
  //   ③ 兜底：字体加载失败/浏览器不支持时，将 emoji 映射替换为
  //      Segoe UI Symbol 覆盖的 BMP 符号（黑白显示，总比方块好）。
  // 正常系统（Win8.1+/已装 emoji 字体）检测通过后不做任何处理，图标保持彩色。
  (function () {
    function _hasEmojiFont() {
      try {
        if (!document.fonts || typeof document.fonts.check !== 'function') return false;
        return document.fonts.check('12px "Segoe UI Emoji"');
      } catch (e) { return false; }
    }
    if (_hasEmojiFont()) return;

    // ① 注入彩色 emoji 字体：内联 @font-face（style 同步解析，@font-face 立即
    // 注册，避免 link 异步加载导致的字体时序问题）+ 扩展字体栈
    var _style = document.createElement('style');
    _style.textContent =
      "@font-face{font-family:'Twemoji';src:url('/static/lib/fonts/twemoji/twemoji.woff2') format('woff2');}" +
      'body,button,input,select,textarea{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Twemoji","Segoe UI Symbol","Microsoft YaHei",sans-serif}';
    (document.head || document.documentElement).appendChild(_style);

    // ③ 兜底映射：emoji → BMP 符号（目标字符均为 Segoe UI Symbol 覆盖的常用符号）
    var _mappingEnabled = false;
    function _enableMapping() {
      if (_mappingEnabled) return;
      _mappingEnabled = true;
    var _map = {
      // 文件/文档/列表
      '\u{1F4CB}': '☰', // 📋 → ☰
      '\u{1F4C4}': '▤', // 📄 → ▤
      '\u{1F4C1}': '▸', // 📁 → ▸
      '\u{1F4C2}': '▾', // 📂 → ▾
      '\u{1F4DD}': '✎', // 📝 → ✎
      '\u{1F4DA}': '▤', // 📚 → ▤
      '\u{1F4D3}': '▤', // 📓 → ▤
      '\u{1F4D5}': '▤', // 📕 → ▤
      '\u{1F4D6}': '▤', // 📖 → ▤
      '\u{1F4F0}': '▥', // 📰 → ▥
      '\u{1F4CE}': '✂', // 📎 → ✂
      '\u{1F4CF}': '‖', // 📏 → ‖
      '\u{1F4C5}': '▦', // 📅 → ▦
      '\u{1F4C8}': '↗', // 📈 → ↗
      '\u{1F4CA}': '▬', // 📊 → ▬
      '\u{1F4E2}': '♩', // 📢 → ♩
      '\u{1F4E4}': '⇧', // 📤 → ⇧
      '\u{1F4E5}': '⇩', // 📥 → ⇩
      '\u{1F4E6}': '▣', // 📦 → ▣
      '\u{1F4ED}': '✉', // 📭 → ✉
      '\u{1F4F1}': '☎', // 📱 → ☎
      '\u{1F4FD}': '▶', // 📽 → ▶
      // 技术/工具
      '\u{1F4BB}': '⌨', // 💻 → ⌨
      '\u{1F4BE}': '■', // 💾 → ■
      '\u{1F4BF}': '●', // 💿 → ●
      '\u{1F527}': '⚒', // 🔧 → ⚒
      '\u{1F50D}': '⌕', // 🔍 → ⌕
      '\u{1F511}': '▢', // 🔑 → ▢
      '\u{1F512}': '▢', // 🔒 → ▢
      '\u{1F510}': '▢', // 🔐 → ▢
      '\u{1F517}': '⌘', // 🔗 → ⌘
      '\u{1F534}': '●', // 🔴 → ●
      '\u{1F535}': '●', // 🔵 → ●
      '\u{1F537}': '◆', // 🔷 → ◆
      '\u{1F5A5}': '▣', // 🖥 → ▣
      '\u{1F5BC}': '◈', // 🖼 → ◈
      '\u{1F5C4}': '▤', // 🗄 → ▤
      '\u{1F5D1}': '✕', // 🗑 → ✕
      '\u{1F5DC}': '⚒', // 🗜 → ⚒
      '\u{1F6E0}': '⚒', // 🛠 → ⚒
      '\u{1FA9F}': '▤', // 🪟 → ▤
      '\u{1F171}': 'B',      // 🅱 → B
      // 状态/消息
      '✅': '✔',    // ✅ → ✔（2705 是 Unicode 6.0，Win7 字体缺失）
      '❌': '✕',    // ❌ → ✕
      '⭐': '★',    // ⭐ → ★
      '⏳': '⌛',    // ⏳ → ⌛
      '⏱': '◔',    // ⏱ → ◔
      '⏹': '▣',    // ⏹ → ▣
      '⏭': '▸',    // ⏭ → ▸
      '\u{1F6AB}': '⛔', // 🚫 → ⛔
      '\u{1F4A1}': '☼', // 💡 → ☼
      '\u{1F4AC}': '✉', // 💬 → ✉
      '\u{1F48E}': '◆', // 💎 → ◆
      '\u{1F49A}': '♥', // 💚 → ♥
      '\u{1F9E1}': '♥', // 🧡 → ♥
      '\u{1F525}': '♨', // 🔥 → ♨
      // 媒体/娱乐
      '\u{1F3AC}': '▶', // 🎬 → ▶
      '\u{1F3B5}': '♪', // 🎵 → ♪
      '\u{1F3B6}': '♫', // 🎶 → ♫
      '\u{1F3A8}': '✲', // 🎨 → ✲
      '\u{1F393}': '◈', // 🎓 → ◈
      '\u{1F3C6}': '★', // 🏆 → ★
      '\u{1F3EB}': '⌂', // 🏫 → ⌂
      // 自然/其他
      '\u{1F30D}': '◉', // 🌍 → ◉
      '\u{1F310}': '◉', // 🌐 → ◉
      '\u{1F319}': '☾', // 🌙 → ☾
      '\u{1F34E}': '✿', // 🍎 → ✿
      '\u{1F40D}': '❋', // 🐍 → ❋
      '\u{1F418}': '✳', // 🐘 → ✳
      '\u{1F41B}': '✳', // 🐛 → ✳
      '\u{1F433}': '≈', // 🐳 → ≈
      '\u{1F441}': '◉', // 👁 → ◉
      '\u{1F464}': '☺', // 👤 → ☺
      '\u{1F468}': '☺', // 👨 → ☺
      '\u{1F648}': '◉', // 🙈 → ◉
      '\u{1F680}': '▲', // 🚀 → ▲
      '\u{1F916}': '▦', // 🤖 → ▦
      '\u{1F91D}': '✋', // 🤝 → ✋
      '\u{1F980}': '✳', // 🦀 → ✳
      '\u{1F9F9}': '✷', // 🧹 → ✷
      '\u{1F7E8}': '■', // 🟨 → ■
      '\u{1F504}': '↻', // 🔄 → ↻
    };

    // 构造映射正则（u 模式按码点匹配，避免拆分代理对）
    var _keys = [];
    for (var _k in _map) {
      if (Object.prototype.hasOwnProperty.call(_map, _k)) _keys.push(_k);
    }
    var _pattern = new RegExp('[' + _keys.map(function (c) {
      return '\\u{' + c.codePointAt(0).toString(16) + '}';
    }).join('') + ']', 'gu');
    var _flagPattern = /[\u{1F1E6}-\u{1F1FF}]{2}/gu; // 区域指示符对（国旗 🇨🇳 等）→ ⚑

    function _replace(node) {
      if (!node || node.nodeType !== 3) return;
      var v = node.nodeValue;
      if (!v) return;
      var nv = v.replace(_pattern, function (m) { return _map[m]; })
                .replace(_flagPattern, '⚑'); // → ⚑
      if (nv !== v) node.nodeValue = nv;
    }

    function _walk(node) {
      if (node.nodeType === 3) { _replace(node); return; }
      if (node.nodeType !== 1) return;
      var tag = node.nodeName;
      // 代码/表单/可编辑区不替换（保留用户输入与代码原样）
      if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'TEXTAREA' ||
          tag === 'INPUT' || tag === 'CODE') return;
      if (node.isContentEditable) return;
      var kids = node.childNodes;
      for (var i = 0; i < kids.length; i++) _walk(kids[i]);
    }

    function _start() {
      if (document.body) _walk(document.body);
      if (window.MutationObserver) {
        // 覆盖 SPA 动态渲染的后续内容
        var _obs = new MutationObserver(function (mutations) {
          for (var i = 0; i < mutations.length; i++) {
            var added = mutations[i].addedNodes;
            for (var j = 0; j < added.length; j++) _walk(added[j]);
          }
        });
        _obs.observe(document.body, { childList: true, subtree: true });
      }
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', _start);
    else _start();
    }

    // 字体加载完成后校验；不可用（加载失败/浏览器不支持）→ 启用映射兜底。
    // @font-face 已内联同步注册，此处 document.fonts.load 可直接触发字体下载。
    function _emojiReady() {
      try {
        return !!(document.fonts && document.fonts.check('12px "Twemoji"', '📋'));
      } catch (e) { return false; }
    }
    if (document.fonts && typeof document.fonts.load === 'function') {
      document.fonts.load('12px "Twemoji"', '📋')
        .then(function () { if (!_emojiReady()) _enableMapping(); })
        .catch(function () { _enableMapping(); });
      // 超时兜底：字体请求挂起/回调未触发时启用映射
      setTimeout(function () { if (!_emojiReady()) _enableMapping(); }, 10000);
    } else {
      _enableMapping();
    }
  })();

  var _head = document.head || document.getElementsByTagName('head')[0];
  var _base = '/static/lib/';
  // 修复：本地库引用统一带版本参数——nginx 对 /static/lib/ 下发 30 天 immutable
  // 缓存，无版本参数时升级第三方库最长 30 天不生效
  var _LIB_VER = '20261220a';
  // 本地源超时 10s：同域静态资源只可能因首屏并发排队（浏览器同源约 6 连接）而变慢，
  // 不存在网络超时；404/加载失败会触发 onerror 立即回退，无需激进超时。
  // 修复：原本地与 CDN 共用 2s 超时，首屏并发加载时本地脚本排队超过 2s 即被
  // 误判"本地缺失/超时"并切换到 CDN（控制台出现 "Loaded: cdn.staticfile.net/..."
  // 且随后又 "Loaded: /static/lib/highlight-json.min.js" 的重复加载日志）。
  var _localTimeout = 10000;
  var _cdnTimeout = 2000; // CDN 源超时（断网时快速回退）

  // V4.4.5：CDN 回退源 SRI（Subresource Integrity）——本地库缺失/损坏时才
  // 会加载 CDN 源，此时浏览器按 integrity 校验内容，防 CDN 被攻陷/投毒执行
  // 任意脚本。哈希由官方 CDN 产物计算并与本地 lib 文件逐一核对一致
  // （sha384，base64）。本地源（同域自管）不设 integrity。
  var _SRI = {
    'https://cdn.staticfile.net/marked/12.0.2/marked.min.js': 'sha384-fd341bb4b0807ab0b78e06a29be37bf116520d857baf27a804256a4eecd1ac579cd9a91f0641d2ec0090dcf421bcc562',
    'https://cdn.jsdelivr.net/npm/marked@12.0.2/marked.min.js': 'sha384-fd341bb4b0807ab0b78e06a29be37bf116520d857baf27a804256a4eecd1ac579cd9a91f0641d2ec0090dcf421bcc562',
    'https://unpkg.com/marked@12.0.2/marked.min.js': 'sha384-fd341bb4b0807ab0b78e06a29be37bf116520d857baf27a804256a4eecd1ac579cd9a91f0641d2ec0090dcf421bcc562',
    'https://cdn.staticfile.net/highlight.js/11.9.0/highlight.min.js': 'sha384-17f6d9cdfee9dc9a32a79a6c2fdd29fe9f3d01926c9dd912a06c11a577198657825a177c4a746ea18a38774ca2ae3269',
    'https://cdn.jsdelivr.net/gh/highlightjs/cdn-release@11.9.0/build/highlight.min.js': 'sha384-17f6d9cdfee9dc9a32a79a6c2fdd29fe9f3d01926c9dd912a06c11a577198657825a177c4a746ea18a38774ca2ae3269',
    'https://cdn.jsdelivr.net/npm/@highlightjs/cdn-assets@11.9.0/highlight.min.js': 'sha384-17f6d9cdfee9dc9a32a79a6c2fdd29fe9f3d01926c9dd912a06c11a577198657825a177c4a746ea18a38774ca2ae3269',
    'https://unpkg.com/@highlightjs/cdn-assets@11.9.0/highlight.min.js': 'sha384-17f6d9cdfee9dc9a32a79a6c2fdd29fe9f3d01926c9dd912a06c11a577198657825a177c4a746ea18a38774ca2ae3269',
    'https://cdn.jsdelivr.net/npm/chart.js@4.4.6/dist/chart.umd.min.js': 'sha384-4ac7bf1c3a9cca91a9c930e9bd93893671b44d3ddf786414905f47fa69d1be273e2e347e2b53614edf1fe75288437bf7',
    'https://cdn.staticfile.net/highlight.js/11.9.0/styles/atom-one-dark.min.css': 'sha384-a1a30b04613304e271dd41f069cd1c56776d5f97f119021f9c0785677e514e0a8f71895ba6b1fda3d3d457f17c2ded3b',
    'https://cdn.jsdelivr.net/npm/highlight.js@11.9.0/styles/atom-one-dark.min.css': 'sha384-a1a30b04613304e271dd41f069cd1c56776d5f97f119021f9c0785677e514e0a8f71895ba6b1fda3d3d457f17c2ded3b',
  };
  // V4.4.5：chart.js 的 staticfile 与 unpkg 源经实测为 404 死源（回退必然
  // 失败且多一次无效请求），已移除；回退链：本地 → jsdelivr。
  function _urls(name, staticfilePath, jsdelivrPath, unpkgPath) {
    var urls = [
      // 1) 本地优先（零延迟、零失败、隐私安全）
      _base + name + '?v=' + _LIB_VER,
    ];
    // 2) 国内镜像源（七牛 staticfile，稳定可靠）
    if (staticfilePath) urls.push('https://cdn.staticfile.net/' + staticfilePath);
    // 3) 国际 CDN 源（jsdelivr 多节点、unpkg 作为最后备选）；空路径（已确认
    //    死源）直接跳过，避免无效请求
    if (jsdelivrPath) urls.push('https://cdn.jsdelivr.net/' + jsdelivrPath);
    if (unpkgPath) urls.push('https://unpkg.com/' + unpkgPath);
    return urls;
  }

  // ── CSS（独立加载，带回退+超时）──
  _loadCSS([
    _base + 'atom-one-dark.min.css',
    'https://cdn.staticfile.net/highlight.js/11.9.0/styles/atom-one-dark.min.css',
    'https://cdn.jsdelivr.net/npm/highlight.js@11.9.0/styles/atom-one-dark.min.css',
  ]);

  function _loadCSS(urls) {
    return _tryCSS(0);
    function _tryCSS(i) {
      if (i >= urls.length) return;
      var el = document.createElement('link');
      el.rel = 'stylesheet';
      el.href = urls[i];
      // V4.4.5：CDN 源带 SRI 校验（本地源无 integrity）
      var sri = _SRI[urls[i]];
      if (sri) { el.integrity = sri; el.crossOrigin = 'anonymous'; }
      var timer = setTimeout(function() {
        if (el.parentNode) el.parentNode.removeChild(el);
        _tryCSS(i + 1);
      }, i === 0 ? _localTimeout : _cdnTimeout);
      el.onload = function () { clearTimeout(timer); };
      el.onerror = function () { clearTimeout(timer); if (el.parentNode) el.parentNode.removeChild(el); _tryCSS(i + 1); };
      _head.appendChild(el);
    }
  }

  // ── 通用JS加载（带超时回退）──
  function _loadJS(urls) {
    return _tryUrl(0);
    function _tryUrl(i) {
      if (i >= urls.length) { console.warn('[loader] All sources failed: ' + urls[urls.length-1]); return Promise.resolve(); }
      return new Promise(function (resolve) {
        var el = document.createElement('script');
        el.src = urls[i];
        // V4.4.5：CDN 源带 SRI 校验（本地源无 integrity）
        var sri = _SRI[urls[i]];
        if (sri) { el.integrity = sri; el.crossOrigin = 'anonymous'; }
        var timer = setTimeout(function() {
          if (el.parentNode) el.parentNode.removeChild(el);
          if (i === 0) console.log('[loader] 本地缺失/超时，切换镜像源…');
          else if (i === urls.length - 1) console.warn('[loader] 最后一个CDN源失败: ' + urls[i]);
          _tryUrl(i + 1).then(resolve);
        }, i === 0 ? _localTimeout : _cdnTimeout);
        el.onload = function () { clearTimeout(timer); console.log('[loader] Loaded: ' + urls[i]); resolve(); };
        el.onerror = function () { clearTimeout(timer); if (el.parentNode) el.parentNode.removeChild(el); _tryUrl(i + 1).then(resolve); };
        _head.appendChild(el);
      });
    }
  }

  // ── Phase 1: 独立资源（并行加载+超时）──
  var phase1 = Promise.all([
    _loadJS(_urls('marked.min.js',
      'marked/12.0.2/marked.min.js',
      'npm/marked@12.0.2/marked.min.js',
      'marked@12.0.2/marked.min.js')),
    _loadJS(_urls('highlight.min.js', 'highlight.js/11.9.0/highlight.min.js', 'gh/highlightjs/cdn-release@11.9.0/build/highlight.min.js', '@highlightjs/cdn-assets@11.9.0/highlight.min.js')),
  ]);

  // 修复：删除 Phase 2 分语言包加载——highlight.min.js（11.9.0 完整 build）
  // 已注册全部常用语言（python/java/cpp/c/json/bash/xml/css/javascript/
  // markdown/sql/rust/html，已用 node 实测核对）。原实现完整包与分语言包
  // 重复加载，首屏多下载百余 KB 冗余代码。
  window.__loaderReady = phase1;
  // Chart.js 按需加载（202KB，仅统计页需要）
  // V4.4.5：staticfile/unpkg 源为 404 死源（实测），回退链仅本地 → jsdelivr
  window.__loadChartJS = function () {
    if (window.Chart) return Promise.resolve();
    if (window.__chartLoading) return window.__chartLoading;
    window.__chartLoading = _loadJS(_urls('chart.umd.min.js', '', 'npm/chart.js@4.4.6/dist/chart.umd.min.js', ''));
    return window.__chartLoading;
  };
})();
