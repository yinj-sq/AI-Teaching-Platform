/* 流程图运行回放弹窗（V6.3）
 * 零依赖、只读 SVG 渲染 + 按后端真实执行轨迹回放。
 * 用法：const ctrl = FlowchartModal.mount(containerEl, {
 *   code, flowchart:{ok,nodes,edges}, trace, trace_truncated, stdout, stderr, returncode
 * });
 * 关闭弹窗时调用 ctrl.destroy()。
 */
(function (global) {
  'use strict';

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const SHAPE_STYLE = {
    startend: { fill: '#15803d', stroke: '#14532d' },
    process: { fill: '#2563eb', stroke: '#1d4ed8' },
    decision: { fill: '#b45309', stroke: '#92400e' },
    io: { fill: '#6d28d9', stroke: '#5b21b6' },
    def: { fill: '#0f766e', stroke: '#115e59' },
    jump: { fill: '#b91c1c', stroke: '#7f1d1d' },
    note: { fill: '#475569', stroke: '#334155' },
    dot: { fill: '#94a3b8', stroke: '#475569' }
  };
  const MARKER_COLORS = {
    normal: '#64748b',
    back: '#2563eb',
    dashed: '#0284c7',
    visited: '#22c55e',
    current: '#f59e0b'
  };

  const CSS = `
.fc-wrap{display:flex;flex-direction:column;height:100%;min-height:0;font-family:"Microsoft YaHei","PingFang SC",Arial,sans-serif;color:#1f2937;}
.fc-bar{display:flex;align-items:center;flex-wrap:wrap;gap:8px;padding:0 0 8px;flex-shrink:0;}
.fc-spacer{flex:1;min-width:4px;}
.fc-btn{padding:5px 12px;border-radius:6px;border:1px solid #d1d5db;background:#fff;color:#1f2937;font-size:12px;cursor:pointer;line-height:1.5;}
.fc-btn:hover:not(:disabled){background:#f3f4f6;}
.fc-btn:disabled{opacity:.42;cursor:not-allowed;}
.fc-btn.primary{background:#2563eb;border-color:#2563eb;color:#fff;}
.fc-btn.primary:hover:not(:disabled){background:#1d4ed8;}
.fc-speed{padding:4px 6px;border-radius:6px;border:1px solid #d1d5db;font-size:12px;background:#fff;color:#1f2937;}
.fc-status{font-size:12px;color:#475569;white-space:nowrap;}
.fc-status.done{color:#15803d;font-weight:600;}
.fc-main{flex:1;display:flex;gap:12px;min-height:0;}
.fc-canvas{flex:1;min-width:0;border:1px solid #e5e7eb;border-radius:10px;background:#f8fafc;overflow:auto;padding:10px;box-sizing:border-box;}
.fc-canvas svg{display:block;margin:0 auto;}
.fc-side{width:280px;flex:none;display:flex;flex-direction:column;gap:8px;min-height:0;overflow:auto;}
.fc-card{border:1px solid #e5e7eb;border-radius:10px;padding:8px 10px;background:#fff;}
.fc-card-title{font-size:11px;color:#6b7280;font-weight:600;margin-bottom:4px;}
.fc-step{font-size:12px;line-height:1.65;color:#1f2937;word-break:break-all;}
.fc-step code{background:#f3f4f6;padding:1px 4px;border-radius:3px;font-size:11px;font-family:Consolas,monospace;}
.fc-vars{max-height:150px;overflow:auto;font-size:12px;}
.fc-vars table{width:100%;border-collapse:collapse;}
.fc-vars td{padding:2px 4px;border-bottom:1px dashed #e5e7eb;vertical-align:top;word-break:break-all;}
.fc-vars td:first-child{color:#4338ca;font-family:Consolas,monospace;white-space:nowrap;}
.fc-out{margin:0;padding:6px;background:#0d1117;color:#d4d4d4;border-radius:6px;font-size:11px;line-height:1.5;max-height:150px;overflow:auto;white-space:pre-wrap;word-break:break-all;font-family:Consolas,monospace;}
.fc-note{font-size:11px;color:#b45309;margin-top:4px;line-height:1.5;}
.fc-empty{color:#9ca3af;font-size:12px;}
.fc-label{font-family:"Microsoft YaHei","PingFang SC",Arial,sans-serif;font-size:12.5px;pointer-events:none;user-select:none;}
.fc-node .fc-shape{stroke-width:2;transition:stroke .12s,opacity .12s;}
.fc-running .fc-node:not(.visited):not(.current){opacity:.42;}
.fc-node.visited{opacity:1;}
.fc-node.visited .fc-shape{stroke:#22c55e;stroke-width:3;}
.fc-node.current{opacity:1;}
.fc-node.current .fc-shape{stroke:#fde047;stroke-width:4;filter:drop-shadow(0 0 7px rgba(245,158,11,.95));}
.fc-edge{fill:none;stroke:#64748b;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;transition:stroke .12s;}
.fc-edge.kind-back{stroke:#2563eb;stroke-width:1.8;stroke-dasharray:7 5;}
.fc-edge.kind-dashed{stroke:#0284c7;stroke-width:1.8;stroke-dasharray:6 4;}
.fc-edge.visited{stroke:#22c55e;stroke-width:3;}
.fc-edge.current{stroke:#f59e0b;stroke-width:3.2;}
.fc-running .fc-edge:not(.visited):not(.current){opacity:.32;}
.fc-edge-label{font-family:"Microsoft YaHei",sans-serif;font-size:11px;fill:#475569;paint-order:stroke;stroke:#f8fafc;stroke-width:4;stroke-linejoin:round;pointer-events:none;user-select:none;}
@media (max-width:820px){
  .fc-main{flex-direction:column;}
  .fc-side{width:auto;max-height:190px;flex-direction:row;flex-wrap:wrap;}
  .fc-side .fc-card{flex:1;min-width:180px;}
}
`;

  function svgEl(tag, attrs, parent) {
    const el = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      for (const k of Object.keys(attrs)) {
        if (attrs[k] !== undefined && attrs[k] !== null) el.setAttribute(k, String(attrs[k]));
      }
    }
    if (parent) parent.appendChild(el);
    return el;
  }

  function roundedRectD(x, y, w, h, r) {
    const rr = Math.max(0, Math.min(r, w / 2, h / 2));
    return `M ${x + rr} ${y} L ${x + w - rr} ${y} Q ${x + w} ${y} ${x + w} ${y + rr} `
      + `L ${x + w} ${y + h - rr} Q ${x + w} ${y + h} ${x + w - rr} ${y + h} `
      + `L ${x + rr} ${y + h} Q ${x} ${y + h} ${x} ${y + h - rr} `
      + `L ${x} ${y + rr} Q ${x} ${y} ${x + rr} ${y} Z`;
  }

  function shapeD(n) {
    const x = Number(n.x) || 0, y = Number(n.y) || 0;
    const w = Number(n.w) || 160, h = Number(n.h) || 50;
    if (n.shape === 'decision') {
      return `M ${x + w / 2} ${y} L ${x + w} ${y + h / 2} L ${x + w / 2} ${y + h} L ${x} ${y + h / 2} Z`;
    }
    if (n.shape === 'io') {
      const k = 20;
      return `M ${x + k} ${y} L ${x + w} ${y} L ${x + w - k} ${y + h} L ${x} ${y + h} Z`;
    }
    if (n.shape === 'dot') {
      return `M ${x + w / 2} ${y} A ${w / 2} ${h / 2} 0 1 0 ${x + w / 2 + 0.01} ${y} Z`;
    }
    const r = n.shape === 'startend' ? h / 2 : 12;
    return roundedRectD(x, y, w, h, r);
  }

  function sideDir(side) {
    if (side === 't') return { x: 0, y: -1 };
    if (side === 'l') return { x: -1, y: 0 };
    if (side === 'r') return { x: 1, y: 0 };
    return { x: 0, y: 1 };
  }

  function anchor(n, side) {
    const x = Number(n.x) || 0, y = Number(n.y) || 0;
    const w = Number(n.w) || 0, h = Number(n.h) || 0;
    if (side === 't') return { x: x + w / 2, y: y };
    if (side === 'l') return { x: x, y: y + h / 2 };
    if (side === 'r') return { x: x + w, y: y + h / 2 };
    return { x: x + w / 2, y: y + h };
  }

  function cubicPoint(p0, c1, c2, p1, t) {
    const u = 1 - t;
    const a = u * u * u, b = 3 * u * u * t, c = 3 * u * t * t, d = t * t * t;
    return {
      x: a * p0.x + b * c1.x + c * c2.x + d * p1.x,
      y: a * p0.y + b * c1.y + c * c2.y + d * p1.y
    };
  }

  function buildEdgeGeom(a, b, fromSide, toSide) {
    const p0 = anchor(a, fromSide);
    const p1 = anchor(b, toSide);
    const d0 = sideDir(fromSide), d1 = sideDir(toSide);
    const dist = Math.hypot(p1.x - p0.x, p1.y - p0.y);
    const k = Math.max(26, Math.min(110, dist * 0.42));
    const c1 = { x: p0.x + d0.x * k, y: p0.y + d0.y * k };
    const c2 = { x: p1.x + d1.x * k, y: p1.y + d1.y * k };
    return {
      d: `M ${p0.x.toFixed(1)} ${p0.y.toFixed(1)} C ${c1.x.toFixed(1)} ${c1.y.toFixed(1)}, `
        + `${c2.x.toFixed(1)} ${c2.y.toFixed(1)}, ${p1.x.toFixed(1)} ${p1.y.toFixed(1)}`,
      mid: cubicPoint(p0, c1, c2, p1, 0.5)
    };
  }

  function mount(container, data) {
    const flow = data && data.flowchart;
    const aiGenerated = !!(flow && flow.ai_generated);
    if (!flow || !flow.ok) {
      container.innerHTML = '<div style="padding:24px;color:#b91c1c;font-size:13px;">'
        + (flow && flow.error ? String(flow.error).replace(/</g, '&lt;') : '流程图生成失败') + '</div>';
      return { destroy() {} };
    }
    const nodes = (flow.nodes || []).map(n => Object.assign({}, n));
    const edges = (flow.edges || []).map(e => Object.assign({}, e));
    const nodeById = new Map();
    nodes.forEach(n => nodeById.set(n.id, n));

    container.innerHTML = `<style>${CSS}</style>
      <div class="fc-wrap">
        <div class="fc-bar">
          <button class="fc-btn primary" id="fc-play" type="button">▶ 播放</button>
          <button class="fc-btn" id="fc-step" type="button">单步</button>
          <button class="fc-btn" id="fc-restart" type="button">↺ 重播</button>
          <button class="fc-btn" id="fc-end" type="button">⏭ 跳到末尾</button>
          <select class="fc-speed" id="fc-speed" title="回放速度">
            <option value="200">速度：很快（0.2秒/步）</option>
            <option value="400" selected>速度：正常（0.4秒/步）</option>
            <option value="800">速度：慢（0.8秒/步）</option>
            <option value="1500">速度：很慢（1.5秒/步）</option>
          </select>
          <button class="fc-btn" id="fc-export" type="button" title="导出当前流程图（不含高亮）为 PNG 图片">⬇ 导出 PNG</button>
          <button class="fc-btn" id="fc-zoom-out" type="button" title="缩小">−</button>
          <span id="fc-zoom-pct" style="font-size:11px;color:#475569;min-width:38px;text-align:center;">100%</span>
          <button class="fc-btn" id="fc-zoom-in" type="button" title="放大">＋</button>
          <button class="fc-btn" id="fc-zoom-fit" type="button" title="适应窗口宽度（查看整张图）">适应</button>
          <span class="fc-spacer"></span>
          <span class="fc-status" id="fc-status">准备中…</span>
        </div>
        <div class="fc-main">
          <div class="fc-canvas" id="fc-canvas"></div>
          <aside class="fc-side">
            <div class="fc-card">
              <div class="fc-card-title">当前步骤</div>
              <div class="fc-step" id="fc-step-info"><div class="fc-empty">点击「播放」或「单步」开始回放</div></div>
            </div>
            <div class="fc-card">
              <div class="fc-card-title">变量（该行执行前快照）</div>
              <div class="fc-vars" id="fc-vars"><div class="fc-empty">（暂无变量）</div></div>
            </div>
            <div class="fc-card">
              <div class="fc-card-title">程序输出</div>
              <pre class="fc-out" id="fc-out"></pre>
            </div>
            <div class="fc-note" id="fc-note" style="display:none;"></div>
          </aside>
        </div>
      </div>`;

    const $ = sel => container.querySelector(sel);
    const wrap = $('.fc-wrap');
    const canvas = $('#fc-canvas');
    const playBtn = $('#fc-play');
    const stepBtn = $('#fc-step');
    const restartBtn = $('#fc-restart');
    const endBtn = $('#fc-end');
    const speedSel = $('#fc-speed');
    const exportBtn = $('#fc-export');
    const statusEl = $('#fc-status');
    const stepInfoEl = $('#fc-step-info');
    const varsEl = $('#fc-vars');
    const outEl = $('#fc-out');
    const noteEl = $('#fc-note');

    // 程序输出（最终结果；轨迹回放与真实运行输出同源）
    let outText = String((data && data.stdout) || '');
    const errText = String((data && data.stderr) || '');
    if (errText) outText += (outText ? '\n' : '') + errText;
    if (!outText) outText = '（程序没有输出）';
    if (data && data.returncode) outText += `\n\n[退出码 ${data.returncode}]`;
    outEl.textContent = outText;

    // ── SVG 渲染 ────────────────────────────────────────────────────────
    const minX = Math.min(...nodes.map(n => Number(n.x) || 0), 0);
    const minY = Math.min(...nodes.map(n => Number(n.y) || 0), 0);
    const maxX = Math.max(...nodes.map(n => (Number(n.x) || 0) + (Number(n.w) || 0)), 1);
    const maxY = Math.max(...nodes.map(n => (Number(n.y) || 0) + (Number(n.h) || 0)), 1);
    const pad = 42;
    const vbX = minX - pad, vbY = minY - pad;
    const vbW = Math.max(320, maxX - minX + pad * 2);
    const vbH = Math.max(220, maxY - minY + pad * 2);
    const svg = svgEl('svg', {
      viewBox: `${vbX} ${vbY} ${vbW} ${vbH}`,
      preserveAspectRatio: 'xMidYMid meet',
      role: 'img',
      'aria-label': '程序流程图'
    });
    const defs = svgEl('defs', {}, svg);
    Object.keys(MARKER_COLORS).forEach(key => {
      const marker = svgEl('marker', {
        id: `fc-arrow-${key}`,
        viewBox: '0 0 10 10',
        refX: '9',
        refY: '5',
        markerWidth: '7',
        markerHeight: '7',
        orient: 'auto'
      }, defs);
      svgEl('path', { d: 'M 0 1 L 10 5 L 0 9 z', fill: MARKER_COLORS[key] }, marker);
    });
    const edgeLayer = svgEl('g', { class: 'fc-edges' }, svg);
    const nodeLayer = svgEl('g', { class: 'fc-nodes' }, svg);
    const labelLayer = svgEl('g', { class: 'fc-edge-labels' }, svg);

    const edgeEls = edges.map(ed => {
      const a = nodeById.get(ed.from), b = nodeById.get(ed.to);
      if (!a || !b) return null;
      const kind = ed.kind === 'back' ? 'back' : ed.kind === 'dashed' ? 'dashed' : 'normal';
      const geom = buildEdgeGeom(a, b, ed.from_side || 'b', ed.to_side || 't');
      const path = svgEl('path', {
        d: geom.d,
        class: `fc-edge kind-${kind}`,
        'marker-end': `url(#fc-arrow-${kind})`
      }, edgeLayer);
      let labelEl = null;
      if (ed.label) {
        labelEl = svgEl('text', {
          x: geom.mid.x.toFixed(1),
          y: geom.mid.y.toFixed(1),
          'text-anchor': 'middle',
          'dominant-baseline': 'middle',
          class: 'fc-edge-label'
        }, labelLayer);
        labelEl.textContent = ed.label;
      }
      return { from: ed.from, to: ed.to, kind, el: path, labelEl };
    }).filter(Boolean);

    const nodeEls = new Map();
    nodes.forEach(n => {
      const x = Number(n.x) || 0, y = Number(n.y) || 0;
      const w = Number(n.w) || 160, h = Number(n.h) || 50;
      const st = SHAPE_STYLE[n.shape] || SHAPE_STYLE.process;
      const g = svgEl('g', { class: 'fc-node', 'data-id': n.id }, nodeLayer);
      const attrs = {
        d: shapeD(n),
        class: 'fc-shape',
        fill: st.fill,
        stroke: st.stroke,
        'stroke-linejoin': 'round'
      };
      const shape = svgEl('path', attrs, g);
      const lines = Array.isArray(n.lines) && n.lines.length
        ? n.lines
        : (n.shape === 'dot' ? [] : [String(n.label || '')]);
      if (lines.length) {
        const lh = 16;
        const cx = x + w / 2;
        const firstY = y + h / 2 - ((lines.length - 1) * lh) / 2 + 4.5;
        const text = svgEl('text', {
          x: cx,
          y: firstY,
          'text-anchor': 'middle',
          class: 'fc-label',
          fill: '#ffffff'
        }, g);
        lines.forEach((line, i) => {
          const tspan = svgEl('tspan', { x: cx, dy: i === 0 ? 0 : lh }, text);
          tspan.textContent = String(line == null ? '' : line);
        });
      }
      nodeEls.set(n.id, { g, shape, node: n });
    });
    canvas.appendChild(svg);

    // 默认按 1:1 可读尺寸显示；图太宽时等比缩小适应画布宽度，图太长时纵向滚动
    let zoomManual = null; // null=自动；数字=用户手动缩放比例
    function autoScale() {
      const availW = Math.max(240, (canvas.clientWidth || 900) - 24);
      return Math.min(1, availW / vbW);
    }
    function effectiveScale() {
      if (zoomManual != null) return zoomManual;
      // 宽图默认保证可读：不低于 0.75，超出时横向滚动；点「适应」可缩放到整图可见
      return Math.max(0.75, autoScale());
    }
    function fitSize() {
      const scale = effectiveScale();
      svg.setAttribute('width', String(Math.round(vbW * scale)));
      svg.setAttribute('height', String(Math.round(vbH * scale)));
      const pctEl = $('#fc-zoom-pct');
      if (pctEl) pctEl.textContent = Math.round(scale * 100) + '%';
    }
    fitSize();
    window.addEventListener('resize', fitSize);
    const zoomOutBtn = $('#fc-zoom-out');
    const zoomInBtn = $('#fc-zoom-in');
    const zoomFitBtn = $('#fc-zoom-fit');
    if (zoomOutBtn) zoomOutBtn.addEventListener('click', () => {
      zoomManual = Math.max(0.3, Math.round((effectiveScale() - 0.15) * 100) / 100);
      fitSize();
    });
    if (zoomInBtn) zoomInBtn.addEventListener('click', () => {
      zoomManual = Math.min(2.0, Math.round((effectiveScale() + 0.15) * 100) / 100);
      fitSize();
    });
    if (zoomFitBtn) zoomFitBtn.addEventListener('click', () => {
      zoomManual = autoScale();
      fitSize();
    });

    // ── 轨迹 → 节点映射 ────────────────────────────────────────────────
    const lineMap = new Map();
    nodes.forEach(n => {
      if (n.shape === 'dot') return;
      const start = Number(n.line) || 0;
      if (!start) return;
      const end = Math.max(start, Number(n.end_line) || start);
      for (let l = start; l <= end; l++) {
        if (!lineMap.has(l)) lineMap.set(l, []);
        lineMap.get(l).push(n);
      }
    });

    function nodeForStep(st) {
      if (!st || !st.l) return null;
      const arr = lineMap.get(st.l);
      if (!arr || !arr.length) return null;
      if (st.e === 'call' && st.f && st.f !== '<module>') {
        const def = arr.find(n => n.kind === 'def' && n.func === st.f);
        if (def) return def.id;
      }
      const exactDef = arr.find(n => n.kind === 'def' && Number(n.line) === st.l);
      if (exactDef) return exactDef.id;
      const sorted = arr.slice().sort(
        (a, b) => ((Number(a.end_line) || Number(a.line) || 0) - (Number(a.line) || 0))
          - ((Number(b.end_line) || Number(b.line) || 0) - (Number(b.line) || 0))
      );
      return sorted[0].id;
    }

    const codeLines = String((data && data.code) || '').replace(/\r\n?/g, '\n').split('\n');
    const rawTrace = Array.isArray(data && data.trace) ? data.trace : [];
    const steps = rawTrace.map(st => Object.assign({}, st, { nodeId: nodeForStep(st) }));

    // ── 回放状态 ────────────────────────────────────────────────────────
    let idx = -1;
    let playing = false;
    let speed = 400;
    let timer = null;
    let destroyed = false;
    let currentId = null;
    let currentEdgeEls = [];
    const visitedNodes = new Set();

    function setPlayLabel(label) { playBtn.textContent = label; }

    function clearTimer() {
      if (timer) { clearTimeout(timer); timer = null; }
    }

    function setStatus(text, done) {
      statusEl.textContent = text;
      statusEl.classList.toggle('done', !!done);
    }

    function showNote(text) {
      if (text) {
        noteEl.textContent = text;
        noteEl.style.display = '';
      } else {
        noteEl.style.display = 'none';
        noteEl.textContent = '';
      }
    }

    function updateVars(varsObj) {
      varsEl.replaceChildren();
      const keys = varsObj ? Object.keys(varsObj) : [];
      if (!keys.length) {
        const empty = document.createElement('div');
        empty.className = 'fc-empty';
        empty.textContent = '（暂无变量）';
        varsEl.appendChild(empty);
        return;
      }
      const table = document.createElement('table');
      const tbody = document.createElement('tbody');
      const shown = keys.slice(0, 30);
      shown.forEach(k => {
        const tr = document.createElement('tr');
        const td1 = document.createElement('td');
        td1.textContent = k;
        const td2 = document.createElement('td');
        td2.textContent = String(varsObj[k]);
        tr.append(td1, td2);
        tbody.appendChild(tr);
      });
      if (keys.length > shown.length) {
        const tr = document.createElement('tr');
        const td = document.createElement('td');
        td.colSpan = 2;
        td.textContent = `…另有 ${keys.length - shown.length} 个变量未显示`;
        tr.appendChild(td);
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      varsEl.appendChild(table);
    }

    function setStepInfoEmpty(text) {
      stepInfoEl.replaceChildren();
      const div = document.createElement('div');
      div.className = 'fc-empty';
      div.textContent = text;
      stepInfoEl.appendChild(div);
    }

    function renderStepInfo(step, i) {
      stepInfoEl.replaceChildren();
      const head = document.createElement('div');
      let evText = `第 ${step.l || '?'} 行`;
      if (step.e === 'call') evText = `调用函数 ${step.f}()`;
      else if (step.e === 'return') evText = `函数 ${step.f}() 返回`;
      head.textContent = `${i + 1}/${steps.length} · ${evText}`;
      stepInfoEl.appendChild(head);

      const src = step.l ? String(codeLines[step.l - 1] || '').trim() : '';
      if (src) {
        const lineDiv = document.createElement('div');
        const code = document.createElement('code');
        code.textContent = src.length > 160 ? src.slice(0, 159) + '…' : src;
        lineDiv.appendChild(code);
        stepInfoEl.appendChild(lineDiv);
      }
      if (step.nodeId && nodeById.has(step.nodeId)) {
        const n = nodeById.get(step.nodeId);
        const nd = document.createElement('div');
        nd.style.color = '#6b7280';
        nd.style.marginTop = '3px';
        const label = String(n.label || '').replace(/\s+/g, ' ');
        nd.textContent = '流程框：' + (label.length > 120 ? label.slice(0, 119) + '…' : label);
        stepInfoEl.appendChild(nd);
      }
      if (step.e === 'call' || step.e === 'return') {
        const func = nodes.find(n => n.kind === 'def' && n.func === step.f);
        if (func) {
          const fd = document.createElement('div');
          fd.style.color = '#0f766e';
          fd.style.marginTop = '2px';
          fd.textContent = `所在函数定义：第 ${func.line} 行` + (step.d ? ` · 调用深度 ${step.d}` : '');
          stepInfoEl.appendChild(fd);
        }
      }
    }

    function findConnections(fromId, toId) {
      const direct = edgeEls.filter(e => e.from === fromId && e.to === toId);
      if (direct.length) return { edges: direct, dots: [] };
      for (const e1 of edgeEls) {
        if (e1.from !== fromId) continue;
        const midNode = nodeById.get(e1.to);
        if (!midNode || midNode.shape !== 'dot') continue;
        const e2 = edgeEls.find(e => e.from === e1.to && e.to === toId);
        if (e2) return { edges: [e1, e2], dots: [e1.to] };
      }
      return { edges: [], dots: [] };
    }

    function scrollNodeIntoView(nodeId) {
      const ce = nodeEls.get(nodeId);
      if (!ce) return;
      const r = ce.g.getBoundingClientRect();
      const cr = canvas.getBoundingClientRect();
      if (!r.width && !r.height) return;
      if (r.top < cr.top + 24 || r.bottom > cr.bottom - 24) {
        canvas.scrollTop += (r.top + r.height / 2) - (cr.top + cr.height / 2);
      }
    }

    function applyStep(i, fast) {
      const step = steps[i];
      if (!step) return;
      if (step.nodeId && step.nodeId !== currentId) {
        const prev = currentId;
        currentEdgeEls.forEach(ed => {
          ed.el.classList.remove('current');
          ed.el.classList.add('visited');
          ed.el.setAttribute('marker-end', 'url(#fc-arrow-visited)');
        });
        currentEdgeEls = [];
        if (prev) {
          const conn = findConnections(prev, step.nodeId);
          conn.dots.forEach(id => {
            const de = nodeEls.get(id);
            if (de) de.g.classList.add('visited');
          });
          conn.edges.forEach(ed => {
            ed.el.classList.add('current');
            ed.el.setAttribute('marker-end', 'url(#fc-arrow-current)');
            currentEdgeEls.push(ed);
          });
          const pe = nodeEls.get(prev);
          if (pe) {
            pe.g.classList.remove('current');
            pe.g.classList.add('visited');
          }
        }
        const ce = nodeEls.get(step.nodeId);
        if (ce) {
          ce.g.classList.add('current', 'visited');
        }
        visitedNodes.add(step.nodeId);
        currentId = step.nodeId;
        wrap.classList.add('fc-running');
      }
      if (!fast) {
        if (step.nodeId) scrollNodeIntoView(step.nodeId);
        if (step.v && typeof step.v === 'object') updateVars(step.v);
        renderStepInfo(step, i);
        if (i >= steps.length - 1) {
          let doneText = `回放完成（共 ${steps.length} 步）`;
          if (data && data.trace_truncated) doneText += ' · 轨迹已截断';
          setStatus(doneText, true);
        } else {
          setStatus(`第 ${i + 1} / ${steps.length} 步`, false);
        }
      }
    }

    function resetState() {
      clearTimer();
      playing = false;
      idx = -1;
      currentId = null;
      // 重播/重置必须清除全部已访问边（原实现只清 currentEdgeEls，之前
      // 走过的绿色边会残留在画布上）
      edgeEls.forEach(ed => {
        ed.el.classList.remove('current', 'visited');
        ed.el.setAttribute('marker-end', `url(#fc-arrow-${ed.kind})`);
      });
      currentEdgeEls = [];
      nodeEls.forEach(item => item.g.classList.remove('visited', 'current'));
      visitedNodes.clear();
      wrap.classList.remove('fc-running');
      updateVars(null);
      if (steps.length) {
        setStepInfoEmpty('点击「播放」或「单步」开始回放');
        setStatus(`共 ${steps.length} 步，准备回放`, false);
      } else if (aiGenerated) {
        setStepInfoEmpty('AI 辅助绘制（静态预览）');
        setStatus('AI 辅助流程图', false);
      } else {
        setStepInfoEmpty('没有可回放的执行轨迹');
        setStatus('无可回放轨迹', false);
      }
      setPlayLabel('▶ 播放');
    }

    function schedule() {
      clearTimer();
      if (destroyed || !playing) return;
      timer = setTimeout(() => {
        timer = null;
        if (destroyed || !playing) return;
        if (idx >= steps.length - 1) {
          playing = false;
          setPlayLabel('▶ 重播');
          return;
        }
        applyStep(++idx, false);
        if (idx >= steps.length - 1) {
          playing = false;
          setPlayLabel('▶ 重播');
        } else {
          schedule();
        }
      }, speed);
    }

    function startPlayback() {
      if (!steps.length) return;
      if (idx >= steps.length - 1) resetState();
      playing = true;
      setPlayLabel('⏸ 暂停');
      if (idx < 0) setStatus(`共 ${steps.length} 步，回放中…`, false);
      schedule();
    }

    function pausePlayback() {
      playing = false;
      clearTimer();
      setPlayLabel(idx >= steps.length - 1 ? '▶ 重播' : '▶ 播放');
    }

    // 轨迹为空时的提示
    if (!steps.length) {
      const err = errText.trim();
      if (aiGenerated) {
        showNote('该流程图由 AI 根据代码与题意辅助绘制，仅展示静态结构，无可回放执行轨迹；运行输出见右侧。');
      } else {
        showNote(err
          ? '程序没有执行到可回放的步骤（可能是语法错误或运行前即失败），右侧显示真实运行输出/报错。'
          : '程序没有可回放的执行步骤，已显示静态流程图。');
      }
      playBtn.disabled = true;
      stepBtn.disabled = true;
      endBtn.disabled = true;
      restartBtn.disabled = true;
    } else if (data && data.returncode) {
      if (data && data.trace_truncated) {
        showNote(`程序未正常结束，且轨迹仅保留前 ${steps.length} 步；已回放出错前执行过的步骤。`);
      } else {
        showNote(`程序未正常结束（退出码 ${data.returncode}），已回放出错前执行过的 ${steps.length} 个步骤。`);
      }
    } else if (data && data.trace_truncated) {
      showNote(`循环次数较多，执行轨迹仅保留前 ${steps.length} 步进行回放。`);
    }

    playBtn.addEventListener('click', () => {
      if (!steps.length) return;
      if (playing) pausePlayback();
      else startPlayback();
    });
    stepBtn.addEventListener('click', () => {
      if (!steps.length) return;
      if (playing) pausePlayback();
      else clearTimer();
      if (idx < steps.length - 1) {
        applyStep(++idx, false);
        if (idx >= steps.length - 1) setPlayLabel('▶ 重播');
      }
    });
    restartBtn.addEventListener('click', () => {
      if (!steps.length) return;
      resetState();
    });
    endBtn.addEventListener('click', () => {
      if (!steps.length) return;
      if (playing) pausePlayback();
      else clearTimer();
      while (idx < steps.length - 2) applyStep(++idx, true);
      if (idx < steps.length - 1) applyStep(++idx, false);
      setPlayLabel('▶ 重播');
    });
    speedSel.addEventListener('change', () => {
      const n = parseInt(speedSel.value, 10);
      speed = Number.isFinite(n) && n >= 50 ? n : 400;
    });
    exportBtn.addEventListener('click', () => {
      if (exportBtn.disabled) return;
      exportBtn.disabled = true;
      const doneExport = () => { if (exportBtn) exportBtn.disabled = false; };
      try {
        const clone = svg.cloneNode(true);
        clone.querySelectorAll('.visited, .current').forEach(el => el.classList.remove('visited', 'current'));
        clone.querySelectorAll('.fc-edge').forEach(el => {
          const cls = el.getAttribute('class') || '';
          const kind = cls.includes('kind-back') ? 'back' : cls.includes('kind-dashed') ? 'dashed' : 'normal';
          el.setAttribute('marker-end', `url(#fc-arrow-${kind})`);
        });
        clone.setAttribute('xmlns', SVG_NS);
        clone.setAttribute('width', String(vbW));
        clone.setAttribute('height', String(vbH));
        const styleEl = document.createElementNS(SVG_NS, 'style');
        styleEl.textContent = '.fc-shape{stroke-width:2;stroke-linejoin:round;}'
          + '.fc-edge{fill:none;stroke:#64748b;stroke-width:2;stroke-linecap:round;stroke-linejoin:round;}'
          + '.fc-edge.kind-back{stroke:#2563eb;stroke-width:1.8;stroke-dasharray:7 5;}'
          + '.fc-edge.kind-dashed{stroke:#0284c7;stroke-width:1.8;stroke-dasharray:6 4;}'
          + '.fc-edge-label{font-family:"Microsoft YaHei","PingFang SC",Arial,sans-serif;font-size:11px;fill:#475569;paint-order:stroke;stroke:#f8fafc;stroke-width:4;stroke-linejoin:round;}'
          + '.fc-label{font-family:"Microsoft YaHei","PingFang SC",Arial,sans-serif;font-size:12.5px;}';
        clone.insertBefore(styleEl, clone.firstChild);
        const bg = document.createElementNS(SVG_NS, 'rect');
        bg.setAttribute('x', String(vbX));
        bg.setAttribute('y', String(vbY));
        bg.setAttribute('width', String(vbW));
        bg.setAttribute('height', String(vbH));
        bg.setAttribute('fill', '#ffffff');
        clone.insertBefore(bg, styleEl.nextSibling);
        const xml = new XMLSerializer().serializeToString(clone);
        const img = new Image();
        img.onload = () => {
          try {
            const scale = Math.min(2, 4096 / vbW, 4096 / vbH);
            const cw = Math.max(1, Math.round(vbW * scale));
            const ch = Math.max(1, Math.round(vbH * scale));
            const c = document.createElement('canvas');
            c.width = cw; c.height = ch;
            const ctx = c.getContext('2d');
            ctx.fillStyle = '#ffffff';
            ctx.fillRect(0, 0, cw, ch);
            ctx.drawImage(img, 0, 0, cw, ch);
            c.toBlob(blob => {
              if (!blob) { doneExport(); return; }
              const a = document.createElement('a');
              const url = URL.createObjectURL(blob);
              a.href = url;
              a.download = `流程图_${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}.png`;
              document.body.appendChild(a);
              a.click();
              a.remove();
              setTimeout(() => URL.revokeObjectURL(url), 3000);
              doneExport();
              try { if (typeof window.toast === 'function') window.toast('已导出流程图 PNG'); } catch (e) {}
            }, 'image/png');
          } catch (e) {
            doneExport();
            try { if (typeof window.toast === 'function') window.toast('导出 PNG 失败', 'error'); } catch (e2) {}
          }
        };
        img.onerror = () => {
          doneExport();
          try { if (typeof window.toast === 'function') window.toast('导出 PNG 失败', 'error'); } catch (e) {}
        };
        img.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(xml);
      } catch (e) {
        doneExport();
        try { if (typeof window.toast === 'function') window.toast('导出 PNG 失败', 'error'); } catch (e2) {}
      }
    });

    resetState();
    if (steps.length) {
      // 弹出后自动开始回放；用户操作（单步/重播/关闭）会取消该定时器
      timer = setTimeout(() => {
        timer = null;
        if (!destroyed && steps.length && !playing && idx === -1) startPlayback();
      }, 450);
    }

    return {
      destroy() {
        destroyed = true;
        clearTimer();
        window.removeEventListener('resize', fitSize);
      }
    };
  }

  let _activeOverlayClose = null;

  function openOverlay(data, title) {
    // 单例：已存在流程图浮层时先关闭，避免双击叠层与 Esc 只关底层
    if (_activeOverlayClose) { try { _activeOverlayClose(); } catch (e) {} }
    const mask = document.createElement('div');
    mask.style.cssText = 'position:fixed;inset:0;z-index:9500;background:rgba(0,0,0,.5);display:flex;align-items:center;justify-content:center;padding:16px;box-sizing:border-box;';
    mask.innerHTML = `<div style="background:#fff;border-radius:12px;padding:16px;width:92vw;max-width:1240px;height:84vh;display:flex;flex-direction:column;overflow:hidden;box-shadow:0 20px 60px rgba(0,0,0,.35);">
      <div style="display:flex;align-items:center;gap:8px;flex-shrink:0;margin-bottom:8px;">
        <h3 style="margin:0;font-size:16px;color:#111827;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"></h3>
        <button type="button" data-fc-close style="padding:5px 12px;border-radius:6px;border:1px solid #d1d5db;background:#fff;font-size:12px;cursor:pointer;">关闭</button>
      </div>
      <div data-fc-body style="flex:1;min-height:0;"></div>
    </div>`;
    mask.querySelector('h3').textContent = title || '运行流程图';
    const bodyEl = mask.querySelector('[data-fc-body]');
    let ctrl = null;
    let closed = false;
    const onKey = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopImmediatePropagation();
        close();
      }
    };
    const close = () => {
      if (closed) return;
      closed = true;
      if (_activeOverlayClose === close) _activeOverlayClose = null;
      if (ctrl) { try { ctrl.destroy(); } catch (e) {} ctrl = null; }
      document.removeEventListener('keydown', onKey, true);
      if (mask.parentNode) mask.parentNode.removeChild(mask);
    };
    _activeOverlayClose = close;
    document.addEventListener('keydown', onKey, true);
    mask.addEventListener('click', (e) => { if (e.target === mask) close(); });
    mask.querySelector('[data-fc-close]').onclick = close;
    document.body.appendChild(mask);
    ctrl = mount(bodyEl, data);
    try { mask.querySelector('[data-fc-close]').focus(); } catch (e) {}
    return { destroy: close };
  }

  global.FlowchartModal = { mount, openOverlay };
})(typeof window !== 'undefined' ? window : globalThis);
