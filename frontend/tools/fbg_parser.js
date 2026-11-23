/*
 * 填空题作业 JSON 生成器 — PDF 解析核心（纯函数，浏览器/Node 通用）。
 *
 * 输入为 PDF.js getTextContent() 的 items（{str, transform, width, height, hasEOL}），
 * 输出为题目块 / 答案表行 / manifest 作业对象。
 *
 * 坐标约定：PDF.js transform[4]=x（基线起点），transform[5]=y（基线，向下递减），
 * fontSize ≈ hypot(transform[2], transform[3])。
 *
 * 题库 PDF 结构（宿迁市文昌高级中学 Python 真题巩固练习）：
 *   - 每题以【第 N 题】开头；题面段落 + 程序代码（代码含 ①②③ 填空标记）；
 *   - 文件夹号出现在「打开“N”文件夹」或路径「…\91”文件夹」中；
 *   - 程序文件名出现在「程序文件“C2-6.py”」中。
 * 答案 PDF 结构：三列表格 文件夹 | 考察内容 | 答案(①②③ 三个子列)；
 *   - 文件夹号为行锚（行首数字，x≈84）；一空多行 = 多组可接受答案；
 *   - 长公式可能跨行折行（括号不闭合），需合并为一行。
 */
(function (root) {
  'use strict';

  var MARKERS = ['①', '②', '③', '④', '⑤', '⑥', '⑦', '⑧', '⑨', '⑩'];
  var MARKER_RE = /[①②③④⑤⑥⑦⑧⑨⑩]/g;

  // ── 基础工具 ────────────────────────────────────────────────────────────

  function itemX(it) { return it.transform ? it.transform[4] : (it.x || 0); }
  function itemY(it) { return it.transform ? it.transform[5] : (it.y || 0); }
  function itemFS(it) {
    if (it.transform) {
      var fs = Math.hypot(it.transform[2], it.transform[3]);
      if (fs > 0.5) return fs;
    }
    return it.height || 10;
  }

  /** 判断文本是否包含 CJK 字符 */
  function hasCJK(s) { return /[一-鿿　-〿＀-￯]/.test(s); }

  // ── items → 行 ─────────────────────────────────────────────────────────

  /**
   * 将一页的 text items 聚合成行（按 y 基线聚类 + hasEOL 断行提示），
   * 行内按 x 排序并以水平间距规则补空格（还原 PDF 中丢失的关键词空格）。
   * 返回 [{text, y, x0, items:[{str,x,w,fs}]}]，自上而下。
   */
  function itemsToLines(items) {
    var valid = [];
    for (var i = 0; i < items.length; i++) {
      var it = items[i];
      // 本 PDF 每行行首有一个空 str 且带 hasEOL 的 item——必须整体丢弃，
      // 否则它会插进同基线的 items 中间，把一行错误地截断成两行
      if (!it || typeof it.str !== 'string' || it.str.trim() === '') continue;
      valid.push({
        str: it.str,
        x: itemX(it),
        y: itemY(it),
        w: typeof it.width === 'number' ? it.width : it.str.length * itemFS(it) * 0.5,
        fs: itemFS(it),
      });
    }
    if (!valid.length) return [];
    // y 降序（自上而下），同基线按 x 升序
    valid.sort(function (a, b) { return (b.y - a.y) || (a.x - b.x); });

    var lines = [];
    var cur = null; // {y, items:[]}
    for (var k = 0; k < valid.length; k++) {
      var t = valid[k];
      var tol = Math.max(2.2, t.fs * 0.5);
      if (!cur || t.y < cur.y - tol) {
        cur = { y: t.y, items: [] };
        lines.push(cur);
      }
      cur.items.push(t);
    }
    // 行内组装
    var out = [];
    for (var L = 0; L < lines.length; L++) {
      var arr = lines[L].items.slice().sort(function (a, b) { return a.x - b.x; });
      var text = '';
      var prevEnd = null;
      for (var m = 0; m < arr.length; m++) {
        var u = arr[m];
        var s = u.str;
        if (s.trim() === '') { // 纯空格 item：只推进游标
          if (prevEnd !== null) prevEnd = u.x + u.w;
          continue;
        }
        if (prevEnd !== null) {
          var gap = u.x - prevEnd;
          if (gap > 0.22 * u.fs) text += ' ';
        }
        text += s;
        prevEnd = u.x + u.w;
      }
      text = text.replace(/\s+$/g, '');
      if (text) out.push({ text: text, y: lines[L].y, x0: arr[0].x, items: arr });
    }
    return out;
  }

  // ── 题库 PDF 解析 ───────────────────────────────────────────────────────

  var Q_HEAD_RE = /【\s*第\s*(\d+)\s*题\s*】/;
  // 「文件夹」三字常被排版拆开（文 件 夹 / 文件\n夹 / 文\n件夹）——字符间允许空白
  var FOLDER_RE = /(\d{1,4})\s*[“”"']?\s*(?:个)?文\s*件\s*夹/g;
  // 备用文件夹模式（按优先级）：
  //   考生文件＼151”文件 | 完整路径 \232\xxx.py | 引号数字在「打开」前 | 引号数字在「文件夹」前
  //   （最后者跨公式行兜底，如“369”…公式…文件夹，仅在前三模式全部落空时才会启用）
  var FOLDER_EXAMFILE_RE = /[＼\\]\s*(\d{1,4})\s*[”"]?\s*文件/g;
  var FOLDER_PATH_RE = /[＼\\](\d{1,4})[＼\\/][^\s＼\\/]*\.(?:py|c|cpp|txt)/gi;
  var FOLDER_QUOTED_RE = /[“"](\d{1,4})[”"][\s\S]{0,45}?打开/g;
  var FOLDER_QUOTED_FOLDER_RE = /[“"](\d{1,4})[”"][\s\S]{0,60}?文\s*件\s*夹/g;
  var PROGFILE_RE = /[“"']([A-Za-z0-9_\-一-鿿][A-Za-z0-9_\-\. 一-鿿]{0,60}\.(?:py|c|cpp|txt))[”"']/i;

  /** 归一化文件名用于匹配：去除 PDF 提取产生的空格（如“水 仙 花 数.py”）、忽略大小写 */
  function normalizeFileName(name) {
    return String(name || '').replace(/\s+/g, '').toLowerCase();
  }
  // 题内答案注释：… # 答案：in / #此处只填一个数 答案：5
  var INLINE_ANS_RE = /答案\s*[：:]\s*([^#]*)/;
  var INLINE_ANS_STRIP_RE = /#?[^#]*答案\s*[：:].*$/;

  /** 判断一行是否为程序代码行（题面 vs 代码分类） */
  function isCodeLine(text) {
    if (MARKER_RE.test(text)) { MARKER_RE.lastIndex = 0; return true; }
    // 去掉 # 注释（注释里常是中文说明）
    var hi = text.indexOf('#');
    var code = hi >= 0 ? text.slice(0, hi) : text;
    code = code.trim();
    if (!code) return false;
    if (hasCJK(code)) {
      // 代码中允许字符串里出现中文，但语句主体应以 ASCII 标识符/符号构成
      var stripped = code.replace(/["'“”][^"'“”]*["'“”]/g, '""');
      if (hasCJK(stripped.replace(/,\s*$/, ''))) return false;
    }
    if (/^[A-Za-z_][A-Za-z0-9_]*(\s*\[|\s*\.)?\s*\(/.test(code)) return true;
    // 点链方法调用：score.sort() / list1.append(i) / random.randint(1, 100)
    if (/^[A-Za-z_][A-Za-z0-9_]*(\s*\.\s*[A-Za-z_][A-Za-z0-9_]*)+\s*\(/.test(code)) return true;
    if (/(=|==|!=|<=|>=|\+=|-=|\*=|\/=|\/\/)/.test(code)) return true;
    if (/^(for|while|if|elif|else|def|return|import|from|break|continue|pass|print|input|int|float|str|len|range)\b/i.test(code)) return true;
    if (/[\)\]]\s*[:,]$/.test(code)) return true;
    if (/^[a-zA-Z_][A-Za-z0-9_]*$/.test(code) && code.length <= 12 && !hasCJK(text)) return true;
    return false;
  }

  /** 去掉页眉页脚行 */
  function isChromeLine(text) {
    return /宿迁市文昌高级中学/.test(text) ||
      /^第\s*\d+\s*页\s*共\s*\d+\s*页/.test(text) ||
      /^共\s*\d+\s*页/.test(text) ||
      /^Python 知识考查/.test(text) ||
      /^Python 模考样题/.test(text) ||
      /^Python 操作题/.test(text);
  }

  /**
   * 解析题库 PDF。
   * @param pages [{pageNum, items}]  每页的 text items
   * @returns {questions:[...], sections:{样题:n,操作题:n}}
   */
  function parseQuestionDoc(pages) {
    var questions = [];
    var section = '';
    var sectionCounts = {};
    var cur = null; // 当前题目块

    function flush() {
      if (!cur) return;
      // 剥离题内答案注释（防答案泄露给学生），并提取为备用答案
      var cleaned = cur.lines.map(function (l) {
        return l.text.replace(INLINE_ANS_STRIP_RE, '').replace(/\s+$/g, '');
      });
      var inlineAns = {}; // 标记序号(1-based) → 答案文本
      var mi = 0;
      for (var li = 0; li < cur.lines.length; li++) {
        var am = cur.lines[li].text.match(INLINE_ANS_RE);
        var markersInLine = (cur.lines[li].text.match(MARKER_RE) || []).length;
        MARKER_RE.lastIndex = 0;
        if (am && markersInLine === 1) {
          inlineAns[mi + 1] = am[1].trim();
        }
        mi += markersInLine;
      }
      var blockText = cleaned.join('\n');
      // 文件夹号（限本块内，多模式按优先级收集）
      var folders = [];
      function collect(re) {
        re.lastIndex = 0;
        var m;
        while ((m = re.exec(blockText)) !== null) {
          if (folders.indexOf(m[1]) < 0) folders.push(m[1]);
        }
      }
      collect(FOLDER_RE);
      collect(FOLDER_EXAMFILE_RE);
      collect(FOLDER_PATH_RE);
      collect(FOLDER_QUOTED_RE);
      collect(FOLDER_QUOTED_FOLDER_RE);
      var pf = blockText.match(PROGFILE_RE);
      var codeLines = [];
      var codeX0 = []; // 每条代码行的起始 x 坐标（用于缩进重建）
      var descLines = [];
      for (var di = 0; di < cleaned.length; di++) {
        if (isCodeLine(cleaned[di])) {
          codeLines.push(cleaned[di]);
          codeX0.push(cur.lines[di].x0);
        } else {
          descLines.push(cleaned[di]);
        }
      }
      // 题面（学生可见的描述）只保留文字说明，程序代码仅存在于模板文件中；
      // 极少数纯代码题（无文字说明）回退为完整文本，避免描述区空白
      var description = descLines.length ? descLines.join('\n') : codeLines.join('\n');
      var markerCount = 0;
      for (var ci = 0; ci < codeLines.length; ci++) {
        var hits = codeLines[ci].match(MARKER_RE);
        if (hits) markerCount += hits.length;
      }
      questions.push({
        seq: cur.seq,
        section: cur.section,
        page: cur.page,
        folder: folders[0] || null,
        folderCandidates: folders,
        progFile: pf ? pf[1].replace(/\s+/g, '') : '',
        prose: descLines,
        codeLines: codeLines,
        codeX0: codeX0,
        description: description,
        markerCount: markerCount,
        inlineAnswers: inlineAns,
      });
      cur = null;
    }

    for (var p = 0; p < pages.length; p++) {
      var pg = pages[p];
      var lines = itemsToLines(pg.items);
      for (var i = 0; i < lines.length; i++) {
        var text = lines[i].text;
        if (isChromeLine(text)) {
          if (/样题/.test(text) && /Python/.test(text)) { section = '样题'; }
          else if (/操作题/.test(text) && /Python/.test(text)) { section = '操作题'; }
          continue;
        }
        var hm = text.match(Q_HEAD_RE);
        if (hm) {
          flush();
          cur = { seq: parseInt(hm[1], 10), section: section, page: pg.pageNum, lines: [] };
          sectionCounts[section] = (sectionCounts[section] || 0) + 1;
          // 题号与题面常在同一行（“【第94题】打开“369”文件夹…”）——
          // 表头匹配后必须保留该行剩余文本，否则文件夹号/程序文件名丢失
          var rest = text.slice(text.indexOf(hm[0]) + hm[0].length).trim();
          if (rest) cur.lines.push({ text: rest, y: lines[i].y, x0: lines[i].x0, items: [] });
          continue;
        }
        if (cur) cur.lines.push(lines[i]);
      }
    }
    flush();
    return { questions: questions, sectionCounts: sectionCounts };
  }

  // ── 答案 PDF 解析 ───────────────────────────────────────────────────────

  /**
   * 解析答案表 PDF。
   *
   * 布局要点（实测）：文件夹号在行内**垂直居中**；同一基线上可能同时出现
   * 上一行第③列的折行内容和下一行第①列的内容。因此不能按“行”归属，
   * 必须逐 item 归属：先按 x 分列区（文件夹/考察内容/①②③），再按 y 找
   * 最近的行锚（文件夹号）。
   *
   * @param pages [{pageNum, items}]
   * @returns {rows:[{folder, knowledge, cols:[string[],string[],string[]], page}]}
   */
  function parseAnswerDoc(pages) {
    var rows = [];
    var lastZones = null;

    for (var p = 0; p < pages.length; p++) {
      var pg = pages[p];
      var lines = itemsToLines(pg.items);
      // 定位本页表头 ①②③(④) 的 x 坐标（列锚）。部分页表头含 ④
      // （4 空题的答案列），须一并识别，否则第 4 列会并入第 3 列
      var zones = null;
      for (var i = 0; i < lines.length; i++) {
        var marks = [];
        for (var j = 0; j < lines[i].items.length; j++) {
          var s = lines[i].items[j].str;
          if (/^①/.test(s)) marks[0] = lines[i].items[j].x;
          else if (/^②/.test(s)) marks[1] = lines[i].items[j].x;
          else if (/^③/.test(s)) marks[2] = lines[i].items[j].x;
          else if (/^④/.test(s)) marks[3] = lines[i].items[j].x;
        }
        if (marks.length >= 3) {
          var folderAnchor = null;
          for (var j2 = 0; j2 < lines[i].items.length; j2++) {
            if (/^文件夹/.test(lines[i].items[j2].str)) folderAnchor = lines[i].items[j2];
          }
          zones = {
            m1: marks[0], m2: marks[1], m3: marks[2], m4: marks[3] || null,
            folderRight: folderAnchor ? (folderAnchor.x + folderAnchor.w + 14) : 100,
            // ①列答案左对齐起点可比表头①标记左移约 17pt（实测 261 vs 278），
            // 知识列右界须再向左收（m1-40，实测知识列折行最远 237、①列最近 261），
            // 否则①列内容被误判为知识列、知识列折行尾字被误判为答案
            knowRight: marks[0] - 40,
            b12: (marks[0] + marks[1]) / 2,
            b23: (marks[2] - marks[1]) > 0 ? (marks[1] + marks[2]) / 2 : marks[2],
            b34: marks[3] ? (marks[2] + marks[3]) / 2 : null,
          };
          lastZones = zones;
          break;
        }
      }
      if (!zones) zones = lastZones;
      if (!zones) continue;

      // 过滤装饰行/表头行（含表头碎行：无行锚却出现「答案/考察内容/文件夹」字样）
      var body = [];
      for (var i2 = 0; i2 < lines.length; i2++) {
        var text = lines[i2].text;
        if (/宿迁市文昌高级中学/.test(text) || /^第\s*\d+\s*页/.test(text) ||
            /试题答案/.test(text) || /考察内容/.test(text)) continue;
        var mh = text.match(MARKER_RE);
        MARKER_RE.lastIndex = 0;
        if (mh && mh.length >= 2) continue; // 表头行
        // 表头碎行 / 章节标签行（如「2024年新增试题」「改动较大的两题」）：
        // 真实内容行不含这些字样
        var hasAnchor = false;
        for (var fa = 0; fa < lines[i2].items.length; fa++) {
          if (lines[i2].items[fa].x < zones.folderRight &&
              /^\d{1,4}$/.test(lines[i2].items[fa].str.trim())) { hasAnchor = true; break; }
        }
        if (!hasAnchor && /答案|文件夹|考察|新增试题|改动较大/.test(text)) continue;
        body.push(lines[i2]);
      }

      // 行锚：文件夹列（x < folderRight）上的纯数字 item
      var anchors = []; // {y, folder, row}
      var anchorByLine = new Array(body.length).fill(-1);
      for (var b = 0; b < body.length; b++) {
        var ln = body[b];
        for (var k = 0; k < ln.items.length; k++) {
          var it = ln.items[k];
          if (it.x < zones.folderRight && /^\d{1,4}$/.test(it.str.trim())) {
            anchors.push({ y: it.y, folder: it.str.trim(),
              row: { folder: it.str.trim(), knowledge: [], colsRaw: [[], [], [], []], page: pg.pageNum } });
            anchorByLine[b] = anchors.length - 1;
            break;
          }
        }
      }
      if (!anchors.length) continue;

      // 逐 item 归属：所在行的锚 = 同页 y 最近的行锚
      function nearestAnchorY(y) {
        var best = -1, bd = Infinity;
        for (var a = 0; a < anchors.length; a++) {
          var d = Math.abs(anchors[a].y - y);
          if (d < bd) { bd = d; best = a; }
        }
        return best;
      }
      for (var b2 = 0; b2 < body.length; b2++) {
        var ln2 = body[b2];
        var ai = anchorByLine[b2] >= 0 ? anchorByLine[b2] : nearestAnchorY(ln2.y);
        if (ai < 0) continue;
        var row = anchors[ai].row;
        for (var k2 = 0; k2 < ln2.items.length; k2++) {
          var it2 = ln2.items[k2];
          if (!it2.str.trim()) continue;
          if (anchorByLine[b2] >= 0 && it2.x < zones.folderRight &&
              /^\d{1,4}$/.test(it2.str.trim())) continue; // 行锚本身
          var x = it2.x;
          if (x < zones.folderRight) continue; // 文件夹列的非锚内容（异常）丢弃
          if (x < zones.knowRight) row.knowledge.push(it2.str);
          else if (x < zones.b12) row.colsRaw[0].push({ text: it2.str, x: it2.x, y: it2.y, w: it2.w, fs: it2.fs });
          else if (x < zones.b23) row.colsRaw[1].push({ text: it2.str, x: it2.x, y: it2.y, w: it2.w, fs: it2.fs });
          else if (zones.b34 === null || x < zones.b34) row.colsRaw[2].push({ text: it2.str, x: it2.x, y: it2.y, w: it2.w, fs: it2.fs });
          else row.colsRaw[3].push({ text: it2.str, x: it2.x, y: it2.y, w: it2.w, fs: it2.fs });
        }
      }
      for (var a2 = 0; a2 < anchors.length; a2++) {
        var r = anchors[a2].row;
        rows.push({
          folder: r.folder,
          knowledge: r.knowledge.join('').replace(/\s+/g, ''),
          colsRaw: r.colsRaw,
          cols: r.colsRaw.map(mergeCellFragments), // 按表格布局的默认合并（展示用）
          page: pg.pageNum,
        });
      }
    }
    return { rows: rows, zones: lastZones };
  }

  /**
   * 合并单元格内碎片为最终行文本数组。
   * 输入为原始 item（{text, x, y, w, fs}），按 (y desc, x asc) 排序后逐碎片
   * 判定是否与前文绑定：
   *   - 绑定条件：行未完（括号/引号未闭合、行尾运算符）、同基线且间距小、
   *     下一碎片以右括号/运算符开头、引号内（PDF 排版间隙造成的假空格不补）；
   *   - 不绑定 → 收上一行、开新行（即另一组可接受答案）；
   * 并剔除纯标点碎片与混入的文件名碎片（页 8「改动较大的两题」子表的备注列
   * 会把 “C2-11.py” 排进答案区，拆成 “C2-11.”/“p”/“y” 三个碎片）。
   */
  function mergeCellFragments(frags) {
    if (!frags.length) return [];
    var sorted = frags.slice().sort(function (a, b) { return (b.y - a.y) || (a.x - b.x); });
    var lines = [];
    var cur = null; // {text, endX, endY, endFs}
    for (var i = 0; i < sorted.length; i++) {
      var t = sorted[i];
      var txt = t.text.trim();
      if (!txt || /^[，。；、！？：“”‘’…]+$/.test(txt)) continue; // 杂散标点（仅全角；ASCII 引号是合法答案字符）
      if (!cur) { cur = { text: txt, endX: t.x + (t.w || 0), endY: t.y, endFs: t.fs || 10 }; continue; }
      var sameLine = Math.abs(t.y - cur.endY) <= Math.max(2.2, (t.fs || 10) * 0.5);
      var gap = t.x - cur.endX;
      var insideStr = (cur.text.match(/"/g) || []).length % 2 === 1;
      var cont = parenBalance(cur.text) > 0 || insideStr || /[(*+\/=,-]$/.test(cur.text);
      var bind = cont || insideStr || needsJoin(cur.text, txt) ||
        (sameLine && gap <= 0.22 * (t.fs || 10));
      if (!bind) {
        lines.push(cur.text);
        cur = { text: txt, endX: t.x + (t.w || 0), endY: t.y, endFs: t.fs || 10 };
      } else {
        var sp = (sameLine && gap > 0.22 * (t.fs || 10) && !insideStr && !needsJoin(cur.text, txt)) ? ' ' : '';
        cur.text += sp + txt;
        cur.endX = t.x + (t.w || 0);
        cur.endY = t.y;
        cur.endFs = t.fs || 10;
      }
    }
    if (cur) lines.push(cur.text);
    // 文件名碎片剔除（仅当本格确有文件名样式行时才连带剔除 p/y/py）
    var hasFn = lines.some(function (t2) { return /^[A-Za-z]\d{1,3}-\d{1,4}\.$/.test(t2) || /^[A-Za-z0-9_\-]{3,}\.(py|c|cpp|txt)$/i.test(t2); });
    if (hasFn) {
      lines = lines.filter(function (t2) {
        if (/^[A-Za-z]\d{1,3}-\d{1,4}\.$/.test(t2)) return false;
        if (/^[A-Za-z0-9_\-]{3,}\.(py|c|cpp|txt)$/i.test(t2)) return false;
        if (/^(p|y|py)$/i.test(t2)) return false;
        return true;
      });
    }
    return lines;
  }
  function parenBalance(s) {
    var n = 0;
    for (var i = 0; i < s.length; i++) {
      var c = s[i];
      if (c === '(' || c === '[') n++;
      else if (c === ')' || c === ']') n--;
    }
    return n;
  }
  function needsJoin(buf, next) {
    return /^[)\]}\*+\/]/.test(next) || /[(*+\/=,~-]$/.test(buf);
  }

  // ── 关键词空格修复（可选，防 PDF 内容流粘连） ────────────────────────────

  var KEYWORDS = ['elif', 'while', 'range', 'print', 'input', 'float', 'return', 'break',
    'import', 'append', 'count', 'sort', 'insert', 'index', 'total', 'print', 'str',
    'else', 'true', 'false', 'and', 'not', 'def', 'len', 'int', 'for', 'sum', 'abs',
    'from', 'pass', 'in', 'if', 'or'];
  var KW_SET = {};
  KEYWORDS.forEach(function (k) { KW_SET[k] = true; });

  /**
   * 将粘连的字母串按关键词+单字母尝试切分（如 foriinrange → for i in range）。
   * 仅当整串可完全切分且含 ≥1 个关键词段时才修改，否则原样返回。
   */
  function splitGluedRun(run) {
    if (run.length < 5 || KW_SET[run]) return null;
    var n = run.length;
    var dp = new Array(n + 1).fill(false);
    var back = new Array(n + 1).fill(-1);
    var kwCnt = new Array(n + 1).fill(0);
    dp[0] = true;
    for (var i = 1; i <= n; i++) {
      for (var j = Math.max(0, i - 8); j < i; j++) {
        if (!dp[j]) continue;
        var seg = run.slice(j, i);
        var ok = (seg.length === 1) || KW_SET[seg];
        if (ok) {
          dp[i] = true; back[i] = j;
          kwCnt[i] = kwCnt[j] + (KW_SET[seg] ? 1 : 0);
        }
      }
    }
    if (!dp[n] || kwCnt[n] < 1) return null;
    var segs = [];
    var e = n;
    while (e > 0) { segs.unshift(run.slice(back[e], e)); e = back[e]; }
    if (segs.some(function (s) { return s.length > 1 && !KW_SET[s]; })) return null;
    return segs.join(' ');
  }
  function fixKeywordSpaces(code) {
    // 第一层：关键字直接粘连在数字/填空标记/括号前（if3<s、while①、for( ）
    code = code.replace(/(^|[^A-Za-z_])(for|while|if|elif|else|in)(?=[0-9①②③④⑤⑥⑦⑧⑨⑩(])/g, '$1$2 ');
    // 第二层：纯字母粘连串按 关键词+单字母 切分（foriinrange → for i in range）
    return code.replace(/[a-z_]{5,}/g, function (run) {
      var r = splitGluedRun(run);
      return r === null ? run : r;
    });
  }

  // ── 缩进重建与程序文件夹匹配 ────────────────────────────────────────────

  /**
   * 按 x 坐标重建代码缩进（PDF 内容流中行首空格是位移而非空格字符）。
   * 以代码块最小 x0 为基准，最小正位移为一个缩进级（对应 4 个空格）。
   * @param codeLines string[]
   * @param codeX0   (number|undefined)[] 与 codeLines 对齐
   */
  function reindentCode(codeLines, codeX0) {
    var xs = (codeX0 || []).filter(function (x) { return typeof x === 'number' && isFinite(x); });
    if (!xs.length) return codeLines.join('\n');
    var base = Math.min.apply(null, xs);
    var deltas = xs.map(function (x) { return x - base; }).filter(function (d) { return d > 0.5; });
    if (!deltas.length) return codeLines.join('\n');
    var unit = Math.min.apply(null, deltas);
    var out = [];
    for (var i = 0; i < codeLines.length; i++) {
      var x = codeX0[i];
      if (typeof x !== 'number' || !isFinite(x)) { out.push(codeLines[i]); continue; }
      var level = Math.max(0, Math.round((x - base) / unit));
      out.push(new Array(level * 4 + 1).join(' ') + codeLines[i]);
    }
    return out.join('\n');
  }

  /**
   * 建立程序文件夹索引。entries: [{relPath, name, …}]，
   * relPath 形如 "python/91/a4.py"——路径中的纯数字段视为文件夹号。
   * 返回 { folders: Map(文件夹号 → [entry]) }。
   */
  function buildPyIndex(entries) {
    var folders = new Map();
    (entries || []).forEach(function (e) {
      var parts = String(e.relPath || e.name || '').split(/[\\/]/);
      var folder = null;
      for (var i = 0; i < parts.length - 1; i++) {
        if (/^\d{1,4}$/.test(parts[i])) folder = parts[i];
      }
      if (!folder) return;
      if (!folders.has(folder)) folders.set(folder, []);
      folders.get(folder).push(e);
    });
    return { folders: folders };
  }

  /**
   * 为一道题挑选程序文件。匹配优先级：
   *   1) 文件名与题面「程序文件“xxx.py”」一致（去空格、忽略大小写）
   *   2) 文件夹内仅此一个文件
   *   3) 文件内填空标记数与题面空数一致
   *   4) 兜底取第一个
   * 返回 {entry, how} 或 null。
   */
  function pickPyFile(index, q) {
    var list = (index && index.folders.get(String(q.folder))) || [];
    if (!list.length) return null;
    if (q.progFile) {
      var want = normalizeFileName(q.progFile);
      var byName = list.filter(function (e) { return normalizeFileName(e.name) === want; });
      if (byName.length) return { entry: byName[0], how: 'name' };
    }
    if (list.length === 1) return { entry: list[0], how: 'only' };
    var byMark = list.filter(function (e) {
      return (e.markerCount != null ? e.markerCount : countMarkersInText(e.text || '')) === q.markerCount;
    });
    if (byMark.length === 1) return { entry: byMark[0], how: 'markers' };
    return { entry: list[0], how: 'guess' };
  }

  function countMarkersInText(text) {
    var m = String(text || '').match(/[①②③④⑤⑥⑦⑧⑨⑩]/g);
    return m ? m.length : 0;
  }

  // ── 匹配与作业构建 ──────────────────────────────────────────────────────

  /**
   * 由答案行 + 题内注释生成某题的 blanks（每空 {answer, alts, score}）。
   * 独立成函数：matchQuestions 自动配对与界面「切换答案行」重填共用。
   */
  function buildBlanks(q, answers) {
    var issues = [];
    // 有效答案列：题面 ≤3 空时，第 4 列是 ③ 长答案越过 ③/④ 分界或文件名
    // 碎片——并回第 3 列再合并；4 空题才按 4 列拆分
    var effCols = [ [], [], [], [] ];
    if (answers) {
      for (var c = 0; c < 3; c++) effCols[c] = answers.colsRaw[c].slice();
      if (q.markerCount <= 3) effCols[2] = effCols[2].concat(answers.colsRaw[3]);
      else effCols[3] = answers.colsRaw[3].slice();
    }
    var effMerged = effCols.map(mergeCellFragments);
    var effColCount = effMerged.filter(function (c) { return c.length; }).length;
    if (answers && q.markerCount > effColCount) {
      issues.push({ level: 'warn', msg: '题面 ' + q.markerCount + ' 空，答案行仅 ' + effColCount +
        ' 列（超出部分需手动补答案）' });
    } else if (answers && q.markerCount !== effColCount) {
      issues.push({ level: 'warn', msg: '空数不一致：题面 ' + q.markerCount + ' 空，答案行 ' + effColCount + ' 列' });
    }
    var blanks = [];
    for (var i = 0; i < q.markerCount; i++) {
      var col = effMerged[i] || [];
      var inline = q.inlineAnswers && q.inlineAnswers[i + 1];
      // 题内「# 答案：」注释优先于答案表（尾章节答案行混有文件名碎片，
      // 而题面注释就是官方答案）；「或」拆为备选答案
      var main = '', alts = [];
      if (inline) {
        var parts = inline.split(/或|；|;|，|,/).map(function (s) { return s.trim(); }).filter(Boolean);
        main = parts[0] || '';
        alts = parts.slice(1);
        if (col.length && col[0] !== main) {
          issues.push({ level: 'warn', msg: '第 ' + MARKERS[i] + ' 空：题内注释（' + main + '）与答案表（' +
            (col[0] || '空') + '）不一致，已取题内注释，请核对' });
        } else if (col.length === 0) {
          issues.push({ level: 'warn', msg: '第 ' + MARKERS[i] + ' 空答案来自题内注释（答案表未覆盖），请核对' });
        }
      } else {
        main = col[0] || '';
        alts = col.slice(1);
      }
      blanks.push({ answer: main, alts: alts, score: 0 });
      if (!main) {
        issues.push({ level: 'error', msg: '第 ' + MARKERS[i] + ' 空没有标准答案' });
      }
    }
    return { blanks: blanks, issues: issues };
  }

  /** 依据文件夹号匹配答案行，给出每题的校对问题清单。 */
  function matchQuestions(questions, answerRows) {
    // 同一文件夹号可能出现多行（题库含多个章节、题号各自重新编号且文件夹号
    // 有重叠）——按文档顺序把第 k 个该文件夹的题与第 k 行该文件夹的答案配对；
    // 界面提供「切换答案行」供教师改配
    var rowsByFolder = {};
    answerRows.forEach(function (r, idx) {
      (rowsByFolder[r.folder] = rowsByFolder[r.folder] || []).push({ row: r, index: idx });
    });
    var folderSeen = {};
    var dupFolderCount = {};
    questions.forEach(function (q) {
      if (q.folder) dupFolderCount[q.folder] = (dupFolderCount[q.folder] || 0) + 1;
    });
    var out = questions.map(function (q) {
      var issues = [];
      var answers = null;
      var rowOptions = [];
      var rowIndex = -1;
      if (!q.folder) {
        issues.push({ level: 'error', msg: '题面中未找到文件夹号（需手动补全后才能匹配答案）' });
      } else {
        var k = folderSeen[q.folder] || 0;
        folderSeen[q.folder] = k + 1;
        rowOptions = rowsByFolder[q.folder] || [];
        if (rowOptions[k]) {
          answers = rowOptions[k].row;
          rowIndex = rowOptions[k].index;
        }
        if (!answers) {
          if (!rowOptions.length) issues.push({ level: 'error', msg: '答案表中没有文件夹 ' + q.folder + ' 的答案行' });
          else issues.push({ level: 'error', msg: '文件夹 ' + q.folder + ' 的第 ' + (k + 1) + ' 个同号题在答案表中无对应行，请人工核对' });
        }
        if (dupFolderCount[q.folder] > 1) {
          issues.push({ level: 'warn', msg: '⚠ 重号文件夹：题库中有 ' + dupFolderCount[q.folder] +
            ' 题同用文件夹 ' + q.folder + '，答案表也有 ' + rowOptions.length +
            ' 行，已按出现顺序配对' + (answers ? ('（本题取答案页 ' + answers.page + '）') : '') + '，请核对是否需要换行' });
        }
      }
      if (q.folderCandidates.length > 1) {
        issues.push({ level: 'warn', msg: '题面出现多个文件夹号（' + q.folderCandidates.join('、') + '），已取第一个' });
      }
      var bb = buildBlanks(q, answers);
      return Object.assign({}, q, {
        answers: answers,
        rowIndex: rowIndex,
        rowOptions: rowOptions,
        isDupFolder: !!(q.folder && dupFolderCount[q.folder] > 1),
        blanks: bb.blanks,
        issues: issues.concat(bb.issues),
      });
    });
    var matchedFolders = {};
    out.forEach(function (q) { if (q.folder) matchedFolders[q.folder] = true; });
    var unmatchedRows = answerRows.filter(function (r) { return !matchedFolders[r.folder]; });
    return { questions: out, unmatchedRows: unmatchedRows };
  }

  /**
   * 构建一个 manifest 作业对象。
   * @param q 校对后的题目（含 blanks 每空 {answer, alts, score}）
   * @param g 全局设置 {titlePattern, perBlankScore, dueDate, fixKeywords, tplNameFallback}
   */
  function buildAssignment(q, g) {
    var knowledge = q.answers ? q.answers.knowledge : '';
    var title = (g.titlePattern || 'Python填空 {knowledge}（文件夹{folder}）')
      .replace(/\{folder\}/g, q.folder || ('第' + q.seq + '题'))
      .replace(/\{knowledge\}/g, knowledge || '综合')
      .replace(/\{section\}/g, q.section || '')
      .replace(/\{seq\}/g, String(q.seq))
      .replace(/\s+/g, ' ').trim();
    if (title.length > 120) title = title.slice(0, 120);
    var code = q.codeLines.join('\n');
    if (g.fixKeywords) code = fixKeywordSpaces(code);
    var tplName = (q.templateNameOverride || q.progFile || g.tplNameFallback || 'template.py').trim();
    var items = [];
    for (var i = 0; i < q.blanks.length; i++) {
      var b = q.blanks[i];
      items.push({
        key: 'blank_' + (i + 1),
        answer: String(b.answer || '').trim(),
        score: (b.score > 0 ? b.score : (g.perBlankScore || 3)),
        alt_answers: (b.alts || []).map(function (a) { return String(a).trim(); }).filter(Boolean),
      });
    }
    return {
      title: title,
      description: (q.descriptionOverride != null && q.descriptionOverride !== '')
        ? q.descriptionOverride
        : q.description,
      due_date: g.dueDate || '',
      template_files: [{ name: tplName, content: code }],
      reference_solution: '',
      excellent_threshold: 80,
      excellent_threshold_mode: 'percent',
      assignment_type: 'fill_blank',
      fill_blank_items: items,
      max_score: null,
      attachments: [],
    };
  }

  /** 生成完整 manifest（exported_at 由调用方传入 Date 或省略用当前时间）。 */
  function buildManifest(assignments, now) {
    var d = now || new Date();
    function pad(n) { return (n < 10 ? '0' : '') + n; }
    var iso = d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
      'T' + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
    return {
      format: 'aitp-assignments',
      version: 1,
      exported_at: iso,
      assignments: assignments,
    };
  }

  var api = {
    MARKERS: MARKERS,
    itemsToLines: itemsToLines,
    parseQuestionDoc: parseQuestionDoc,
    parseAnswerDoc: parseAnswerDoc,
    matchQuestions: matchQuestions,
    buildBlanks: buildBlanks,
    buildAssignment: buildAssignment,
    buildManifest: buildManifest,
    fixKeywordSpaces: fixKeywordSpaces,
    normalizeFileName: normalizeFileName,
    reindentCode: reindentCode,
    buildPyIndex: buildPyIndex,
    pickPyFile: pickPyFile,
  };

  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  root.FBG = api;
})(typeof window !== 'undefined' ? window : globalThis);
