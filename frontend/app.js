// ============= 全局状态 =============
const State = {
  token: localStorage.getItem('token') || '',
  role: localStorage.getItem('role') || '',
  profile: (() => { try { return JSON.parse(localStorage.getItem('profile') || 'null'); } catch { return null; } })(),
  apiKey: localStorage.getItem('apiKey') || '',
  models: { chat: [], code: [], image: [], video: [], audio: [] },
  currentModel: null,
  currentMode: 'chat',
  currentChatId: null,
  conversations: {},
  pendingAbort: null,
  studentTab: '',  // 按账号读取，延迟到 _initAcctState() 中赋值（见下）
  adminTab: '',    // 同上
  // ── 协作状态 ──
  _collabWs: null,           // WebSocket 连接
  _collabRoom: null,         // 当前房间信息 { room_id, initiator_id, ... }
  _collabPeers: [],          // 在线同学列表
  _collabFocusedCell: null,  // 当前聚焦的 cell_id
  _collabPeerFocus: {},      // { student_id -> cell_id } 其他人的焦点
  _cellUpdateTimers: {},     // cell 防抖定时器
  _collabEnabled: null,      // 教师端全局协作开关缓存
  _collabStatusTs: 0,
  _collabConnectPromise: null,
};

const API_BASE = '';
// 前端版本标识（与后端发布版本对齐，显示于页脚版权行与控制台）
const APP_VERSION = '6.4.1';
console.log(`[AI 教学平台] 前端版本 v${APP_VERSION}`);
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const escapeHtml = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[c]));

// V5.1：本机设备标识（单机登录判定用；同一浏览器多标签页共享，换机器即不同）
function deviceId() {
  let id = '';
  try { id = localStorage.getItem('aitp_device_id') || ''; } catch {}
  if (!/^[A-Za-z0-9_-]{8,64}$/.test(id)) {
    id = (crypto.randomUUID ? crypto.randomUUID() : (Date.now().toString(36) + Math.random().toString(36).slice(2))).replace(/[^A-Za-z0-9_-]/g, '');
    try { localStorage.setItem('aitp_device_id', id); } catch {}
  }
  return id;
}
// V5.1：学生会话心跳（保持单机登录占用；令牌失效时 api() 内 401 自动登出）
let _heartbeatTimer = null;
function startHeartbeat(seconds) {
  stopHeartbeat();
  const sec = Math.max(30, Math.min(120, Number(seconds) || Number(localStorage.getItem('hbSec')) || 60));
  try { localStorage.setItem('hbSec', String(sec)); } catch {}
  // V5.1 审查修复（P3）：单机登录被顶下线无提示——他机登录/老师重置后，本机
  // 心跳 401 会被 api() 静默登出，学生端突然跳回登录页且无任何说明。
  // 在跳转后的登录页上 toast 展示后端返回的具体原因。
  const beat = () => { if (State.role === 'student' && State.token) api('/student/heartbeat', { method: 'POST' }).catch(e => { if (e && /其他机器|已被重置/.test(e.message || '')) toast(e.message, 'warn'); }); };
  beat();
  _heartbeatTimer = setInterval(beat, sec * 1000);
}
function stopHeartbeat() { if (_heartbeatTimer) { clearInterval(_heartbeatTimer); _heartbeatTimer = null; } }

// ============= 账号级 localStorage 命名空间 =============
// 同一浏览器多账号共用 localStorage，需按账号隔离「页面位置/记录」类状态，
// 否则换账号登录会读到上一个人的标签页/历史。key 形如 `ns:<base>:<accountId>`。
function _acctId() {
  // profile.id 优先（学生学号/管理员 id）；缺失时回退到角色，再不行用 'anon'。
  return (State.profile && State.profile.id) || State.role || 'anon';
}
function nsKey(base) { return `ns:${base}:${_acctId()}`; }
function nsGet(base, fallback) {
  try { const v = localStorage.getItem(nsKey(base)); return v === null ? fallback : v; }
  catch { return fallback; }
}
function nsSet(base, value) { try { localStorage.setItem(nsKey(base), value); } catch {} }

// 按「当前账号」重新载入需隔离的会话状态（标签页位置 + 媒体历史）。
// 在模块加载时、以及每次登录成功（saveSession）后调用，确保不串号。
function _initAcctState() {
  State.studentTab = nsGet('studentTab', 'chat');
  State.adminTab = nsGet('adminTab', 'overview');
  loadMediaHistory();
  // V5.3 审查修复（P1）：登录/切账号时重置运行时状态——原实现沿用上一个账号的
  // 会话 id、当前模型与附件（附件会被下一条消息发给模型并入库，造成跨账号泄漏；
  // 旧会话 id 不属于新账号时聊天区还会空白）。
  State._attachments = [];
  State.currentChatId = null;
  State.currentModel = null;
}

// ============= 媒体历史持久化 =============
// 图像/音频历史改存 localStorage，使页面离开/刷新后仍可找回并下载。
// 视频仅实时播放/下载，离开页面即自动清除，不做任何持久化
// （终审修复 P2-1/P2-2：视频字节保留在上游服务器、无法主动删除，故
// "清除"指前端不再持有引用；刷新后任务不可恢复，文案已如实说明）。
function loadMediaHistory() {
  try { State.imageHistory = JSON.parse(nsGet('imageHistory', '[]')); } catch { State.imageHistory = []; }
  try {
    // V5.3 审查修复（P1）：旧版本曾把 audioHex 写入 localStorage——载入时剥离，
    // 避免大字符串常驻内存（新版本保存时已不再持久化 hex）
    State.audioHistory = JSON.parse(nsGet('audioHistory', '[]')).map(item => {
      const { audioHex, ...rest } = item || {};
      return rest;
    });
  } catch { State.audioHistory = []; }
}
function saveImageHistory() { try { nsSet('imageHistory', JSON.stringify((State.imageHistory || []).slice(0, 30))); } catch {} }
function saveAudioHistory() {
  try {
    // V5.3 审查修复（P1）：不持久化 audioHex（单条约可达 500KB，2~3 首即逼近
    // localStorage 5MB 配额，写满后对话历史等其它 key 写入失败）——只存元数据
    // 与工作区路径；hex 仅保留在当前会话内存，供即时回放与旧版兼容。
    const slim = (State.audioHistory || []).slice(0, 20).map(item => {
      const { audioHex, ...rest } = item || {};
      return rest;
    });
    nsSet('audioHistory', JSON.stringify(slim));
  } catch {}
}
// pendingVideo 仅会话级别，不持久化到 localStorage——视频离开页面即不可再获取
// （终审修复 P2-2：原注释"刷新后可自动恢复轮询"与实际不符——刷新后内存态
// 丢失，任务无法找回；同会话内切走再切回可恢复）
function setPendingVideo(task) {
  State.pendingVideo = task;
}
// 通过后端代理把外链/代理链转成 Blob 并触发下载（学生机无外网亦可）。
async function downloadViaProxy(videoUrl, filename) {
  const proxyUrl = videoUrl.startsWith('/v1/') ? videoUrl : `/v1/download?url=${encodeURIComponent(videoUrl)}`;
  const resp = await fetch(proxyUrl, { headers: { Authorization: `Bearer ${State.apiKey}` } });
  if (!resp.ok) throw new Error('下载失败');
  const blob = await resp.blob();
  const blobUrl = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = blobUrl; a.download = filename;
  document.body.appendChild(a); a.click();
  setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(blobUrl); }, 100);
}
// 通过工作区路径下载文件：调用 /student/workspace/read 获取带 token 的 raw_url，
// 再触发下载。raw_url 每次都是新生成的（10 分钟有效），不存在过期问题。
async function downloadFromWorkspace(workspacePath, filename) {
  const r = await api(`/student/workspace/read?path=${encodeURIComponent(workspacePath)}`);
  if (!r || !r.raw_url) throw new Error('获取下载链接失败');
  const a = document.createElement('a');
  a.href = r.raw_url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => document.body.removeChild(a), 100);
}
_initAcctState();

// ============= UI 工具 =============
function toast(msg, type = 'success') {
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.textContent = msg;
  $('#toast-wrap').appendChild(el);
  setTimeout(() => el.remove(), 2800);
}
// V4.4.6（P1）：弹窗媒体资源回收公共函数——停止 video/audio 播放（释放文件
// 句柄，否则 Windows 下后端无法删除该文件）+ 回收 blob: URL（不回收则每次
// 预览泄漏一个 blob + 文件句柄）。此前回收逻辑只存在于 modal() 内部 closeModal，
// 协作邀请弹窗等覆盖/绕过路径会泄漏（累积无界监听器与 blob）。
// V4.4.6（轻微项）：JitViewer 错误处理统一（此前三处重复且缩进异常）
function _jitViewerOnError(err) {
  console.error('JitViewer error:', err);
  let msg = (err && err.message) || '未知错误';
  if (msg.includes('empty') || msg.includes('zero bytes')) msg = '文件为空（0 字节），无法预览';
  else if (msg.includes('InvalidPDFException')) msg = 'PDF 文件无效或已损坏';
  else if (msg.includes('format') || msg.includes('corrupt')) msg = '文件格式不正确或文件已损坏';
  toast('预览失败: ' + msg, 'error');
}
function _recycleModalMedia(root) {
  if (!root) return;
  root.querySelectorAll('video, audio').forEach(m => {
    try { m.pause(); m.removeAttribute('src'); m.load(); } catch (e) {}
  });
  root.querySelectorAll('img, iframe, video, audio').forEach(el => {
    const s = el.src || el.getAttribute('src') || '';
    if (s.startsWith('blob:')) { try { URL.revokeObjectURL(s); } catch (e) {} }
  });
}
// V5.3 审查修复（P2）：结果音频（TTS/音乐）blob URL 统一回收——替换结果、
// 切换模式/标签、登出时调用，避免反复合成导致 blob 内存累积与后台持续播放。
let _audioResultUrl = '';
function _disposeAudioResult() {
  try {
    for (const id of ['tts-result', 'audio-result']) {
      const box = document.getElementById(id);
      if (!box) continue;
      box.querySelectorAll('audio').forEach(a => { try { a.pause(); } catch (e) {} });
    }
  } catch (e) {}
  if (_audioResultUrl) { try { URL.revokeObjectURL(_audioResultUrl); } catch (e) {} _audioResultUrl = ''; }
}
// 修复（P2）：清空 #vid-result 前回收结果视频的 blob URL（不回收则每次切走
// 视频模式/标签页泄漏一个 blob 对象，长会话累积内存）——与 pollVideoTask 内
// "✕ 清除"按钮（2660 行）同源写法，供 switchMode 与 showStudentTab 两处调用
function _recycleVideoResultBlobs(el) {
  if (!el) return;
  el.querySelectorAll('video[src^="blob:"]').forEach(v => {
    try { URL.revokeObjectURL(v.getAttribute('src')); } catch (e) {}
  });
}

function modal(title, bodyHtml, onConfirm, opts = {}) {
  const root = $('#modal-root');
  // V4.4.6（P1）+ 终审修复（F1）：覆盖前完整关闭旧弹窗——
  // 原实现仅触发 onClose 回调并回收媒体，未移除挂载在 document/root 上的
  // keydown/遮罩 click 监听器：批改面板翻页每次覆盖泄漏一对监听器，且按 Esc
  // 时最旧的 closeModal 先触发、清空当前新弹窗内容。统一走 _closeModal 全量
  // 清理（内部含 onClose 触发 + 媒体回收 + 监听器移除）。
  if (root._closeModal) { try { root._closeModal(); } catch (e) {} }
  else {
    if (root._onModalClose) { try { root._onModalClose(); } catch (e) {} root._onModalClose = null; }
  }
  _recycleModalMedia(root);
  let modalStyle = `max-width:92vw;max-height:90vh;`;
  let scopedCSS = '';
  if (opts.width || opts.height) {
    if (opts.width) modalStyle += `width:${opts.width};`;
    if (opts.height) modalStyle += `height:${opts.height};`;
    modalStyle += 'display:flex;flex-direction:column;overflow:hidden;';
    scopedCSS = `<style>.modal-sized h3{flex-shrink:0}.modal-sized .modal-body{flex:1;overflow:auto;min-height:0}.modal-sized .actions{flex-shrink:0}</style>`;
  }
  root.innerHTML = `
    <div class="modal-mask">${scopedCSS}
      <div class="modal${opts.width||opts.height?' modal-sized':''}" style="${modalStyle}">
        <h3>${escapeHtml(title)}</h3>
        <div class="modal-body">${bodyHtml}</div>
        <div class="actions">
          <button class="btn btn-secondary" id="m-cancel"${opts.hideCancel ? ' style="display:none"' : ''}>取消</button>
          <button class="btn ${opts.danger ? 'btn-danger' : ''}" id="m-ok">${opts.okText || '确定'}</button>
        </div>
      </div>
    </div>`;
  // 关闭 modal 前先释放媒体资源（停止 video/audio 播放，断开文件句柄），
  // 否则浏览器持有的文件句柄会导致后端无法删除该文件（Windows 文件占用）
  // 修复（V4.4.4）：回收弹窗内的 blob: URL（预览/下载生成的临时对象，
  // 不回收则每次预览泄漏一个 blob + 文件句柄）
  const closeModal = () => {
    // V5.3 审查修复（P2）：身份校验——旧弹窗的异步回调完成后调用 closeModal 时，
    // 若 root 已被新弹窗接管（_closeModal 已指向新实例），不得清空新弹窗内容
    if (root._closeModal && root._closeModal !== closeModal) return;
    root._closeModal = null;
    if (root._onModalClose) { try { root._onModalClose(); } catch (e) {} root._onModalClose = null; }
    _recycleModalMedia(root);
    root.innerHTML = '';
    document.removeEventListener('keydown', onKey);
    root.removeEventListener('click', onMask);
  };
  // 注册 onClose 清理回调（关闭与覆盖场景都会触发，调用方用于移除监听器等）
  root._onModalClose = typeof opts.onClose === 'function' ? opts.onClose : null;
  // 终审修复（V4.4.6 P1）：暴露标准关闭函数——协作邀请"拒绝"等自定义按钮
  // 此前直接清空 modal-root，绕过 keydown/遮罩监听器移除与 onClose 清理，
  // 每次拒绝泄漏一对监听器；统一走 _closeModal 保持清理闭环
  root._closeModal = closeModal;
  // 终审十八批（P1）：暴露 Esc 挂起开关——body 级预览 overlay（教师资源库
  // openTfOverlay、网盘详情 JitViewer overlay）打开期间挂起本弹窗的 Esc 关闭，
  // 避免一次按键同时销毁 overlay 与底层弹窗（用户丢失浏览位置）；overlay
  // 关闭时恢复。opts.disableEsc 在 onKey 内动态读取，置位即时生效。
  root._setEscSuspended = (b) => { opts.disableEsc = !!b; };
  // V4.4.6（P1）：支持 Esc 键与点击遮罩关闭——此前无任何键盘/遮罩关闭，
  // 弹窗内回车或误点遮罩无响应；hideCancel 弹窗（如 PPTX 预览）只能点"关闭"
  // 修复（P2）：disableEsc 与 disableMask 语义拆分——disableEsc 仅禁用 Esc 关闭，
  // disableMask 仅禁用遮罩点击关闭（原实现一个选项同时禁用两者，无法单独控制；
  // 全库无调用方使用 disableEsc，拆分不影响现有行为）
  const onKey = (e) => { if (e.key === 'Escape' && !opts.disableEsc) closeModal(); };
  const onMask = (e) => { if (e.target && e.target.classList.contains('modal-mask') && !opts.disableMask) closeModal(); };
  document.addEventListener('keydown', onKey);
  root.addEventListener('click', onMask);
  $('#m-cancel').onclick = closeModal;
  $('#m-ok').onclick = async () => {
    // V5.3 审查修复（P2）：异步确认期间禁用按钮——原实现双击"确定"会并发执行
    // 两次保存（重复创建模型/作业），请求期间按 Esc 关闭后回调还可能误关新弹窗
    const okBtn = $('#m-ok', root);
    if (okBtn && okBtn.disabled) return;
    if (typeof onConfirm === 'function') {
      try {
        if (okBtn) okBtn.disabled = true;
        const ok = await onConfirm($('.modal-body', root));
        if (ok !== false) closeModal();
      } catch (e) { toast(e.message || '操作失败', 'error'); }
      finally { if (okBtn && document.body.contains(okBtn)) okBtn.disabled = false; }
    } else {
      closeModal();
    }
  };
}
// 终审修复（P2-4）：统一关闭入口——直接清空 #modal-root 会绕过 Esc/遮罩
// 监听器移除与 onClose 清理（每次泄漏监听器，嵌套弹窗时还误毁父弹窗内容）；
// 改走 modal() 暴露的 _closeModal（内部含媒体回收），不存在时回退清空
function _closeModalRoot() {
  const root = $('#modal-root');
  if (root && root._closeModal) { root._closeModal(); }
  else if (root) { root.innerHTML = ''; }
}
function confirmDlg(msg, onOk, opts = {}) {
  // opts.html=true 时按 HTML 渲染（调用方必须自行转义其中的用户输入，防 XSS）；
  // 默认纯文本安全渲染（escapeHtml 转义，传 HTML 标签会原样显示为代码）。
  const body = opts.html ? `<p>${msg}</p>` : `<p>${escapeHtml(msg)}</p>`;
  modal('请确认', body, onOk, { danger: true, okText: '确认', ...opts });
}
function copy(text) {
  // 优先使用现代 Clipboard API（更可靠，不受 DOM 选择状态影响）
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => toast('已复制')).catch(() => {
      // Clipboard API 失败时回退到 execCommand
      _copyViaExecCommand(text);
    });
    return;
  }
  _copyViaExecCommand(text);
}
function _copyViaExecCommand(text) {
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed'; ta.style.left = '-9999px'; ta.style.top = '-9999px';
  ta.style.opacity = '0';
  ta.setAttribute('readonly', '');
  document.body.appendChild(ta);
  ta.focus();
  ta.select();
  ta.setSelectionRange(0, 999999);
  const ok = document.execCommand('copy');
  document.body.removeChild(ta);
  if (ok) { toast('已复制'); }
  else { toast('复制失败，请手动复制', 'error'); }
}

// ============= 网盘文件复制链接（全局函数，供网盘和作业文件选择器复用）=============
function bindCopyLinkButtons() {
  document.querySelectorAll('.ws-copy-link-btn').forEach(btn => {
    btn.onclick = async (e) => {
      e.stopPropagation();
      const fp = btn.dataset.fp;
      const origText = btn.textContent;
      btn.textContent = '⏳ 获取中…';
      btn.disabled = true;
      try {
        const r = await api(`/student/workspace/read?path=${encodeURIComponent(fp)}`);
        const rawUrl = r.raw_url || '';
        if (!rawUrl) {
          toast('无法获取公开链接', 'error');
          return;
        }
        // 直接使用 Clipboard API（await 确保写入完成再提示）
        try {
          await navigator.clipboard.writeText(rawUrl);
        } catch {
          // Clipboard API 失败时回退到 execCommand
          const ta = document.createElement('textarea');
          try {
            ta.value = rawUrl;
            ta.style.position = 'fixed'; ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.select();
            document.execCommand('copy');
          } catch {}
          finally { if (ta.parentNode) document.body.removeChild(ta); }
        }
        toast('链接已复制，请在翻唱页面粘贴使用（10分钟内有效）');
      } catch (err) {
        toast('获取链接失败: ' + err.message, 'error');
      } finally {
        btn.textContent = origText;
        btn.disabled = false;
      }
    };
  });
}

// ============= API 调用 =============
async function api(path, opts = {}) {
  const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
  if (State.token) headers['Authorization'] = `Bearer ${State.token}`;
  // 审查 P2：统一请求超时（弱网/后端挂起时页面不再无限"加载中"）
  const ctrl = new AbortController();
  const _timeoutMs = Number(opts.timeoutMs) > 0 ? Number(opts.timeoutMs) : 30000;
  const timer = setTimeout(() => ctrl.abort(), _timeoutMs);
  const { timeoutMs: _ignoredTimeoutMs, ...fetchOpts } = opts;
  let resp;
  try {
    // 修复（P1）：内部超时的 ctrl.signal 不得覆盖调用方传入的 opts.signal——
    // nbRunCell/nbRunAll/批改面板运行各自传入自定义超时，
    // 原实现一律被 ctrl.signal 覆盖导致自定义超时全部失效
    resp = await fetch(API_BASE + path, { ...fetchOpts, headers, signal: opts.signal || ctrl.signal });
  } catch (e) {
    clearTimeout(timer);
    // 终审修复（P2-6）：调用方自定义超时（nbRunCell/nbRunAll/批改面板经
    // opts.signal 中止）保留 AbortError 名称——原实现一律转成普通 Error，
    // 调用方的 e.name === 'AbortError' 超时分支永不触发（超时提示失效，
    // 统一显示"请求超时，请重试"）。文案保持不变，仅补回名称。
    if (e.name === 'AbortError') { const err = new Error('请求超时，请重试'); err.name = 'AbortError'; throw err; }
    throw new Error(e.message || '网络错误');
  }
  clearTimeout(timer);
  const ct = resp.headers.get('content-type') || '';
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    try { const j = await resp.json(); msg = j.detail || j.error?.message || msg; } catch {}
    // V5.1 审查修复（P2）：仅"已登录会话"的 401 才自动登出——登录页输错学号/
    // 邀请码（或管理端输错密码）同样返回 401，原实现一律 logout() 整页重建，
    // 已输入的凭据被清空。登录请求发起时 State.token 必为空，据此区分。
    if (resp.status === 401 && State.token) { logout(); }
    throw new Error(msg);
  }
  return ct.includes('application/json') ? resp.json() : resp.blob();
}
async function uploadFile(path, file) {
  const fd = new FormData(); fd.append('file', file);
  // 修复 P2：上传进度提示——fetch 无上传进度事件，改用 XMLHttpRequest 以获取
  // xhr.upload.onprogress，期间在状态提示实时展示百分比（最小化：无进度条 DOM，
  // 仅提示文案；小文件秒传可能只触发一次 100%）
  const el = document.createElement('div');
  el.className = 'toast info';
  el.textContent = '上传中 0%…';
  $('#toast-wrap').appendChild(el);
  try {
    const result = await new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      // 终审修复：补请求超时——原实现无 AbortController，后端挂起时上传永久
      // 等待；大文件上传给足 5 分钟（受 nginx client_max_body_size 50m 约束）
      const timer = setTimeout(() => xhr.abort(), 300000);
      xhr.open('POST', API_BASE + path);
      if (State.token) xhr.setRequestHeader('Authorization', `Bearer ${State.token}`);
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable && el.parentNode) {
          el.textContent = `上传中 ${Math.round(e.loaded / e.total * 100)}%…`;
        }
      };
      xhr.onload = () => {
        clearTimeout(timer);
        if (xhr.status >= 200 && xhr.status < 300) {
          try { resolve(JSON.parse(xhr.responseText || '{}')); }
          catch { resolve({}); }
        } else {
          let detail = `HTTP ${xhr.status}`;
          try { const j = JSON.parse(xhr.responseText || '{}'); if (j.detail || j.error?.message) detail = j.detail || j.error?.message; } catch {}
          reject(new Error(detail));
        }
      };
      xhr.onerror = () => { clearTimeout(timer); reject(new Error('网络错误，上传失败')); };
      xhr.onabort = () => { clearTimeout(timer); reject(new Error('上传超时，请重试')); };
      xhr.send(fd);
    });
    el.textContent = '上传完成';
    return result;
  } catch (e) {
    if (el.parentNode) el.textContent = '上传失败';
    throw e;
  } finally {
    setTimeout(() => { if (el.parentNode) el.remove(); }, 1500);
  }
}
// JitViewer 文档预览 SDK 按需加载（约 10MB，不阻塞首屏；仅预览文档时注入）。
// 加载失败不抛错：调用方检查 window.JitViewer 后降级为下载提示。
let _jitViewerPromise = null;
function loadJitViewer() {
  if (window.JitViewer) return Promise.resolve();
  if (_jitViewerPromise) return _jitViewerPromise;
  _jitViewerPromise = new Promise((resolve) => {
    const s = document.createElement('script');
    s.src = '/static/lib/jit-viewer.min.js?v=20261220a';
    s.onload = () => resolve();
    s.onerror = () => { window.__jitViewerFailed = true; resolve(); };
    document.head.appendChild(s);
  });
  return _jitViewerPromise;
}

// zip 魔数校验：Blob 需通过 arrayBuffer() 异步读取。
// 修复：直接 new Uint8Array(blob) 得到的是空数组（Blob 不是 ArrayBuffer），
// 导致此前所有 zip 响应都被误判为"文件生成异常"。
async function _isZipBlob(blob) {
  if (!blob || blob.size < 4) return false;
  try {
    const head = new Uint8Array(await blob.slice(0, 4).arrayBuffer());
    return head.length >= 2 && head[0] === 0x50 && head[1] === 0x4b;
  } catch { return false; }
}

async function downloadFile(path, filename) {
  // 修复：打包/导出类接口响应异常时给出准确提示并自动重试一次——
  // 原实现对 200 但空响应/非文件内容的响应提示"无内容可下载"（误导，
  // 实际可能是生成中的瞬时失败）；现增加 zip 魔数校验、空响应重试与明确文案。
  // 终审修复：补请求超时——原实现无 AbortController，后端挂起时下载永久
  // 等待（打包/导出偶发）；导出大文件给足 2 分钟
  const dlCtrl = new AbortController();
  const dlTimer = setTimeout(() => dlCtrl.abort(), 120000);
  const doFetch = async () => {
    const resp = await fetch(API_BASE + path, { headers: State.token ? { Authorization: `Bearer ${State.token}` } : {}, signal: dlCtrl.signal });
    if (!resp.ok) {
      const ct = resp.headers.get('content-type') || '';
      if (ct.includes('application/json')) {
        try { const j = await resp.json(); throw new Error(j.detail || `HTTP ${resp.status}`); } catch (e) { if (e.message !== 'Failed to fetch') throw e; }
      }
      throw new Error(`HTTP ${resp.status}`);
    }
    return resp;
  };

  let resp;
  try {
    resp = await doFetch();
  } catch (e) {
    clearTimeout(dlTimer);
    // 401/403：登录失效提示
    if (/401|403/.test(e.message || '')) { toast('登录状态已失效，请重新登录后再试', 'error'); return; }
    if (e.name === 'AbortError') { toast('下载超时，请重试', 'error'); return; }
    toast('下载失败: ' + (e.message || '未知错误'), 'error');
    return;
  }
  const ct = resp.headers.get('content-type') || '';
  if (ct.includes('application/json')) {
    try { const j = await resp.json(); toast(j.detail || j.message || '暂无可下载内容', 'warn'); return; } catch {}
  }
  const blob = await resp.blob();
  // 下载管理器（IDM/XDM 等浏览器扩展）会拦截带 Content-Disposition 的响应并接管下载，
  // 导致 fetch 拿到 200 + 正确 content-type 但空 body。此时文件已由下载器下载，
  // 不应报错也不必重试（重试仍会被拦截）。
  if (blob.size === 0 && resp.ok && !ct.includes('application/json')) {
    clearTimeout(dlTimer);
    toast('文件已由下载器接管下载（如未收到文件，请暂时关闭 IDM 等下载扩展后重试）', 'info');
    return;
  }
  // 校验：zip 响应须以 PK 魔数开头（22 字节空 zip 也是合法 zip，但内容为空时后端已返回 404，
  // 此处主要拦截"响应被错误内容替换"的情况）；空响应自动重试一次（覆盖瞬时生成失败）
  const isZip = /zip/.test(ct);
  const looksValid = blob.size > 0 && (!isZip || await _isZipBlob(blob));
  if (!looksValid) {
    // 自动重试一次（文件生成可能尚未就绪）
    try {
      const retryResp = await doFetch();
      const retryCt = retryResp.headers.get('content-type') || '';
      if (!retryCt.includes('application/json')) {
        const retryBlob = await retryResp.blob();
        const retryOk = retryBlob.size > 0 && (!/zip/.test(retryCt) || await _isZipBlob(retryBlob));
        if (retryOk) {
          clearTimeout(dlTimer);
          const retryUrl = URL.createObjectURL(retryBlob);
          const a = document.createElement('a');
          a.href = retryUrl; a.download = filename || 'export.xlsx';
          document.body.appendChild(a); a.click();
          setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(retryUrl); }, 1000);
          return;
        }
      }
    } catch (e) { /* 重试也失败，走下方提示 */ }
    clearTimeout(dlTimer);
    toast('文件生成异常，请稍后重试（若持续失败请刷新页面）', 'warn');
    return;
  }
  clearTimeout(dlTimer);
  const blobUrl = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = blobUrl;
  a.download = filename || 'export.xlsx';
  document.body.appendChild(a);
  a.click();
  setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(blobUrl); }, 1000);
}

// ============= 鉴权 =============
function saveSession({ token, role, profile, apiKey }) {
  State.token = token; try { localStorage.setItem('token', token); } catch {}
  State.role = role; try { localStorage.setItem('role', role); } catch {}
  if (profile) { State.profile = profile; try { localStorage.setItem('profile', JSON.stringify(profile)); } catch {} }
  if (apiKey) { State.apiKey = apiKey; try { localStorage.setItem('apiKey', apiKey); } catch {} }
  // 账号已确定，按当前账号载入隔离状态（标签页位置 + 媒体历史），避免沿用上一个账号的位置。
  _initAcctState();
}
function logout() {
  // 终审修复（F3）：登出重建页面前的弹窗完整关闭——否则 modal-root 上挂载的
  // keydown/遮罩监听器随 body 重建残留，新页面按 Esc 会误清空后续弹窗
  _closeModalRoot();
  collabDisconnect();
  stopHeartbeat();
  // V5.1：通知后端释放单机登录会话（令牌已失效时后端也返回成功；不阻塞登出）
  if (State.role === 'student' && State.token) {
    try { fetch(API_BASE + '/student/logout', { method: 'POST', keepalive: true, headers: { Authorization: `Bearer ${State.token}` } }).catch(() => {}); } catch {}
  }
  localStorage.removeItem('token'); localStorage.removeItem('role');
  localStorage.removeItem('profile'); localStorage.removeItem('apiKey');
  State.token = ''; State.role = ''; State.profile = null; State.apiKey = '';
  // 标签页/媒体历史已改为按账号分桶存储（ns:*），登出无需清除磁盘数据，
  // 仅复位内存中的运行时状态即可（下次登录由 _initAcctState 按新账号重载）。
  State.studentTab = 'chat'; State.adminTab = 'overview';
  State.imageHistory = []; State.audioHistory = [];
  // V5.3 审查修复（P1）：清空附件/会话/模型选择，防跨账号数据泄漏到登录页或下个账号
  State._attachments = [];
  State.currentChatId = null; State.currentModel = null;
  _disposeAudioResult();
  // 审查 P2：登出清视频轮询状态——原实现轮询循环在登出后醒来仍发一次
  // 请求（apiKey 已清 → 401 提示出现在登录页）
  State.currentMode = ''; State.pendingVideo = null;
  // 终审修复（P1-4）：登出残留跨账号数据——笔记本（代码 cells/会话）与文件
  // 管理器目录均为内存态，不复位则下一个账号登录后会看到上一个账号的代码与
  // 路径；与初始值（见"Notebook 状态"一节）保持一致
  State._notebook = { cells: [], sessionId: 'nb-' + Date.now() };
  State._fmCwd = '';
  // 终审修复（P2-2）：登出一并移除文件管理页的 Ctrl+S 监听——document 级
  // 监听不随 body 重建清理，残留会触发已失效的 saveCurrentFile 闭包
  if (State._fmKeyHandler) { document.removeEventListener('keydown', State._fmKeyHandler); State._fmKeyHandler = null; }
  render();
}

// ============= 路由（极简） =============
function render() {
  // 终审修复（F3）：页面整体重建前关闭弹窗（与 logout 同因——body 重建时
  // document 级 keydown 监听器不会随之销毁）
  _closeModalRoot();
  let result;
  if (!State.token) result = renderLogin();
  else if (State.role === 'admin') result = renderAdmin();
  else result = renderStudent();
  ensureCopyright();
  return result;
}

// 版权页脚：renderLogin/renderStudent/renderAdmin 均整体替换 document.body.innerHTML，
// 会清掉静态页脚，故每次渲染后补挂一次，保证所有页面都显示版权归属。
function ensureCopyright() {
  let el = document.getElementById('app-copyright');
  if (!el) {
    el = document.createElement('div');
    el.id = 'app-copyright';
    el.className = 'app-copyright';
  }
  // 2026-12-20 授权改版：代码 Non-Commercial / 文档 CC BY-NC 4.0
  // （此前为 MIT；页脚文案与 LICENSE 同步，含权利人联系方式）
  el.textContent = `© 2026 YINJUN 版权所有 · 师生免费 · 商用需授权（188878477@qq.com）· v${APP_VERSION}`;
  document.body.appendChild(el); // 移到 body 末尾，确保不被视图内容覆盖
}

// ============= 登录页 =============
function renderLogin() {
  document.body.innerHTML = `
    <div class="login-wrap">
      <div class="login-card">
        <h1>🎓 多模型 AI 聚合教学平台</h1>
        <p class="sub">为课堂教学定制 · 支持文本对话与编程辅助</p>
        <div class="tabs">
          <button id="tab-stu" class="active">学生登录</button>
          <button id="tab-tea">教师登录</button>
        </div>
        <div id="form-stu">
          <div class="form-group"><label>学号</label><input id="sid" placeholder="请输入学号" /></div>
          <div class="form-group"><label>邀请码</label><div style="position:relative;"><input id="invite" type="password" placeholder="例如 INV-JK2101-A3F8K2" style="width:100%;padding-right:36px;" /><span id="toggle-invite" style="position:absolute;right:10px;top:50%;transform:translateY(-50%);cursor:pointer;user-select:none;font-size:14px;color:#9ca3af;" title="显示/隐藏">👁</span></div></div>
          <button class="btn btn-block" id="login-stu">进入</button>
        </div>
        <div id="form-tea" class="hidden">
          <div class="form-group"><label>用户名</label><input id="u" placeholder="admin" /></div>
          <div class="form-group"><label>密码</label><input id="p" type="password" /></div>
          <button class="btn btn-block" id="login-tea">登录</button>
        </div>
      </div>
    </div>
    <div id="toast-wrap" class="toast-wrap"></div>
    <div id="modal-root"></div>`;
  $('#tab-stu').onclick = () => { $('#tab-stu').classList.add('active'); $('#tab-tea').classList.remove('active'); $('#form-stu').classList.remove('hidden'); $('#form-tea').classList.add('hidden'); };
  $('#tab-tea').onclick = () => { $('#tab-tea').classList.add('active'); $('#tab-stu').classList.remove('active'); $('#form-tea').classList.remove('hidden'); $('#form-stu').classList.add('hidden'); };
  $('#toggle-invite').onclick = () => {
    const inp = $('#invite');
    const tog = $('#toggle-invite');
    if (inp.type === 'password') { inp.type = 'text'; tog.textContent = '🙈'; }
    else { inp.type = 'password'; tog.textContent = '👁'; }
  };
  // V4.4.6（P1）：登录按钮防重复提交——此前快速双击/慢网会并发发出两个登录
  // 请求（聊天发送有 1500ms 冷却、改密有 disabled 锁，登录缺失），用户感知为
  // "点了没反应"再点一次。提交期间禁用按钮，失败后恢复。
  const lockLoginBtn = (btn, lock) => {
    if (lock) { btn.disabled = true; btn.style.opacity = '0.6'; }
    else { btn.disabled = false; btn.style.opacity = ''; }
  };
  $('#login-stu').onclick = async () => {
    const btn = $('#login-stu');
    const sid = $('#sid').value.trim();
    const code = $('#invite').value.trim();
    if (!sid) return toast('请输入学号', 'warn');
    if (!code) return toast('请输入邀请码', 'warn');
    if (btn.disabled) return;
    lockLoginBtn(btn, true);
    try {
      const r = await api('/student/login', { method: 'POST', body: JSON.stringify({ student_id: sid, invite_code: code, device_id: deviceId() }) });
      saveSession({ token: r.token, role: 'student', profile: r.profile });
      try { localStorage.setItem('hbSec', String(r.heartbeat_seconds || 60)); } catch {}
      const keys = await api('/student/keys');
      saveSession({ token: r.token, role: 'student', profile: r.profile, apiKey: keys[0]?.api_key || '' });
      render();
    } catch (e) {
      lockLoginBtn(btn, false);
      toast(e.message, 'error');
    }
  };
  $('#login-tea').onclick = async () => {
    const btn = $('#login-tea');
    if (btn.disabled) return;
    lockLoginBtn(btn, true);
    try {
      const r = await api('/admin/login', { method: 'POST', body: JSON.stringify({ username: $('#u').value, password: $('#p').value }) });
      saveSession({ token: r.token, role: 'admin', profile: { username: r.username } });
      render();
    } catch (e) {
      lockLoginBtn(btn, false);
      toast(e.message, 'error');
    }
  };
}

// ============= 学生界面 =============
async function renderStudent() {
  document.body.innerHTML = `
    <div class="app-layout">
      <div class="topbar">
        <div class="brand">🎓 AI 教学平台</div>
        <div class="right">
          <span>${escapeHtml(State.profile?.class_name || '')}</span>
          <span>👤 ${escapeHtml(State.profile?.name || '')}</span>
          <span class="badge" id="month-tokens">本月 0 tokens</span>
          <span class="badge" id="hourly-remaining" style="background:#f59e0b;color:#fff;font-weight:600;"></span>
          <button class="btn btn-sm btn-secondary" id="reset-code">设置邀请码</button>
          <button class="btn btn-sm btn-secondary" id="logout">退出</button>
        </div>
      </div>
      <div class="main">
        <div class="sidebar">
          <div class="nav-item active" data-tab="chat">💬 AI 对话</div>
          <div class="nav-item" data-tab="files">☁️ 我的网盘</div>
          <div class="nav-item" data-tab="assignments">📋 我的作业</div>
          <div class="nav-item" data-tab="python-bank">🧪 Python 题库</div>
          <div class="nav-sep"></div>
          <div class="model-search"><input id="model-q" placeholder="🔍 搜索模型" /></div>
          <div class="group-title" data-section="chat" style="cursor:pointer;"><span class="fold-icon">▾</span> 💬 通用对话</div>
          <div class="model-list" id="chat-models"></div>
          <div class="group-title" data-section="code" style="cursor:pointer;"><span class="fold-icon">▸</span> 💻 编程辅助</div>
          <div class="model-list" id="code-models" style="display:none;"></div>
          <div class="group-title" data-section="image" style="cursor:pointer;"><span class="fold-icon">▸</span> 🎨 图像模型 <span class="notice-toggle" data-notice="notice-image" style="cursor:pointer;font-size:11px;color:#9ca3af;">ℹ️ 说明 ▾</span></div>
          <div class="model-list" id="image-models" style="display:none;"></div>
          <div class="notice-text" id="notice-image" style="display:none;padding:2px 12px 6px;font-size:11px;color:#9ca3af;line-height:1.5;">支持 GPT-Image / DALL·E / Nano Banana / Gemini / Grok Image / Seedream / 通义万相 Qwen-Image 等文生图（generations），暂不支持 edits/variations</div>
          <div class="group-title" data-section="video" style="cursor:pointer;"><span class="fold-icon">▸</span> 🎬 视频模型 <span class="notice-toggle" data-notice="notice-video" style="cursor:pointer;font-size:11px;color:#9ca3af;">ℹ️ 说明 ▾</span></div>
          <div class="model-list" id="video-models" style="display:none;"></div>
          <div class="notice-text" id="notice-video" style="display:none;padding:2px 12px 6px;font-size:11px;color:#9ca3af;line-height:1.5;">支持 Sora 2 / 可灵 / Seedance / 通义万相 / 海螺 / Veo / Agnes 等异步视频模型，由教师在模型管理中配置协议并启用</div>
          <div class="group-title" data-section="audio" style="cursor:pointer;"><span class="fold-icon">▸</span> 🎵 音频模型 <span class="notice-toggle" data-notice="notice-audio" style="cursor:pointer;font-size:11px;color:#9ca3af;">ℹ️ 说明 ▾</span></div>
          <div class="model-list" id="audio-models" style="display:none;"></div>
          <div class="notice-text" id="notice-audio" style="display:none;padding:2px 12px 6px;font-size:11px;color:#9ca3af;line-height:1.5;">支持 MiniMax 音乐生成、语音识别（ASR：腾讯/阿里/字节/讯飞等）与语音合成（TTS），请在模型管理中添加并启用音频模型</div>
        </div>
        <div style="flex:1; display:flex; flex-direction:column; min-width:0;">
          <div class="mode-tabs">
            <button class="mode-btn active" data-mode="chat" id="mode-chat">💬 对话</button>
            <button class="mode-btn" data-mode="code" id="mode-code">💻 编程</button>
            <button class="mode-btn" data-mode="image" id="mode-image">🎨 图片</button>
            <button class="mode-btn" data-mode="video" id="mode-video">🎬 视频</button>
            <button class="mode-btn" data-mode="audio" id="mode-audio">🎵 音频</button>
          </div>
          <div id="student-main" style="flex:1; min-height:0; overflow:auto;"></div>
          <div class="status-bar">
            <span>我的 API Key：<span class="key-box" id="my-key">${escapeHtml(State.apiKey || '加载中…')}</span> <span class="copy-btn" id="copy-key">📋 复制</span></span>
            <a href="#" id="how-use">如何在 Cursor / ChatBox 等客户端使用？</a>
          </div>
        </div>
      </div>
    </div>
    <div id="toast-wrap" class="toast-wrap"></div>
    <div id="modal-root"></div>`;
  $('#logout').onclick = logout;
  startHeartbeat();
  $('#reset-code').onclick = async () => {
    modal('设置邀请码', '<p style="margin-bottom:12px;color:#6b7280;font-size:14px;">设置一个您容易记住的邀请码，用于下次登录。请勿与他人分享。</p><div class="form-group"><label>新邀请码</label><input id="new-code-input" class="form-input" placeholder="至少6位字母或数字" maxlength="30" style="width:100%;padding:8px;"></div><div class="form-group"><label>确认邀请码</label><input id="new-code-confirm" class="form-input" placeholder="再次输入确认" maxlength="30" style="width:100%;padding:8px;"></div>', async () => {
      try {
        const code = document.getElementById('new-code-input').value.trim();
        const confirm = document.getElementById('new-code-confirm').value.trim();
        // V5.1 审查修复（P2）：modal 确认回调 return toast(...) 返回 undefined≠false，
        // 校验失败弹窗仍被关闭、输入丢失——改为 toast 后显式 return false 保持弹窗
        if (!code) { toast('请输入新邀请码', 'warn'); return false; }
        if (code.length < 6) { toast('邀请码至少需要6个字符', 'warn'); return false; }
        if (code !== confirm) { toast('两次输入的邀请码不一致', 'warn'); return false; }
        const r = await api('/student/reset-code', { method: 'POST', body: JSON.stringify({ new_code: code }) });
        // 终审修复（P2）：重置邀请码会吊销旧令牌（后端 token_version +1），
        // 主动登出并提示，避免学生在下次操作时才被 401 登出
        toast('邀请码设置成功：' + r.invite_code + '，请使用新邀请码重新登录');
        copy(r.invite_code);
        setTimeout(logout, 800);
      } catch (e) { toast(e.message, 'error'); }
    }, { okText: '确认设置', hideCancel: false });
  };

  // 修复 L3：apiKey 为空时提示而非复制空字符串
  $('#copy-key').onclick = () => {
    if (!State.apiKey) return toast('暂无可复制的 API Key，请先创建虚拟密钥', 'warn');
    copy(State.apiKey);
  };
  // 侧边栏分区折叠/展开
  window._sidebarToggle = (section, show) => {
    const ml = document.getElementById(section + '-models');
    if (ml) ml.style.display = show ? '' : 'none';
    const notice = document.getElementById('notice-' + section);
    if (notice && !show) notice.style.display = 'none';
    const title = document.querySelector(`.group-title[data-section="${section}"]`);
    const icon = title && title.querySelector('.fold-icon');
    if (icon) icon.textContent = show ? '▾' : '▸';
  };
  document.querySelectorAll('.group-title[data-section]').forEach(el => {
    el.onclick = (e) => {
      if (e.target.closest('.notice-toggle')) return;
      const section = el.dataset.section;
      const ml = document.getElementById(section + '-models');
      const isOpen = ml && ml.style.display !== 'none';
      window._sidebarToggle(section, !isOpen);
    };
  });
  // 说明文字折叠/展开（不触发分区折叠）
  document.querySelectorAll('.notice-toggle').forEach(el => {
    el.onclick = (e) => {
      e.stopPropagation();
      const notice = document.getElementById(el.dataset.notice);
      if (!notice) return;
      const hidden = notice.style.display === 'none';
      notice.style.display = hidden ? 'block' : 'none';
      el.innerHTML = hidden ? 'ℹ️ 说明 ▴' : 'ℹ️ 说明 ▾';
    };
  });
  $('#how-use').onclick = async e => {
    e.preventDefault();
    let baseUrl = `${location.origin}/v1`;
    try {
      const ps = await api('/api/public-settings');
      if (ps.public_base_url) baseUrl = `${ps.public_base_url.replace(/\/+$/, '')}/v1`;
    } catch {}
    const rootUrl = baseUrl.replace(/\/v1$/, '');
    modal('客户端使用说明', `
    <p>本平台兼容 OpenAI 格式，可在 Cursor / ChatBox / Cherry Studio 等任何支持 OpenAI 兼容接口的客户端中使用：</p>
    <ol style="padding-left:20px; line-height:2;">
      <li><b>Base URL</b>：<code>${escapeHtml(baseUrl)}</code></li>
      <li><b>API Key</b>：上方显示的 sk-ant- 开头的密钥</li>
      <li>选择教师授权过的模型即可对话</li>
    </ol>
    <p style="margin-top:10px;"><b>Claude Code</b>（需选用教师配置为 Anthropic 格式的模型）：</p>
    <pre style="background:#f3f4f6;padding:8px;border-radius:6px;font-size:12px;white-space:pre-wrap;">set ANTHROPIC_BASE_URL=${escapeHtml(rootUrl)}
set ANTHROPIC_API_KEY=你的 API Key
set ANTHROPIC_MODEL=模型 ID（如 claude-opus-4-8）
set ANTHROPIC_DEFAULT_HAIKU_MODEL=同上（后台任务用，未授权的模型会报 403）
claude</pre>
    <p style="margin-top:10px;"><b>Codex</b>（需选用 OpenAI 格式的模型），在 <code>~/.codex/config.toml</code> 中：</p>
    <pre style="background:#f3f4f6;padding:8px;border-radius:6px;font-size:12px;white-space:pre-wrap;">model = "模型 ID"
model_provider = "aitp"
[model_providers.aitp]
name = "AI 教学平台"
base_url = "${escapeHtml(baseUrl)}"
env_key = "AITP_API_KEY"
wire_api = "responses"</pre>
    <p style="font-size:12px;color:#6b7280;">并设置环境变量 AITP_API_KEY=你的 API Key。每次请求计入每小时次数。</p>`, () => {}); };

  try {
    const prof = await api('/student/profile');
    // V4.4.6（P1）：await 期间用户可能已退出/切页（logout() 重渲染登录页），
    // 续行对已销毁 DOM 解引用会抛未捕获异常——先确认页面仍是学生态
    if (!State || State.role !== 'student' || !$('#month-tokens')) return;
    $('#month-tokens').textContent = `本月 ${Number(prof.month_tokens||0).toLocaleString()} tokens`;
    const hrEl = $('#hourly-remaining');
    if (prof.hourly_limit > 0) {
      hrEl.textContent = `⏱ 剩余 ${prof.hourly_remaining}/${prof.hourly_limit} 次/时`;
      if (prof.hourly_remaining <= 5) {
        hrEl.style.background = '#ef4444';
      } else if (prof.hourly_remaining <= Math.floor(prof.hourly_limit * 0.3)) {
        hrEl.style.background = '#f97316';
      }
    } else {
      hrEl.style.display = 'none';
    }
  } catch {
    if (State && State.role === 'student' && $('#month-tokens')) {
      $('#hourly-remaining').textContent = '加载失败';
      $('#month-tokens').textContent = '---';
    }
  }

  await loadStudentModels();
  // 模式按钮
  $$('.mode-btn').forEach(b => b.onclick = () => switchMode(b.dataset.mode));
  // 学生侧边栏导航
  $$('.sidebar .nav-item').forEach(el => el.onclick = () => {
    $$('.sidebar .nav-item').forEach(x => x.classList.remove('active'));
    el.classList.add('active');
    showStudentTab(el.dataset.tab);
  });
  const initTab = State.studentTab || 'chat';
  $$('.sidebar .nav-item').forEach(x => x.classList.toggle('active', x.dataset.tab === initTab));
  showStudentTab(initTab);
}

async function loadStudentModels() {
  const myGen = _stuTabGen;
  try {
    State.models = await api('/student/models');
    if (_stuTabGen !== myGen) return;  // 标签已切换，丢弃过期结果
    renderModelList();
  } catch (e) { toast(e.message, 'error'); }
}
function renderModelList() {
  const q = ($('#model-q')?.value || '').toLowerCase();
  const renderGroup = (root, list) => {
    root.innerHTML = '';
    list.filter(m => !q || m.model_name.toLowerCase().includes(q) || m.provider.toLowerCase().includes(q)
      || (m.model_id || '').toLowerCase().includes(q)).forEach(m => {
      const card = document.createElement('div');
      card.className = 'model-card' + (State.currentModel?.model_id === m.model_id ? ' active' : '');
      // V6.0：同名模型跨厂商时显示厂商；平台别名与上游名不同时一并展示
      const subParts = [m.provider || ''];
      if (m.upstream_model_id && m.upstream_model_id !== m.model_id) subParts.push('上游 ' + m.upstream_model_id);
      const subLine = subParts.filter(Boolean).join(' · ');
      card.innerHTML = `<div class="name">${escapeHtml(m.model_name)} ${m.is_chinese ? '🇨🇳' : ''}</div>`
        + (subLine ? `<div style="font-size:11px;color:#9ca3af;margin-top:2px;word-break:break-all;">${escapeHtml(subLine)}</div>` : '');
      card.onclick = () => {
        State.currentModel = m;
        const targetMode = (m.model_type === 'code') ? 'code' : (m.model_type === 'image') ? 'image' : (m.model_type === 'video') ? 'video' : (m.model_type === 'audio') ? 'audio' : 'chat';
        switchMode(targetMode);
        renderModelList();
      };
      root.appendChild(card);
    });
  };
  renderGroup($('#chat-models'), State.models.chat);
  renderGroup($('#code-models'), State.models.code);
  renderGroup($('#image-models'), State.models.image);
  renderGroup($('#video-models'), State.models.video);
  renderGroup($('#audio-models'), State.models.audio);
  if ($('#model-q')) {
    // V5.3 审查修复（P2）：搜索输入防抖 150ms（原每键全量重建五个模型分组）
    let _mqTimer = null;
    $('#model-q').oninput = () => { clearTimeout(_mqTimer); _mqTimer = setTimeout(renderModelList, 150); };
  }
}

async function switchMode(mode) {
  const prevMode = State.currentMode;
  State.currentMode = mode;
  // V5.3 审查修复（P2）：切模式时暂停并回收结果音频 blob URL
  _disposeAudioResult();
  // 自动展开对应侧边栏分区，折叠其余
  ['chat','code','image','video','audio'].forEach(s => {
    window._sidebarToggle(s, s === mode);
  });
  // 编程模式：优先用 code 模型，没有则保留 chat 模型
  if (mode === 'code') {
    const cur = State.currentModel;
    if (cur && cur.model_type === 'code') { /* 已是 code 模型，保持 */ }
    else if (State.models.code.length > 0) {
      State.currentModel = State.models.code[0];
    }
    // 没有 code 模型 → 保持之前选中的 chat 模型（不做改变）
  }
  // 对话/图片模式：自动选对应类型的第一个模型
  if (mode === 'chat' && State.models.chat.length > 0) {
    const cur = State.currentModel;
    if (!cur || cur.model_type !== 'chat') State.currentModel = State.models.chat[0];
  }
  if (mode === 'image' && State.models.image.length > 0) {
    const cur = State.currentModel;
    if (!cur || cur.model_type !== 'image') State.currentModel = State.models.image[0];
  }
  if (mode === 'video' && State.models.video.length > 0) {
    const cur = State.currentModel;
    if (!cur || cur.model_type !== 'video') State.currentModel = State.models.video[0];
  }
  if (mode === 'audio' && State.models.audio.length > 0) {
    const cur = State.currentModel;
    if (!cur || cur.model_type !== 'audio') State.currentModel = State.models.audio[0];
  }
  if (!State.currentModel) {
    const allModels = [...State.models.chat, ...State.models.code, ...State.models.image, ...State.models.video, ...State.models.audio];
    State.currentModel = allModels[0] || null;
  }
  // 更新模式按钮高亮
  $$('.mode-btn').forEach(b => b.classList.toggle('active', b.dataset.mode === mode));
  // 离开代码模式时自动停止 Kernel
  if (prevMode === 'code' && mode !== 'code') {
    try { await api('/student/notebook/stop', { method: 'POST', body: JSON.stringify({ session_id: State._notebook?.sessionId || 'default' }) }); } catch {}
  }
  // 进入代码模式时自动启动 Kernel
  if (mode === 'code' && prevMode !== 'code') {
    api('/student/notebook/start', { method: 'POST', body: JSON.stringify({ session_id: State._notebook?.sessionId || 'default' }) }).catch(()=>{});
    // 协作开启时才连接 WebSocket
    _getCollabStatus().then(status => {
      if (status.enabled) collabConnect();
    }).catch(()=>{});
  }
  // 离开代码模式时断开协作 WebSocket
  if (prevMode === 'code' && mode !== 'code') {
    collabDisconnect();
  }
  // 离开视频模式：仅停止轮询（pollVideoTask 内部检测模式自动退出），
  // 不清除 pendingVideo 记录——恢复分支（renderVideoPane 2434 行）依赖该
  // 记录在切回时自动恢复轮询（审查 P1：原实现先 setPendingVideo(null)
  // 再检查记录，恢复逻辑是死代码——视频任务 1~10 分钟且上游持续计费，
  // 中途切走结果永久丢失费用照扣）。记录由 pollVideoTask 在完成/失败/
  // 超时分支清理，切回时超过 12 分钟（elapsed ≥ 720000）也会自动清除。
  if (prevMode === 'video' && mode !== 'video') {
    const vr = $('#vid-result'); if (vr) { _recycleVideoResultBlobs(vr); vr.innerHTML = ''; }
  }
  if (mode === 'chat') renderChatPane();
  else if (mode === 'code') renderCodePane();
  else if (mode === 'image') renderImagePane();
  else if (mode === 'video') renderVideoPane();
  else if (mode === 'audio') renderAudioPane();
}

// ----- 对话历史 -----
// ============= 对话存储（终审修复 P2-4：拆分存储 + 防抖落盘 + 一次性迁移）=============
// 旧结构：单个 `convs` key 存放全部账号的全部会话（含 base64 图片附件），
// 任何一条消息变化都整体 JSON.stringify + 写回——图片多时单次可达数 MB，
// 主线程卡顿且极易触发配额上限。新结构：
//   convs:index            → { sid: [会话元数据] }（仅 id/title/model/createdAt，轻量）
//   convs:item:<sid>:<cid> → 单个会话完整内容（含附件）
// 保存只写「索引 + 有变化的会话条目」，并做 2.5s 防抖合并（trailing 语义，
// 最后一次保存必然落盘）；页面卸载（beforeunload）前强制写盘一次；
// 旧 `convs` key 在首次加载时一次性迁移到新结构（全部成功才删除旧 key，
// 任一失败则保留旧 key 由加载路径回退，任何情况下不丢数据）。
// 审查 P2（保留）：localStorage 数据损坏（其他页面/扩展写入异常值、历史版本
// 半写残留）时 JSON.parse 抛错会中断整个聊天功能——统一安全解析
function _parseConvs() {
  try {
    const all = JSON.parse(localStorage.getItem('convs') || '{}');
    return all && typeof all === 'object' ? all : {};
  } catch { return {}; }
}
function _readConvsIndex() {
  try {
    const v = JSON.parse(localStorage.getItem('convs:index') || 'null');
    return v && typeof v === 'object' ? v : {};
  } catch { return {}; }
}
function _convsItemKey(sid, cid) { return `convs:item:${sid}:${cid}`; }
// 读取会话条目：优先内存缓存（防抖写盘期间内存态即时可见，读取不依赖
// localStorage 的旧数据），其次读分条目 key，损坏时返回 null
function _readConvsItem(sid, cid) {
  const cacheKey = `${sid}:${cid}`;
  const mem = _convsItemCache.get(cacheKey);
  if (mem !== undefined) {
    try { return JSON.parse(mem); } catch {}
  }
  try {
    const c = JSON.parse(localStorage.getItem(_convsItemKey(sid, cid)) || 'null');
    return c && typeof c === 'object' ? c : null;
  } catch { return null; }
}
// 一次性迁移：旧 `convs`（全量结构）→ 索引 + 分条目。仅当全部会话条目都写
// 成功才写索引并删除旧 key；任一失败则保持旧 key，加载路径回退旧结构
function _migrateConvsStorage() {
  let all = null;
  try { all = JSON.parse(localStorage.getItem('convs') || 'null'); } catch {}
  if (!all || typeof all !== 'object') return;
  const sids = Object.keys(all).filter(sid => Array.isArray(all[sid]));
  if (sids.length === 0) { try { localStorage.removeItem('convs'); } catch {} return; }
  const newIndex = _readConvsIndex();
  let allOk = true;
  for (const sid of sids) {
    const list = all[sid];
    const entries = [];
    let sidOk = true;
    for (const c of list) {
      if (!c || c.id == null) continue;
      try { localStorage.setItem(_convsItemKey(sid, c.id), JSON.stringify(c)); }
      catch (e) { sidOk = false; break; }
      entries.push({ id: c.id, title: c.title || '新对话', model: c.model || '', createdAt: c.createdAt || 0 });
    }
    if (!sidOk) { allOk = false; continue; }
    // 与可能已存在的部分索引合并（去重，迁移数据优先），与 upsertConv 上限一致保留 50 条
    const seen = new Set(entries.map(e => e.id));
    const merged = entries.concat((Array.isArray(newIndex[sid]) ? newIndex[sid] : []).filter(e => e && !seen.has(e.id)));
    newIndex[sid] = merged.slice(0, 50);
  }
  if (allOk) {
    try { localStorage.setItem('convs:index', JSON.stringify(newIndex)); } catch {}
    try { localStorage.removeItem('convs'); } catch {}
  }
}
// 本会话已落盘条目的序列化缓存：判断"哪些会话有变化需要写回" + 防抖期间的内存态
const _convsItemCache = new Map();
// 防抖期间的索引内存态：写盘前 loadConvs 也能立即看到最新会话列表
const _convsIndexMem = {};
let _convsPersistTimer = null;    // 防抖定时器
let _convsPersistPayload = null;  // 待落盘 { sid, index, items, dropIds }
function _flushConvsPersist() {
  if (_convsPersistTimer) { clearTimeout(_convsPersistTimer); _convsPersistTimer = null; }
  const payload = _convsPersistPayload;
  if (!payload) return;
  _convsPersistPayload = null;
  const { sid, index, items, dropIds } = payload;
  // 1. 索引（轻量元数据，通常不会超限）
  let indexOk = true;
  const cur = _readConvsIndex();
  cur[sid] = index;
  try { localStorage.setItem('convs:index', JSON.stringify(cur)); } catch (e) { indexOk = false; }
  // 2. 有变化的会话条目（单条写盘；超限时仅剥离该会话超大图片附件降级，
  // 不再影响其他会话——保留原 saveConvs 的降级逻辑）
  for (const it of items) {
    const cacheKey = `${sid}:${it.c.id}`;
    try {
      localStorage.setItem(_convsItemKey(sid, it.c.id), it.json);
      _convsItemCache.set(cacheKey, it.json);
    } catch (e) {
      let stripped = 0;
      const slim = JSON.parse(it.json);
      (slim.messages || []).forEach(m => {
        if (Array.isArray(m.content)) m.content = m.content.map(p => {
          if (p.type === 'image_url' && p.image_url && typeof p.image_url.url === 'string' && p.image_url.url.length > 400000) {
            stripped++;
            return { type: 'text', text: `[图片附件未保存（过大）]` };
          }
          return p;
        });
      });
      try {
        const slimJson = JSON.stringify(slim);
        localStorage.setItem(_convsItemKey(sid, it.c.id), slimJson);
        _convsItemCache.set(cacheKey, slimJson);
        if (stripped > 0) toast(`图片附件过大未保存（${stripped} 张），对话文本已保存`, 'warn');
      } catch (e2) {
        // 两次写盘都失败：作废内存缓存，使后续 saveConvs 会重新尝试该条目
        _convsItemCache.delete(cacheKey);
        toast('对话历史超出浏览器存储上限，本次未保存', 'warn');
      }
    }
  }
  // 3. 清理索引中已移除的会话条目（删除会话时回收其 item key）
  for (const id of dropIds) {
    try { localStorage.removeItem(_convsItemKey(sid, id)); } catch {}
    _convsItemCache.delete(`${sid}:${id}`);
  }
  if (!indexOk) toast('对话历史超出浏览器存储上限，本次未保存', 'warn');
}
function loadConvs() {
  const sid = State.profile?.id || 0;
  // 新结构：索引（元数据）+ 分条目；防抖写盘期间用内存态索引保证即时可见
  const index = Object.prototype.hasOwnProperty.call(_convsIndexMem, sid) ? _convsIndexMem[sid] : _readConvsIndex();
  if (Array.isArray(index[sid]) && index[sid].length > 0) {
    const list = [];
    for (const m of index[sid]) {
      const c = _readConvsItem(sid, m.id);
      if (c) list.push(c);  // 条目损坏/缺失时跳过，不中断整个列表
    }
    return list;
  }
  if (Array.isArray(index[sid]) && index[sid].length === 0) return [];
  // 兼容旧结构（一次性迁移未完成/失败时的回退）
  return Array.isArray(_parseConvs()[sid]) ? _parseConvs()[sid] : [];
}
function saveConvs(list) {
  const sid = State.profile?.id || 0;
  const arr = Array.isArray(list) ? list : [];
  const index = arr.map(c => ({ id: c.id, title: c.title, model: c.model, createdAt: c.createdAt }));
  const cur = _readConvsIndex();
  const prevIds = Array.isArray(cur[sid]) ? cur[sid].map(m => m.id) : [];
  const nextIds = new Set(index.map(m => m.id));
  // 需要写回的条目：与上次落盘的序列化内容不同（未变化的不重复写盘）
  const items = [];
  for (const c of arr) {
    const cacheKey = `${sid}:${c.id}`;
    const json = JSON.stringify(c);
    if (_convsItemCache.get(cacheKey) !== json) { items.push({ c, json }); _convsItemCache.set(cacheKey, json); }
  }
  // 防抖合并：连续保存合并为一次写盘；trailing 语义保证最后一次必然落盘
  _convsPersistPayload = { sid, index, items, dropIds: prevIds.filter(id => !nextIds.has(id)) };
  if (_convsPersistTimer) clearTimeout(_convsPersistTimer);
  _convsPersistTimer = setTimeout(_flushConvsPersist, 2500);
  // 索引内存态即时更新（写盘前 renderConvList/loadConvs 已能看到最新列表）
  _convsIndexMem[sid] = index;
  // 被删除的会话条目同步从缓存清除
  _convsPersistPayload.dropIds.forEach(id => _convsItemCache.delete(`${sid}:${id}`));
}
// 页面卸载前强制落盘（防抖期间的最后一次保存不因刷新/关页丢失）
window.addEventListener('beforeunload', () => { if (_convsPersistTimer) _flushConvsPersist(); });
function getConv(id) {
  // 终审修复（P2-4）：只读单个会话条目（含内存缓存），不再每次遍历全部会话
  const sid = State.profile?.id || 0;
  const c = _readConvsItem(sid, id);
  if (c) return c;
  // 兼容旧结构（一次性迁移未完成/失败时）
  return loadConvs().find(x => x.id === id);
}
function upsertConv(c) {
  const list = loadConvs();
  const i = list.findIndex(x => x.id === c.id);
  if (i >= 0) list[i] = c; else list.unshift(c);
  // 终审修复（P2-6）：会话存档条数上限——每学生最多保留 50 条，超出删除最旧的
  // 非当前会话；兼容历史超限数据（截断时保留最近 50 条，含当前会话）
  if (list.length > 50) {
    const trimmed = [c, ...list.filter(x => x.id !== c.id).slice(0, 49)];
    saveConvs(trimmed);
    return;
  }
  saveConvs(list);
}

// 模块加载即执行一次性迁移（幂等：旧 `convs` key 不存在时直接跳过）
_migrateConvsStorage();

function renderChatPane() {
  const main = $('#student-main');
  // V5.3 审查修复（P2）：替换容器前回收旧对话 DOM 内的 blob 媒体 URL
  // （_secureMediaSrc 生成的图片/音频 blob 随 DOM 移除后无法再被回收）
  _recycleModalMedia(main);
  const curModel = State.currentModel;
  const modelTag = curModel ? `<span style="background:#eef2ff;color:#4f46e5;padding:2px 8px;border-radius:4px;font-size:11px;font-weight:500;">${escapeHtml(curModel.model_id)}</span>` : '<span style="color:#9ca3af;font-size:11px;">未选择模型</span>';
  main.innerHTML = `
    <div style="display:flex; height:100%;">
      <div class="chat-side-history">
        <div style="padding:10px;border-bottom:1px solid #e5e7eb;">
          <button class="btn btn-sm btn-block" id="new-chat" style="margin-bottom:6px;background:#4f46e5;color:#fff;">＋ 新建对话</button>
          <div style="font-size:11px;color:#9ca3af;text-align:center;padding:2px 0;">当前：${modelTag}</div>
        </div>
        <div id="conv-list" style="flex:1;overflow-y:auto;"></div>
      </div>
      <div class="chat-wrap" style="flex:1;display:flex;flex-direction:column;">
        <div class="chat-list" id="chat-list" style="flex:1;"></div>
        <div class="chat-input-bar">
          <div id="chat-attachments" style="display:none;flex-wrap:wrap;gap:6px;padding:4px 0 0;max-height:80px;overflow-y:auto;"></div>
          <div style="display:flex;align-items:flex-end;gap:6px;">
            <button class="btn btn-secondary" id="attach-btn" title="添加附件（txt/html/图片）" style="flex-shrink:0;padding:6px 10px;">📎</button>
            <input type="file" id="attach-file" multiple accept=".txt,.html,.htm,.png,.jpg,.jpeg,.gif,.webp,.bmp" style="display:none;" />
            <textarea id="chat-input" placeholder="输入消息（Shift+Enter 换行，Enter 发送）" style="flex:1;"></textarea>
            <button class="btn btn-secondary" id="stop-gen" title="停止生成" style="display:none;">⏹ 停止</button>
            <button class="btn btn-danger" id="clear-ctx" title="清空上下文">🗑 清空</button>
            <button class="btn" id="send-btn">发送</button>
          </div>
        </div>
      </div>
    </div>`;
  $('#new-chat').onclick = newConversation;
  $('#chat-input').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendChat(); } });
  $('#send-btn').onclick = sendChat;
  // 附件功能（审查 P2：仅首次渲染初始化——切走再切回时原实现重置为空，
  // 学生已添加的附件静默丢失）
  if (State._attachments === undefined) State._attachments = [];
  $('#attach-btn').onclick = () => $('#attach-file').click();
  $('#attach-file').onchange = (e) => {
    const files = Array.from(e.target.files || []);
    files.forEach(file => {
      if (State._attachments.length >= 5) return toast('最多添加 5 个附件', 'warn');
      // 读取文件内容
      const isImage = file.type.startsWith('image/');
      const reader = new FileReader();
      reader.onload = (ev) => {
        State._attachments.push({
          name: file.name,
          type: isImage ? 'image' : 'text',
          content: ev.target.result,
          size: file.size,
        });
        renderAttachments();
      };
      if (isImage) {
        reader.readAsDataURL(file);
      } else {
        reader.readAsText(file);
      }
    });
    e.target.value = ''; // 重置以允许重复选择同一文件
  };
  $('#clear-ctx').onclick = () => {
    const conv = getConv(State.currentChatId);
    if (!conv || conv.messages.length === 0) return toast('上下文已为空');
    confirmDlg(`确定清空当前对话上下文吗？将删除 ${conv.messages.length} 条消息，模型将失去之前的记忆。`, () => {
      conv.messages = [];
      upsertConv(conv);
      renderMessages();
      toast('上下文已清空，可以开始新话题');
    });
  };
  $('#stop-gen').onclick = () => {
    if (State.pendingAbort) { State.pendingAbort(); State.pendingAbort = null; }
    const btn = $('#stop-gen'); if (btn) btn.style.display = 'none';
    _sendCooldown = false;
    const sb = $('#send-btn'); if (sb) { sb.disabled = false; sb.style.opacity = ''; }
    toast('已停止生成');
  };
  renderConvList();
  if (!State.currentChatId) newConversation(); else renderMessages();
}
function newConversation() {
  if (State.pendingAbort) return toast('正在生成中，请先停止或等待完成', 'warn');
  const id = 'c-' + Date.now();
  const c = { id, title: '新对话', model: State.currentModel?.model_id || '', messages: [], createdAt: Date.now() };
  upsertConv(c);
  State.currentChatId = id;
  // V5.3 审查修复（P1）：切换/新建会话时清空附件，避免把上个会话的附件带入新会话
  State._attachments = []; renderAttachments();
  renderConvList(); renderMessages();
}
function renderConvList() {
  const root = $('#conv-list'); if (!root) return;
  root.innerHTML = '';
  loadConvs().forEach(c => {
    const item = document.createElement('div');
    item.className = 'history-item' + (c.id === State.currentChatId ? ' active' : '');
    item.innerHTML = `<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(c.title)}</span><span class="del">✕</span>`;
    item.onclick = () => {
      if (State.pendingAbort) return toast('正在生成中，请先停止或等待完成', 'warn');
      // V5.3 审查修复（P1）：切换会话清空附件，避免附件跨会话泄漏
      State.currentChatId = c.id; State._attachments = []; renderAttachments();
      renderConvList(); renderMessages();
    };
    item.querySelector('.del').onclick = e => {
      e.stopPropagation();
      if (State.pendingAbort) return toast('正在生成中，请先停止或等待完成', 'warn');
      saveConvs(loadConvs().filter(x => x.id !== c.id)); if (State.currentChatId === c.id) { State.currentChatId = null; newConversation(); } else renderConvList();
    };
    root.appendChild(item);
  });
}
function renderMessages() {
  const list = $('#chat-list'); if (!list) return;
  // 终审修复 P2-8：重建前批量回收上一轮渲染遗留的 blob URL——_secureMediaSrc
  // 为代理图片创建的 blob 在旧 DOM 丢弃后仍存活至页面卸载（blob URL 生命周期
  // 不随 DOM 回收），长会话 + 大量图片消息会持续累积内存
  list.querySelectorAll('[data-blob-src]').forEach(el => {
    const b = el.dataset.blobSrc;
    if (b) { try { URL.revokeObjectURL(b); } catch (e) {} }
    delete el.dataset.blobSrc;
  });
  const c = getConv(State.currentChatId); if (!c) return;
  list.innerHTML = '';
  if (c.messages.length === 0) {
    const welcome = document.createElement('div');
    welcome.className = 'chat-welcome';
    welcome.innerHTML = `
      <div class="welcome-icon">🤖</div>
      <h3 style="margin-bottom:8px;color:#1f2937;">AI 智能助手</h3>
      <p style="color:#6b7280;font-size:13px;margin-bottom:20px;">选择一个模型后开始对话，我可以帮你解答问题、编写代码、分析数据等</p>
      <div class="welcome-suggestions">
        <button class="sug-btn" data-prompt="帮我写一个 Python 快速排序算法">📝 编写排序算法</button>
        <button class="sug-btn" data-prompt="解释一下什么是机器学习">🔍 解释机器学习</button>
        <button class="sug-btn" data-prompt="用 matplotlib 绘制一个正弦波">📊 绘制正弦波</button>
        <button class="sug-btn" data-prompt="帮我优化这段代码的性能">⚡ 代码性能优化</button>
      </div>`;
    welcome.querySelectorAll('.sug-btn').forEach(btn => {
      btn.onclick = () => {
        const input = $('#chat-input');
        if (input) { input.value = btn.dataset.prompt; sendChat(); }
      };
    });
    list.appendChild(welcome);
    return;
  }
  if (c.messages.length >= 8) {
    const hint = document.createElement('div');
    hint.style.cssText = 'text-align:center;padding:8px;margin-bottom:10px;background:#fef2f2;border-radius:8px;font-size:12px;color:#dc2626;border:1px solid #fecaca;';
    // 终审修复：改用 class 绑定——原内联 id "ctx-clear-hint" 在多次渲染时
    // 重复出现（同页多个相同 id），虽无功能影响但违反 HTML 规范
    hint.innerHTML = `⚠️ 上下文已有 <strong>${c.messages.length}</strong> 条消息，较长对话可能导致响应变慢，建议适时<a href="javascript:;" class="ctx-clear-hint" style="color:#dc2626;text-decoration:underline;font-weight:600;">清空上下文</a>`;
    hint.querySelector('.ctx-clear-hint').onclick = () => { const ctxBtn = $('#clear-ctx'); if (ctxBtn) ctxBtn.click(); };
    list.appendChild(hint);
  }
  // V4.4.5：长会话分批渲染——数百条历史消息同步 renderBubble（含 markdown+
  // 高亮）一次性入 DOM 会阻塞主线程 1-3 秒；改为 rAF 每帧渲染一批。
  // 切换会话/再次渲染时 generation 计数递增，旧批次立即作废（防止跨会话混插）。
  // V4.4.6（性能）：超长会话（>1500 条）只渲染最近 1500 条——万条级会话 DOM
  // 线性增长最终拖慢滚动与事件处理；截断仅影响显示，不影响发送与上下文。
  const msgs = c.messages;
  const SYNC_LIMIT = 60, BATCH = 20, MAX_RENDER = 1500;
  let renderMsgs = msgs;
  // 审查 P2：渲染切片相对全量数组的偏移——"重新提问"按钮的下标取自
  // 切片内位置，长会话（>1500 条）时若不换算会误删会话开头历史
  const renderOffset = Math.max(0, msgs.length - MAX_RENDER);
  if (msgs.length > MAX_RENDER) {
    renderMsgs = msgs.slice(-MAX_RENDER);
    const capHint = document.createElement('div');
    capHint.style.cssText = 'text-align:center;padding:8px;margin-bottom:10px;background:#eff6ff;border-radius:8px;font-size:12px;color:#2563eb;border:1px solid #bfdbfe;';
    capHint.textContent = `会话共 ${msgs.length} 条消息，页面仅渲染最近 ${MAX_RENDER} 条（不影响发送与上下文）`;
    list.appendChild(capHint);
  }
  if (renderMsgs.length <= SYNC_LIMIT) {
    renderMsgs.forEach((m, i) => list.appendChild(renderBubble(m.role, m.content, renderOffset + i)));
    list.scrollTop = list.scrollHeight;
    return;
  }
  const gen = (State._renderMessagesGen = (State._renderMessagesGen || 0) + 1);
  let idx = 0;
  // 终审修复（P2-1）：标记批量渲染进行中——sendChat 增量 append 期间若仍有
  // 批次未完成（长会话刚切进来就发消息），直接走全量渲染避免新旧消息顺序错乱
  State._renderMessagesBusy = true;
  const step = () => {
    if (State._renderMessagesGen !== gen || !list.isConnected) { State._renderMessagesBusy = false; return; }  // 已切换/卸载
    const end = Math.min(idx + BATCH, renderMsgs.length);
    for (; idx < end; idx++) list.appendChild(renderBubble(renderMsgs[idx].role, renderMsgs[idx].content, renderOffset + idx));
    if (idx >= renderMsgs.length) { State._renderMessagesBusy = false; list.scrollTop = list.scrollHeight; return; }
    requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}
// 代理下载媒体文件为 blob URL，避免在 <img>/<video>/<audio> 的 src 中暴露 API key。
// 失败时降级为原 URL（先剥离 query 参数，防 API key 随 URL 出网）。
async function _secureMediaSrc(el, url) {
  if (!url || !el) return;
  // 仅处理需要代理的 URL（非 blob/data/http 直接链接）
  if (url.startsWith('blob:') || url.startsWith('data:')) { el.src = url; return; }
  try {
    const proxyUrl = `/v1/download?url=${encodeURIComponent(url)}`;
    const resp = await fetch(proxyUrl, { headers: { Authorization: `Bearer ${State.apiKey}` } });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    const blobUrl = URL.createObjectURL(blob);
    el.src = blobUrl;
    // 标记以便页面销毁时清理
    el.dataset.blobSrc = blobUrl;
  } catch {
    // 降级：直接设置原 URL。先剥离 query string（原 URL 可能仍含 API key，
    // 防 API key 随 URL 出网；剥离后可能丢失服务端签名参数，但优先保证 key 不外泄）。
    // 注：fetch 失败（HTTP 非 200）与 blob 拉取失败均落入本降级出口，统一处理
    const bareUrl = url.split('?')[0];
    if (bareUrl !== url) console.warn('[secureMedia] 代理下载失败，已剥离 query 参数后降级直连：' + bareUrl);
    el.src = bareUrl;
  }
}

// 扫描 DOM 中 /v1/download 图片源的 <img>/<video>/<audio> 标签，转为 blob URL
async function _secureMediaInTree(root) {
  const media = root.querySelectorAll ? root.querySelectorAll('img[src*="/v1/download"], video[src*="/v1/download"], audio[src*="/v1/download"]') : [];
  // 也处理 root 自身
  const isMedia = root.tagName && /^(IMG|VIDEO|AUDIO)$/i.test(root.tagName);
  const nodes = isMedia ? [root, ...Array.from(media)] : Array.from(media);
  await Promise.all(nodes.map(el => {
    const src = el.getAttribute('src') || '';
    if (!src.includes('/v1/download')) return Promise.resolve();
    return _secureMediaSrc(el, src);
  }));
}

function renderBubble(role, content, idx) {
  const wrap = document.createElement('div');
  wrap.className = `bubble ${role}`;
  const body = document.createElement('div');
  body.className = 'body';
  // 支持多模态消息：content 可能是字符串或 OpenAI vision 格式的数组
  if (Array.isArray(content)) {
    content.forEach(part => {
      if (part.type === 'image_url' && part.image_url?.url) {
        const img = document.createElement('img');
        img.style.cssText = 'max-width:300px;max-height:200px;border-radius:8px;margin:4px 0;display:block;';
        body.appendChild(img);
        // 代理下载图片转为 blob URL，避免在 img src 中泄露 API key
        _secureMediaSrc(img, part.image_url.url);
      } else if (part.type === 'text' && part.text) {
        const textDiv = document.createElement('div');
        textDiv.innerHTML = role === 'assistant' ? renderMarkdown(part.text) : escapeHtml(part.text).replace(/\n/g, '<br>');
        body.appendChild(textDiv);
      }
    });
  } else {
    body.innerHTML = role === 'assistant' ? renderMarkdown(content) : escapeHtml(content).replace(/\n/g, '<br>');
    // 将 markdown 中代理下载 URL 的图片转为 blob URL，避免 API key 泄露
    if (role === 'assistant') _secureMediaInTree(body);
  }
  wrap.appendChild(body);
  // 提取用户消息的纯文本（用于重试）
  const userText = Array.isArray(content)
    ? content.filter(p => p.type === 'text').map(p => p.text).join('\n')
    : content;
  if (role === 'user') {
    const actions = document.createElement('div');
    actions.className = 'bubble-actions';
    const retryBtn = document.createElement('button');
    retryBtn.className = 'bubble-act-btn'; retryBtn.innerHTML = '🔄 重新提问'; retryBtn.title = '重新发送此消息';
    retryBtn.onclick = () => {
      const conv = getConv(State.currentChatId);
      if (!conv) return;
      conv.messages = conv.messages.slice(0, idx);
      upsertConv(conv);
      // 终审修复（P2-1）：重试截断了消息数组，仅 append 会残留旧气泡，
      // 置标志让 sendChat 走全量 renderMessages 重建
      State._needsFullRender = true;
      sendChat(userText);
    };
    actions.appendChild(retryBtn);
    wrap.appendChild(actions);
  }
  if (role === 'assistant') {
    const actions = document.createElement('div');
    actions.className = 'bubble-actions';
    const copyBtn = document.createElement('button');
    copyBtn.className = 'bubble-act-btn'; copyBtn.innerHTML = '📋 复制'; copyBtn.title = '复制全部内容';
    copyBtn.onclick = () => copy(typeof content === 'string' ? content : userText);
    actions.appendChild(copyBtn);
    wrap.appendChild(actions);
    enhanceCodeBlocks(body, typeof content === 'string' ? content : userText);
  }
  return wrap;
}
function enhanceCodeBlocks(body, fullContent) {
  const pres = body.querySelectorAll('pre');
  pres.forEach(pre => {
    const codeEl = pre.querySelector('code');
    if (!codeEl) return;
    const langMatch = codeEl.className.match(/language-(\w+)/);
    const lang = langMatch ? langMatch[1] : '';
    const rawCode = codeEl.textContent || '';
    const isHTML = /^(html|htm)$/i.test(lang) || (!lang && /^\s*<!doctype\s+html/i.test(rawCode));
    const isCSS = /^css$/i.test(lang);
    const isJS = /^(javascript|js|jsx)$/i.test(lang);
    const isPreviewable = isHTML || (isCSS && rawCode.length > 50) || (isJS && rawCode.length > 50);
    const toolbar = document.createElement('div');
    toolbar.className = 'code-block-toolbar';
    const langLabel = document.createElement('span');
    langLabel.className = 'code-lang-label';
    langLabel.textContent = lang ? lang.toUpperCase() : 'CODE';
    toolbar.appendChild(langLabel);
    const spacer = document.createElement('span');
    spacer.style.flex = '1';
    toolbar.appendChild(spacer);
    const copyBtn = document.createElement('button');
    copyBtn.className = 'code-act-btn'; copyBtn.innerHTML = '📋 复制'; copyBtn.title = '复制代码';
    copyBtn.onclick = (e) => { e.stopPropagation(); copy(rawCode); };
    toolbar.appendChild(copyBtn);
    const dlBtn = document.createElement('button');
    dlBtn.className = 'code-act-btn'; dlBtn.innerHTML = '⬇ 下载'; dlBtn.title = '下载代码';
    dlBtn.onclick = (e) => { e.stopPropagation(); downloadCode(rawCode, lang); };
    toolbar.appendChild(dlBtn);
    if (isPreviewable) {
      const prevBtn = document.createElement('button');
      prevBtn.className = 'code-act-btn code-preview-btn'; prevBtn.innerHTML = '👁 预览'; prevBtn.title = '预览运行效果';
      prevBtn.onclick = (e) => { e.stopPropagation(); openCodePreview(rawCode, lang); };
      toolbar.appendChild(prevBtn);
    }
    const wrapper = document.createElement('div');
    wrapper.className = 'code-block-wrap';
    pre.parentNode.insertBefore(wrapper, pre);
    wrapper.appendChild(toolbar);
    wrapper.appendChild(pre);
  });
}
function downloadCode(code, lang) {
  const extMap = { html:'html',htm:'html',css:'css',javascript:'js',js:'js',jsx:'jsx',python:'py',py:'py',java:'java',cpp:'cpp',c:'c',go:'go',rust:'rs',ruby:'rb',php:'php',typescript:'ts',ts:'ts',sql:'sql',shell:'sh',sh:'sh',bash:'sh',json:'json',xml:'xml',yaml:'yml',yml:'yml',markdown:'md',md:'md' };
  const ext = extMap[lang] || 'txt';
  const mimeMap = { html:'text/html',css:'text/css',js:'application/javascript',json:'application/json',xml:'application/xml' };
  const mime = mimeMap[ext] || 'text/plain';
  const blob = new Blob([code], { type: mime + ';charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `code_${Date.now()}.${ext}`;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
  toast('下载成功');
}
function openCodePreview(code, lang) {
  let htmlContent = code;
  if (/^css$/i.test(lang)) {
    htmlContent = `<!DOCTYPE html><html><head><meta charset="utf-8"><style>${code}</style></head><body><div class="preview-hint" style="padding:16px;color:#6b7280;font-size:13px;">CSS 样式预览 — 已应用以下样式到页面</div><div style="padding:20px;"><h1>标题示例</h1><p>段落文本示例，用于展示 CSS 效果。</p><button style="margin:4px;">按钮</button><ul><li>列表项 1</li><li>列表项 2</li></ul><a href="#">链接示例</a></div></body></html>`;
  } else if (/^(javascript|js|jsx)$/i.test(lang)) {
    htmlContent = `<!DOCTYPE html><html><head><meta charset="utf-8"><style>body{font-family:sans-serif;padding:16px;}#js-output{white-space:pre-wrap;font-family:monospace;background:#1e293b;color:#e2e8f0;padding:12px;border-radius:8px;min-height:40px;}</style></head><body><div style="color:#6b7280;font-size:13px;margin-bottom:8px;">JavaScript 运行输出：</div><div id="js-output"></div><script>(function(){const _out=document.getElementById('js-output');const _log=console.log;console.log=function(...a){_out.textContent+=a.map(x=>typeof x==='object'?JSON.stringify(x,null,2):String(x)).join(' ')+'\\n';_log.apply(console,a);};try{${code.replace(/<\/script\s*>/gi, '<\\/script>')}}catch(e){_out.textContent+='\\n❌ Error: '+e.message;}})();</script></body></html>`;
  }
  const mask = document.createElement('div');
  mask.className = 'preview-mask';
  const panel = document.createElement('div');
  panel.className = 'preview-panel';
  panel.innerHTML = `
    <div class="preview-header">
      <span class="preview-title">👁 代码预览</span>
      <div class="preview-header-actions">
        <button class="preview-mode-btn active" data-mode="split">⬅➡ 分栏</button>
        <button class="preview-mode-btn" data-mode="code">📝 代码</button>
        <button class="preview-mode-btn" data-mode="preview">🖥 预览</button>
        <span style="width:1px;height:20px;background:#e5e7eb;margin:0 4px;"></span>
        <button class="preview-act-btn" id="prev-copy" title="复制代码">📋 复制</button>
        <button class="preview-act-btn" id="prev-download" title="下载代码">⬇ 下载</button>
        <button class="preview-act-btn" id="prev-refresh" title="刷新预览">🔄 刷新</button>
        <button class="preview-close-btn" id="prev-close" title="关闭">✕</button>
      </div>
    </div>
    <div class="preview-body">
      <div class="preview-code-pane" id="prev-code-pane">
        <div class="preview-code-header">源代码 <span style="color:#9ca3af;font-size:11px;">${escapeHtml(lang ? lang.toUpperCase() : 'CODE')}</span></div>
        <pre class="preview-code-content"><code class="hljs language-${escapeHtml(lang || 'plaintext')}">${(() => { try { return hljs.highlight(code, { language: lang || 'plaintext', ignoreIllegals: true }).value; } catch { return escapeHtml(code); } })()}</code></pre>
      </div>
      <div class="preview-divider" id="prev-divider"></div>
      <div class="preview-result-pane" id="prev-result-pane">
        <div class="preview-result-header">运行效果</div>
        <iframe class="preview-iframe" id="prev-iframe" sandbox="allow-scripts" style="width:100%;height:calc(100% - 32px);border:none;background:#fff;"></iframe>
      </div>
    </div>`;
  mask.appendChild(panel);
  document.body.appendChild(mask);
  const iframe = panel.querySelector('#prev-iframe');
  function loadPreview() {
    const doc = iframe.contentDocument || iframe.contentWindow.document;
    doc.open(); doc.write(htmlContent); doc.close();
  }
  setTimeout(loadPreview, 100);
  panel.querySelector('#prev-close').onclick = () => { document.removeEventListener('mousemove', dragMove); document.removeEventListener('mouseup', dragUp); document.body.removeChild(mask); };
  panel.querySelector('#prev-copy').onclick = () => copy(code);
  panel.querySelector('#prev-download').onclick = () => downloadCode(code, lang);
  panel.querySelector('#prev-refresh').onclick = loadPreview;
  mask.onclick = (e) => { if (e.target === mask) { document.removeEventListener('mousemove', dragMove); document.removeEventListener('mouseup', dragUp); document.body.removeChild(mask); } };
  const codePane = panel.querySelector('#prev-code-pane');
  const resultPane = panel.querySelector('#prev-result-pane');
  const divider = panel.querySelector('#prev-divider');
  panel.querySelectorAll('.preview-mode-btn').forEach(btn => {
    btn.onclick = () => {
      panel.querySelectorAll('.preview-mode-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      const mode = btn.dataset.mode;
      if (mode === 'split') {
        codePane.style.display = ''; codePane.style.flex = '1';
        divider.style.display = '';
        resultPane.style.display = ''; resultPane.style.flex = '1';
      } else if (mode === 'code') {
        codePane.style.display = ''; codePane.style.flex = '1';
        divider.style.display = 'none';
        resultPane.style.display = 'none';
      } else {
        codePane.style.display = 'none';
        divider.style.display = 'none';
        resultPane.style.display = ''; resultPane.style.flex = '1';
      }
    };
  });
  let dragging = false;
  const dragMove = (e) => {
    if (!dragging) return;
    const rect = panel.querySelector('.preview-body').getBoundingClientRect();
    const x = e.clientX - rect.left;
    const pct = Math.max(20, Math.min(80, (x / rect.width) * 100));
    codePane.style.flex = `0 0 ${pct}%`;
    resultPane.style.flex = `0 0 ${100 - pct}%`;
  };
  const dragUp = () => { dragging = false; };
  divider.onmousedown = (e) => { dragging = true; e.preventDefault(); };
  document.addEventListener('mousemove', dragMove);
  document.addEventListener('mouseup', dragUp);
}
// 终审修复（P2-2）：marked 配置与自定义渲染器只初始化一次——原实现每次调用
// renderMarkdown 都 new Renderer() + setOptions({breaks,gfm})，渲染器本身
// 无跨调用状态，反复创建纯粹浪费（长会话/流式/批量渲染时每次调用都在重复
// 做同一件事）。改为模块级惰性初始化：首次调用（且 marked 已加载）时执行一次，
// 后续直接复用；marked 尚未加载/初始化失败时留待下次调用重试。
let _mdRendererReady = false;
function _initMarkdownRenderer() {
  if (_mdRendererReady || !window.marked) return;
  try {
    let highlighted;
    const renderer = new marked.Renderer();
    const safeMdUrl = (url, allowImages = false) => {
      const raw = String(url || '').trim();
      if (!raw) return '';
      const compact = raw.replace(/[\u0000-\u001f\u007f\s]+/g, '');
      if (/^https?:\/\//i.test(compact) || /^mailto:/i.test(compact) || compact.startsWith('#') || compact.startsWith('/') || compact.startsWith('./') || compact.startsWith('../')) return compact;
      if (allowImages && /^data:image\/(png|jpeg|jpg|gif|webp);base64,[a-z0-9+/=]+$/i.test(compact)) return compact;
      return '#';
    };
    renderer.code = function(obj) {
      const code = typeof obj === 'object' ? (obj.text || obj.raw || '') : obj;
      const lang = typeof obj === 'object' ? (obj.lang || '') : (arguments[1] || '');
      try { highlighted = hljs.highlight(code, { language: lang || 'plaintext', ignoreIllegals: true }).value; } catch { highlighted = escapeHtml(code); }
      return `<pre><code class="hljs language-${escapeHtml(lang)}">${highlighted}</code></pre>`;
    };
    renderer.html = function(obj) {
      const raw = typeof obj === 'object' ? (obj.raw || obj.text || '') : obj;
      return escapeHtml(raw || '');
    };
    renderer.link = function(obj, titleArg, textArg) {
      const href = typeof obj === 'object' ? obj.href : obj;
      const title = typeof obj === 'object' ? obj.title : titleArg;
      const label = typeof obj === 'object' ? obj.text : textArg;
      const safeHref = safeMdUrl(href);
      const titleAttr = title ? ` title="${escapeHtml(title)}"` : '';
      const targetAttr = safeHref.startsWith('http') ? ' target="_blank" rel="noopener noreferrer"' : '';
      return `<a href="${escapeHtml(safeHref)}"${titleAttr}${targetAttr}>${escapeHtml(label || safeHref)}</a>`;
    };
    renderer.image = function(obj, titleArg, textArg) {
      const href = typeof obj === 'object' ? obj.href : obj;
      const title = typeof obj === 'object' ? obj.title : titleArg;
      const text = typeof obj === 'object' ? obj.text : textArg;
      const safeSrc = safeMdUrl(href, true);
      if (!safeSrc || safeSrc === '#') return escapeHtml(text || '');
      const titleAttr = title ? ` title="${escapeHtml(title)}"` : '';
      return `<img src="${escapeHtml(safeSrc)}" alt="${escapeHtml(text || '')}"${titleAttr}>`;
    };
    marked.setOptions({ breaks: true, gfm: true, renderer });
    _mdRendererReady = true;
  } catch { /* 初始化失败：不置标志，下次调用重试（与旧实现单次失败降级等价） */ }
}
function renderMarkdown(text) {
  // 修复（P2）：marked 未加载（CDN 失败/离线）时降级为纯文本转义展示——
  // 原实现 new marked.Renderer() 直接抛错中断渲染；保护模式与文件编辑
  // 预览的 hljs 降级（5257 行）一致
  if (!window.marked) return escapeHtml(text || '');
  _initMarkdownRenderer();
  try {
    let html = marked.parse(text || '');
    // 修复（Minor 10）：renderer 层转义之外，用 DOMPurify 对输出做最终净化，
    // 防御 marked.js 自身漏洞（list/strong/table 等未重写的 renderer 可能被利用）。
    // DOMPurify 未加载时静默跳过（renderer 层转义仍在）。
    if (window.DOMPurify) html = window.DOMPurify.sanitize(html);
    return html;
  } catch { return escapeHtml(text).replace(/\n/g, '<br>'); }
}

var _sendCooldown = false;
function renderAttachments() {
  const container = $('#chat-attachments');
  if (!container) return;
  if (!State._attachments || State._attachments.length === 0) {
    container.style.display = 'none';
    container.innerHTML = '';
    return;
  }
  container.style.display = 'flex';
  container.innerHTML = State._attachments.map((att, idx) => {
    const icon = att.type === 'image' ? '🖼️' : '📄';
    const sizeStr = att.size > 1024 ? `${(att.size / 1024).toFixed(1)}KB` : `${att.size}B`;
    return `<div style="display:flex;align-items:center;gap:4px;background:#f3f4f6;border-radius:6px;padding:4px 8px;font-size:12px;max-width:180px;">
      <span>${icon}</span>
      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1;" title="${escapeHtml(att.name)}">${escapeHtml(att.name)}</span>
      <span style="color:#9ca3af;font-size:10px;">${sizeStr}</span>
      <span style="cursor:pointer;color:#ef4444;font-weight:bold;margin-left:2px;" data-remove-att="${idx}">&times;</span>
    </div>`;
  }).join('');
  container.querySelectorAll('[data-remove-att]').forEach(el => {
    el.onclick = () => {
      State._attachments.splice(parseInt(el.dataset.removeAtt), 1);
      renderAttachments();
    };
  });
}

async function sendChat(forceText) {
  if (_sendCooldown) return;
  if (State.pendingAbort) return toast('正在生成中，请先停止或等待完成', 'warn');
  const input = $('#chat-input');
  const text = typeof forceText === 'string' ? forceText.trim() : (typeof input.value === 'string' ? input.value.trim() : '');
  if (!text) return;
  if (!State.currentModel) return toast('请先选择模型', 'warn');
  if (!State.apiKey) return toast('未获取到 API Key', 'error');
  const conv = getConv(State.currentChatId);
  if (!conv) return;
  // 编程模式下，非快捷指令发送时自动注入左侧代码上下文
  let finalText = text;
  if (!forceText && State.currentMode === 'code') {
    const nb = State._notebook;
    let codeContext = '';
    // 优先取 notebook 中被勾选的 cell
    if (nb && nb.cells && nb.cells.length > 0) {
      // 从 CodeMirror 同步最新代码（如果 CodeMirror 已加载）
      if (window.CodeMirrorNB) {
        for (let i = 0; i < nb.cells.length; i++) {
          if (nb.cells[i].type !== 'code') continue;
          try { nb.cells[i].source = window.CodeMirrorNB.getValue(String(i)); } catch {}
        }
      }
      // 从 DOM 中的 textarea 同步（CodeMirror 未加载时的降级方案）
      document.querySelectorAll('.nb-source-fallback').forEach(fb => {
        const i = parseInt(fb.dataset.idx);
        if (nb.cells[i]) nb.cells[i].source = fb.value;
      });
      // 收集被勾选且有内容的 code cell
      const selectedCells = nb.cells.filter(c => c.selected && c.type === 'code' && c.source.trim());
      if (selectedCells.length > 0) {
        codeContext = selectedCells.map((c) => {
          const idx = nb.cells.indexOf(c);
          return `// Cell [${idx + 1}]\n${c.source}`;
        }).join('\n\n');
      }
    }
    // 终审十一批（P3）：移除对已下线元素 #code-input 的回退分支——该 id 在
    // Notebook 化改造后已不存在于任何视图（唯一同名前缀是设置邀请码弹窗的
    // #new-code-input），可选链保护下恒为 undefined，属死代码。
    if (codeContext) {
      finalText = `以下是我正在编辑的代码：\n\n\`\`\`\n${codeContext}\n\`\`\`\n\n${text}`;
    }
  }
  conv.model = State.currentModel.model_id;

  // ── 处理附件：将附件内容拼入消息 ──
  const attachments = State._attachments || [];
  let userMessage;
  if (attachments.length > 0) {
    // 构建多模态消息（OpenAI vision 格式）
    const parts = [];
    // 先添加文本部分
    parts.push({ type: 'text', text: finalText });
    for (const att of attachments) {
      if (att.type === 'image') {
        // 图片：使用 image_url 类型
        parts.push({ type: 'text', text: `[附件图片: ${att.name}]` });
        parts.push({ type: 'image_url', image_url: { url: att.content } });
      } else {
        // 文本文件：作为独立文本部分直接发送给大模型
        const fileContent = att.content.length > 30000 ? att.content.slice(0, 30000) + '\n... (文件过长，已截断)' : att.content;
        parts.push({ type: 'text', text: fileContent });
      }
    }
    userMessage = { role: 'user', content: parts };
  } else {
    userMessage = { role: 'user', content: finalText };
  }

  conv.messages.push(userMessage);
  if (conv.title === '新对话') conv.title = text.slice(0, 18);
  upsertConv(conv);
  if (!forceText) input.value = '';
  // 清空附件
  State._attachments = [];
  renderAttachments();
  // 终审修复（P2-1）：发送后只增量追加新用户气泡——原实现每次发送都全量
  // renderMessages（含 markdown 解析/分批渲染/列表重建），长会话下发送一次
  // 明显卡顿。改为 append 单个气泡；切换会话/历史加载仍走全量渲染。
  // 重试截断（retryBtn）与批量渲染未完成场景置标志走全量，保证顺序与内容正确。
  if (State._needsFullRender) { State._needsFullRender = false; renderMessages(); }
  else if (State._renderMessagesBusy) { renderMessages(); }
  else {
    const list = $('#chat-list');
    if (list) {
      // 首条消息前列表显示欢迎页，append 前移除
      list.querySelectorAll('.chat-welcome').forEach(w => w.remove());
      // idx 传绝对下标（conv.messages 内位置），与 renderMessages 的
      // renderOffset 语义一致，供"重新提问"按钮正确截断
      list.appendChild(renderBubble('user', userMessage.content, conv.messages.length - 1));
      list.scrollTop = list.scrollHeight;
    }
  }
  const stopBtn = $('#stop-gen') || $('#stop-gen-code');
  const sb = $('#send-btn');
  if (stopBtn) stopBtn.style.display = 'inline-flex';
  if (sb) { sb.disabled = true; sb.style.opacity = '0.5'; }

  const list = $('#chat-list');
  const ph = renderBubble('assistant', '思考中…', conv.messages.length);
  list.appendChild(ph); list.scrollTop = list.scrollHeight;
  let acc = '';
  let aborted = false;
  let truncated = false;
  let finishReason = null;
  let renderPending = false;
  let renderTimer = null;
  let lastRenderTime = 0;
  // 修复：lastQueuePos 原声明在下方 try 块内（内层作用域），而排队提示闭包
  // handleStreamPayload 定义于本函数顶层——只有排队（obj.position > 0）分支会
  // 访问该变量，大批量学生排在队尾时抛 ReferenceError: lastQueuePos is not
  // defined（流式中断、学生端对话卡在"思考中"；重启后端只是让排队消失，属
  // 缓解非修复）。上移到函数作用域顶层声明，闭包正常捕获。
  let lastQueuePos = -1;
  // 终审修复（P2-5）：流式响应空闲超时——服务端挂起（无任何数据块）时
  // 界面停在"思考中…"无提示；90 秒无新数据视为挂起，中止 fetch 并提示重试
  let lastChunkTime = 0;   // 最后一次收到数据块的时间
  let idleTimer = null;    // 空闲检查定时器
  let timedOut = false;    // 是否因空闲超时中止
  const RENDER_INTERVAL = 100; // 最少间隔 100ms 渲染一次
  const scheduleRender = (force = false) => {
    if (renderPending) return;
    const now = Date.now();
    const delay = force ? 0 : Math.max(0, RENDER_INTERVAL - (now - lastRenderTime));
    renderPending = true;
    renderTimer = setTimeout(() => {
      renderTimer = null;
      renderPending = false;
      lastRenderTime = Date.now();
      const phBody = ph.querySelector('.body');
      if (!phBody) return;
      // 终审修复（P2-3）：流式期间用纯文本渲染——每 100ms 全量 renderMarkdown
      // （markdown 解析 + hljs 高亮 + DOMPurify 净化）会随累积内容线性变慢，
      // 长回复后期单次可达数百毫秒，主线程阻塞、滚动卡顿。流式期间仅更新
      // textContent（无任何解析开销），包裹 pre-wrap 样式保留换行；流式结束后
      // （下方成功/停止/超时各分支）再调用一次完整 renderMarkdown 出最终排版。
      phBody.innerHTML = '';
      const plainEl = document.createElement('div');
      plainEl.style.whiteSpace = 'pre-wrap';
      plainEl.style.wordBreak = 'break-word';
      plainEl.textContent = acc;
      phBody.appendChild(plainEl);
      list.scrollTop = list.scrollHeight;
    }, delay);
  };
  const appendContinueButton = (phBody) => {
    if (!truncated || aborted || !phBody) return;
    const notice = document.createElement('div');
    notice.className = 'stream-truncated-notice';
    notice.innerHTML = `<span>输出达到模型长度上限，内容可能未完整。</span>`;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = '继续生成';
    btn.onclick = () => {
      notice.remove();
      sendChat('继续');
    };
    notice.appendChild(btn);
    phBody.appendChild(notice);
  };
  const handleStreamPayload = (payload) => {
    if (!payload || payload === '[DONE]') return;
    const obj = JSON.parse(payload);
    // 排队位置更新
    if (obj.type === 'queue') {
      if (obj.position > 0 && obj.position !== lastQueuePos) {
        lastQueuePos = obj.position;
        ph.querySelector('.body').innerHTML = `<div style="text-align:center;color:#f59e0b;padding:12px;">⏳ 排队提醒：当前模型请求量较高，你目前排在<strong>第 ${escapeHtml(String(obj.position))} 位</strong>。<br>可以尝试其他模型，获得更流畅的体验。</div>`;
        list.scrollTop = list.scrollHeight;
      } else if (obj.position === 0) {
        ph.querySelector('.body').innerHTML = '思考中…';
      }
      return;
    }
    if (obj.error) throw new Error(obj.error.message || JSON.stringify(obj.error));
    const choice = obj.choices?.[0];
    const deltaText = choice?.delta?.content || choice?.delta?.reasoning_content || choice?.message?.content || '';
    if (choice?.finish_reason) {
      finishReason = choice.finish_reason;
      if (finishReason === 'length' || finishReason === 'max_tokens') truncated = true;
    }
    if (deltaText) {
      acc += deltaText;
      scheduleRender();
    }
  };
  try {
    const controller = new AbortController();
    State.pendingAbort = () => { controller.abort(); aborted = true; };
    // 终审修复（P2-5）：每 5 秒检查一次空闲时长，超过 90 秒无数据块则中止请求；
    // 正常流式期间每次收到数据都会重置计时，不影响分块输出
    lastChunkTime = Date.now();
    idleTimer = setInterval(() => {
      if (Date.now() - lastChunkTime > 90000) { timedOut = true; controller.abort(); }
    }, 5000);
    // 修复（P2-7）：对话上下文滑动窗口——历史消息含图片 base64 时请求体可能
    // 超出上游/网关体积上限。发送前估算序列化长度，超过 2MB 仅发送最近
    // 200KB 内的消息并追加截断说明（发送副本，不原地修改 conv.messages，
    // 不改变消息结构，不影响流式解析）
    let reqBody = JSON.stringify({ model: conv.model, messages: conv.messages, stream: true });
    if (reqBody.length > 2 * 1024 * 1024) {
      const tail = [];
      let tailLen = 0;
      for (let i = conv.messages.length - 1; i >= 0 && tailLen < 200 * 1024; i--) {
        tail.unshift(conv.messages[i]);
        tailLen += JSON.stringify(conv.messages[i]).length;
      }
      if (!tail.length && conv.messages.length) tail.push(conv.messages[conv.messages.length - 1]);  // 单条超限兜底
      tail.push({ role: 'system', content: '为控制请求体积，较早的对话内容已被截断。' });
      reqBody = JSON.stringify({ model: conv.model, messages: tail, stream: true });
      console.warn('[chat] 对话上下文体积超限，已滑动截断至最近 ' + tail.length + ' 条消息');
    }
    const resp = await fetch('/v1/chat/completions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${State.apiKey}` },
      body: reqBody,
      signal: controller.signal,
    });
    if (!resp.ok) { const t = await resp.text(); throw new Error(parseErr(resp.status, t)); }
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    while (true) {
      const { done, value } = await reader.read();
      // 终审修复（P2-5）：收到数据块即重置空闲计时（含排队提示等心跳块）
      if (value && value.length > 0) lastChunkTime = Date.now();
      if (done) {
        buf += dec.decode();
        const tailLines = buf.split('\n');
        buf = '';
        for (const line of tailLines) {
          const t = line.trim();
          if (!t.startsWith('data:')) continue;
          try { handleStreamPayload(t.slice(5).trim()); }
          catch (e) { if (!(e instanceof SyntaxError)) throw e; }
        }
        break;
      }
      buf += dec.decode(value, { stream: true });
      const lines = buf.split('\n'); buf = lines.pop() || '';
      for (const line of lines) {
        const t = line.trim();
        if (!t.startsWith('data:')) continue;
        const payload = t.slice(5).trim();
        try { handleStreamPayload(payload); }
        catch (e) { if (e instanceof SyntaxError) continue; throw e; }
      }
    }
    if (!acc) acc = '（无返回内容）';
    if (aborted) acc = acc || '（已停止生成）';
    if (renderTimer) { clearTimeout(renderTimer); renderTimer = null; renderPending = false; }
    const phBody = ph.querySelector('.body');
    phBody.innerHTML = renderMarkdown(acc);
    enhanceCodeBlocks(phBody, acc);
    appendContinueButton(phBody);
    if (acc && !aborted) { conv.messages.push({ role: 'assistant', content: acc }); upsertConv(conv); }
  } catch (e) {
    if (renderTimer) { clearTimeout(renderTimer); renderTimer = null; renderPending = false; }
    if (aborted) { const phBody = ph.querySelector('.body'); phBody.innerHTML = renderMarkdown(acc || '（已停止生成）'); enhanceCodeBlocks(phBody, acc || ''); }
    else if (timedOut) {
      // 终审修复（P2-5）：空闲超时提示——保留已生成的部分内容，恢复输入框
      // 原文并提示重试（1.5s 冷却结束后可再次发送）
      const phBody = ph.querySelector('.body');
      if (phBody) {
        phBody.innerHTML = renderMarkdown(acc) + '<div style="color:#ef4444;margin-top:8px;">⏱ 响应超时（90 秒无新数据），请点击「发送」重试</div>';
        enhanceCodeBlocks(phBody, acc);
      }
      if (input && !forceText && input.value.trim() === '') input.value = text;  // 仅当用户未新输入时恢复原文，便于直接重试
    }
    else ph.querySelector('.body').innerHTML = `<span style="color:#ef4444;">${escapeHtml(e.message)}</span>`;
  } finally {
    State.pendingAbort = null;
    // 终审修复（P2-5）：无论成功/失败/停止/超时都清理空闲检查定时器
    if (idleTimer) { clearInterval(idleTimer); idleTimer = null; }
    const stopBtn = $('#stop-gen') || $('#stop-gen-code');
    if (stopBtn) stopBtn.style.display = 'none';
    refreshHourlyRemaining();
    _sendCooldown = true;
    const btn = $('#send-btn'); if (btn) { btn.disabled = true; btn.style.opacity = '0.5'; }
    setTimeout(() => {
      _sendCooldown = false;
      const b = $('#send-btn'); if (b) { b.disabled = false; b.style.opacity = ''; }
    }, 1500);
  }
}
async function refreshHourlyRemaining() {
  try {
    const prof = await api('/student/profile');
    const hrEl = $('#hourly-remaining');
    if (!hrEl) return;
    if (prof.hourly_limit > 0) {
      hrEl.textContent = `⏱ 剩余 ${prof.hourly_remaining}/${prof.hourly_limit} 次/时`;
      hrEl.style.display = '';
      if (prof.hourly_remaining <= 5) {
        hrEl.style.background = '#ef4444';
      } else if (prof.hourly_remaining <= Math.floor(prof.hourly_limit * 0.3)) {
        hrEl.style.background = '#f97316';
      } else {
        hrEl.style.background = '#f59e0b';
      }
    } else {
      hrEl.style.display = 'none';
    }
  } catch {}
}
function parseErr(code, text) {
  if (code === 401) { logout(); return '登录已过期，请重新登录'; }
  if (code === 429) return '请求过于频繁或次数已达上限，请稍后重试';
  if (code === 403) return '无权访问该模型或账号已被停用，请联系教师';
  if (code === 502) return '上游服务暂时不可用，请稍后重试或联系教师';
  return text || `请求失败 (${code})`;
}

// ============= Notebook 状态 =============
State._notebook = { cells: [], sessionId: 'nb-' + Date.now() };

// ----- 编程辅助（Notebook）-----
function renderCodePane() {
  const main = $('#student-main');
  const nb = State._notebook;
  if (!nb.cells.length) nb.cells = [{ id: `cell_${Date.now()}_${(crypto.randomUUID ? crypto.randomUUID().slice(0, 8) : Math.random().toString(36).substr(2, 6))}`, type: 'code', source: '', output: '', selected: true }];
  nb.cells.forEach(c => { if (c.selected === undefined) c.selected = true; });
  // 安装协作锁定守卫（全局只安装一次）
  if (window._installCollabLockGuard) window._installCollabLockGuard();

  main.innerHTML = `
    <div class="code-split">
      <div class="code-pane" style="display:flex;flex-direction:column;">
        <div class="code-toolbar" style="flex-shrink:0;padding:6px 8px;background:#282c34;border-bottom:1px solid #3a3f47;display:flex;flex-wrap:wrap;align-items:center;gap:4px;">
          <label style="display:flex;align-items:center;gap:4px;cursor:pointer;font-size:11px;color:#abb2bf;padding:2px 6px;border-radius:3px;background:#3a3f47;">
            <input type="checkbox" id="nb-select-all" style="width:14px;height:14px;cursor:pointer;accent-color:#61afef;" />
            全选
          </label>
          <button data-act="explain" style="font-size:11px;">🔍 代码解释</button>
          <button data-act="fix" style="font-size:11px;">🐛 Bug修复</button>
          <button data-act="optimize" style="font-size:11px;">⚡ 优化</button>
          <button data-act="check" style="font-size:11px;">✅ 代码检查</button>
          <button data-act="comment" style="font-size:11px;">📝 添加注释</button>
          <button data-act="refactor" style="font-size:11px;">🔄 重构</button>
          <button data-act="doc" style="font-size:11px;">📄 生成文档</button>
          <span style="flex:1;min-width:8px;"></span>
          <button id="nb-add-code" class="btn btn-sm" style="font-size:11px;background:#3a3f47;color:#abb2bf;border:1px solid #4a505a;">+ Code</button>
          <button id="nb-add-md" class="btn btn-sm" style="font-size:11px;background:#3a3f47;color:#e5c07b;border:1px solid #4a505a;">+ Markdown</button>
          <button id="nb-run-all" class="btn btn-sm" style="font-size:11px;background:#61afef;color:#282c34;border:none;font-weight:600;">▶ 全部运行</button>
          <button id="nb-import" class="btn btn-sm" title="从网盘或本地上传 Notebook 文件" style="font-size:11px;background:#1a5276;color:#85c1e9;border:1px solid #2e86c1;border-radius:4px;font-weight:600;">📥 导入</button>
          <button id="nb-export" class="btn btn-sm" title="导出为 .ipynb / .py 等格式" style="font-size:11px;background:#1e8449;color:#a9dfbf;border:1px solid #27ae60;border-radius:4px;font-weight:600;">📤 导出</button>
          <button id="nb-collab" class="btn btn-sm" title="协作编程" style="font-size:11px;background:transparent;color:#61afef;border:1px solid #4a505a;">🤝 协作</button>
          <button id="nb-clear" class="btn btn-sm" style="font-size:11px;background:transparent;color:#e06c75;border:1px solid #5a3a40;">🗑️ 清空</button>
          <button id="nb-lib-help" class="btn btn-sm" style="font-size:11px;background:transparent;color:#98c379;border:1px solid #4a505a;">📦 库说明</button>
        </div>
        <div id="nb-cells" style="flex:1;overflow:auto;padding:8px 4px 8px 0;background:#21252b;"></div>
      </div>
      <div class="chat-pane" style="display:flex;flex-direction:column;">
        <div style="padding:10px 14px;border-bottom:1px solid #e5e7eb;background:#fff;display:flex;align-items:center;gap:8px;flex-shrink:0;">
          <span style="font-size:15px;">🤖</span>
          <h3 style="margin:0;padding:0;border:none;background:none;font-size:13px;color:#374151;font-weight:600;">AI 助手</h3>
          <span style="flex:1;"></span>
          <span id="code-chat-hint" style="font-size:11px;color:#9ca3af;background:#f3f4f6;padding:2px 8px;border-radius:4px;">可追问代码问题</span>
        </div>
        <div class="chat-list" id="chat-list" style="background:#fafbfc;flex:1;"></div>
        <div class="chat-input-bar" style="border-top:1px solid #e5e7eb;background:#fff;flex-shrink:0;flex-direction:row;align-items:flex-end;">
          <textarea id="chat-input" placeholder="可继续追问代码相关问题（Shift+Enter 换行）"></textarea>
          <button class="btn btn-secondary" id="stop-gen-code" title="停止生成" style="display:none;">⏹ 停止</button>
          <button class="btn btn-danger" id="clear-ctx" title="清空上下文">🗑 清空</button>
          <button class="btn" id="send-btn">发送</button>
        </div>
      </div>
    </div>`;

  if (!State.currentChatId) newConversation();
  renderMessages();
  $('#chat-input').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendChat(); } });
  $('#send-btn').onclick = sendChat;
  $('#clear-ctx').onclick = () => {
    const conv = getConv(State.currentChatId);
    if (!conv || conv.messages.length === 0) return toast('上下文已为空');
    confirmDlg(`确定清空当前对话上下文吗？将删除 ${conv.messages.length} 条消息，模型将失去之前的记忆。`, () => {
      conv.messages = [];
      upsertConv(conv);
      renderMessages();
      toast('上下文已清空，可以开始新话题');
    });
  };
  $('#stop-gen-code').onclick = () => {
    if (State.pendingAbort) { State.pendingAbort(); State.pendingAbort = null; }
    const btn = $('#stop-gen-code'); if (btn) btn.style.display = 'none';
    _sendCooldown = false;
    const sb = $('#send-btn'); if (sb) { sb.disabled = false; sb.style.opacity = ''; }
    toast('已停止生成');
  };

  nbRenderCells();

  // 全选复选框（全选状态由 nbRenderCells 内的 cell 复选框/删除逻辑就地更新）
  $('#nb-select-all').onchange = () => {
    const v = $('#nb-select-all').checked;
    nb.cells.forEach(c => c.selected = v);
    // 修复：原引用未定义的 root 变量（ReferenceError），勾选框 UI 不更新
    document.querySelectorAll('.nb-cell-cb').forEach(cb => cb.checked = v);
  };

  // AI 快捷指令：仅对勾选的 cell 生效
  $$('.code-toolbar button[data-act]').forEach(b => b.onclick = () => {
    // 从 CodeMirror 或降级 textarea 同步
    for (let i = 0; i < nb.cells.length; i++) {
      if (nb.cells[i].type !== 'code') continue;
      if (window.CodeMirrorNB) { nb.cells[i].source = window.CodeMirrorNB.getValue(String(i)); }
      else { const fb = document.querySelector(`.nb-source-fallback[data-idx="${i}"]`); if (fb) nb.cells[i].source = fb.value; }
    }
    const selectedCode = nb.cells.filter(c => c.type === 'code' && c.selected).map(c => c.source);
    const allCode = selectedCode.join('\n\n');
    if (!allCode.trim()) return toast('请先勾选并输入代码', 'warn');
    const prompts = {
      explain: '请用中文详细解释以下代码的功能、逻辑和关键实现：',
      fix: '请检查以下代码是否存在 Bug，并给出修复后的完整代码与说明：',
      optimize: '请优化以下代码的性能、可读性，并解释优化点：',
      check: '请对以下代码进行全面的代码检查，包括潜在错误、安全隐患、代码规范和性能问题，并给出改进建议：',
      comment: '请为以下代码添加详尽的中文注释，并保持原有逻辑：',
      refactor: '请重构以下代码以提升可读性和可维护性，并解释重构思路：',
      doc: '请基于以下代码生成 Markdown 格式的 API 文档：',
    };
    sendChat(`${prompts[b.dataset.act]}\n\n\`\`\`\n${allCode}\n\`\`\``);
  });

  $('#nb-add-code').onclick = () => {
    const newCell = { id: `cell_${Date.now()}_${(crypto.randomUUID ? crypto.randomUUID().slice(0, 8) : Math.random().toString(36).substr(2, 6))}`, type: 'code', source: '', output: '', selected: true };
    nb.cells.push(newCell);
    nbRenderCells();
    if (State._collabRoom) _onCellAdd(newCell, nb.cells.length >= 2 ? nb.cells[nb.cells.length-2].id : null);
  };
  $('#nb-add-md').onclick = () => {
    const newCell = { id: `cell_${Date.now()}_${(crypto.randomUUID ? crypto.randomUUID().slice(0, 8) : Math.random().toString(36).substr(2, 6))}`, type: 'markdown', source: '', output: '', selected: true };
    nb.cells.push(newCell);
    nbRenderCells();
    if (State._collabRoom) _onCellAdd(newCell, nb.cells.length >= 2 ? nb.cells[nb.cells.length-2].id : null);
  };
  $('#nb-run-all').onclick = () => nbRunAll();
  $('#nb-clear').onclick = () => {
    if (State._collabRoom) { toast('协作中不能清空所有 cell', 'warn'); return; }
    // 终审七批（P3，逐控件交互验证发现）：清空前确认——原实现点击即把全部 cell
    // 替换为一个空 cell 且无任何提示，学生写满一屏代码后误点即全部丢失
    // （notebook 内容仅在前端状态，未导出/未存网盘的部分无法恢复）。
    // 仅在确实有内容时确认，空 notebook 点清空仍保持一步到位的顺畅体验。
    const _doClear = () => {
      nb.cells = [{ id: `cell_${Date.now()}_${(crypto.randomUUID ? crypto.randomUUID().slice(0, 8) : Math.random().toString(36).substr(2, 6))}`, type: 'code', source: '', output: '', selected: true }];
      nbRenderCells(); toast('已清空');
    };
    const _filled = (nb.cells || []).filter(c => (c.source || '').trim()).length;
    if (!_filled) { _doClear(); return; }
    modal('清空所有单元格', `<p style="color:#374151;line-height:1.7;">将删除全部 <strong>${nb.cells.length}</strong> 个单元格（其中 <strong>${_filled}</strong> 个含代码），仅保留一个空白单元格。<br><span style="color:#dc2626;">此操作不可撤销</span>——如需保留，请先用「📤 导出」保存为 .ipynb。</p>`,
          () => { _doClear(); }, { danger: true, okText: '确认清空' });
  };

  $('#nb-lib-help').onclick = () => {
    modal('📦 Python 第三方库使用说明', `
      <div style="font-size:13px;line-height:1.8;">
        <h3 style="font-size:14px;margin:0 0 8px;">✅ 已预装的常用库</h3>
        <p style="color:#6b7280;margin:0 0 8px;">以下库已安装，可直接 <code style="background:#f3f4f6;padding:1px 4px;border-radius:3px;">import</code> 使用：</p>
        <table style="width:100%;border-collapse:collapse;font-size:12px;margin-bottom:16px;">
          <thead><tr style="background:#f3f4f6;"><th style="padding:6px 8px;text-align:left;border-bottom:1px solid #e5e7eb;">库名</th><th style="padding:6px 8px;text-align:left;border-bottom:1px solid #e5e7eb;">import 语句</th><th style="padding:6px 8px;text-align:left;border-bottom:1px solid #e5e7eb;">用途</th></tr></thead>
          <tbody>
            <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">NumPy</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;">import numpy as np</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">数值计算、数组运算</td></tr>
            <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">Matplotlib</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;">import matplotlib.pyplot as plt</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">数据可视化、绘图</td></tr>
            <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">Pandas</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;">import pandas as pd</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">数据分析、表格处理</td></tr>
            <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">SciPy</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;">import scipy</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">科学计算、统计</td></tr>
            <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">SymPy</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;">import sympy</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">符号数学、方程求解</td></tr>
            <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">Requests</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;">import requests</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">HTTP 请求</td></tr>
            <tr><td style="padding:4px 8px;">BeautifulSoup</td><td style="padding:4px 8px;font-family:monospace;">from bs4 import BeautifulSoup</td><td style="padding:4px 8px;">HTML/XML 解析</td></tr>
          </tbody>
        </table>

        <h3 style="font-size:14px;margin:0 0 8px;">🖥️ 自行安装第三方库</h3>
        <p style="color:#6b7280;margin:0 0 8px;">如需使用其他库，请在服务器上执行以下步骤：</p>
        <div style="background:#1e1e1e;color:#d4d4d4;padding:12px;border-radius:6px;font-family:Consolas,monospace;font-size:12px;line-height:2;margin-bottom:12px;">
          <div style="color:#6a9955;"># 步骤 1：打开命令提示符（CMD）或 PowerShell</div>
          <div style="color:#6a9955;"># 步骤 2：进入项目目录</div>
          <div>cd "项目安装目录"</div>
          <div style="color:#6a9955;"># 步骤 3：使用虚拟环境的 pip 安装库</div>
          <div>venv\\Scripts\\pip install 库名</div>
          <div style="color:#6a9955;"># 示例：安装 scikit-learn</div>
          <div>venv\\Scripts\\pip install scikit-learn</div>
          <div style="color:#6a9955;"># 示例：使用清华镜像加速安装</div>
          <div>venv\\Scripts\\pip install scikit-learn -i https://pypi.tuna.tsinghua.edu.cn/simple</div>
          <div style="color:#6a9955;"># 步骤 4：重启平台服务</div>
          <div style="color:#6a9955;"># 关闭当前运行的启动脚本窗口，重新双击 "AI Teaching Platform start.bat"</div>
        </div>

        <div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:6px;padding:8px 12px;font-size:11px;color:#1e40af;line-height:1.7;">
          💡 <b>提示</b>：所有教学库均安装在项目虚拟环境中，与系统 Python 完全隔离，确保项目可独立迁移和封装。如需将新库永久纳入项目，请将库名添加到 <code style="background:#dbeafe;padding:1px 4px;border-radius:3px;">backend\\requirements.txt</code> 的「教学库」区域。
        </div>

        <h3 style="font-size:14px;margin:12px 0 8px;">⏱️ 执行超时说明</h3>
        <p style="color:#6b7280;margin:0;">代码执行有超时限制（由管理员配置，默认 10 秒）。如需运行耗时较长的代码（如大数据分析、模型训练），请联系管理员在「系统设置 → 代码执行设置」中调整超时时间。</p>
      </div>
    `, null, { width: '680px', okText: '知道了' });
  };

  $('#nb-export').onclick = async () => {
    const selectedCells = nb.cells.filter(c => c.selected);
    if (selectedCells.length === 0) return toast('请先勾选要导出的cell', 'warn');
    showNbExportModal(selectedCells);
  };

  $('#nb-import').onclick = () => showNbImportModal();

  // ── 协作按钮 ──
  $('#nb-collab').onclick = () => showCollabModal();
  // 协作中时更新按钮样式
  _updateCollabButton();
}

// ============= 编程界面：导入/导出 网盘默认 =============

// 默认子目录（学生可在网盘中找到自己的学习记录）
const NB_CLOUD_DIR = 'notebooks';

// 支持的格式：ipynb（默认）/ py / pyw / pyi
const NB_FORMATS = [
  { ext: 'ipynb', label: 'Jupyter Notebook', desc: '原始 Notebook 格式（默认）', icon: '📓' },
  { ext: 'py',    label: 'Python 脚本',      desc: 'IDE 友好的 .py，含 # %% cell 分隔',     icon: '🐍' },
  { ext: 'pyw',   label: 'Python 窗口脚本',  desc: 'Windows 图形界面脚本（无控制台）',      icon: '🪟' },
  { ext: 'pyi',   label: 'Python 类型存根',  desc: '存根参考文件，剥离 cell 分隔',          icon: '📎' },
];
const NB_IMPORT_EXTS = ['ipynb', 'py', 'pyw', 'pyi'];

// ── 工作台目录树共享缓存（修复：文件 tab / notebook 导入 / 下发弹窗三个入口
// 各自独立请求全量 tree；同屏进入多个入口时重复拉取。5 秒 TTL 共享一份，
// 写操作后 5 秒内自然过期，无需逐点失效 hook）──
let _wsTreeCache = null;
let _wsTreeCacheTs = 0;
const _WS_TREE_CACHE_TTL = 5000;

async function _getWsTree(force = false) {
  const now = Date.now();
  if (!force && _wsTreeCache && now - _wsTreeCacheTs < _WS_TREE_CACHE_TTL) {
    return _wsTreeCache;
  }
  const r = await api('/student/workspace/tree');
  _wsTreeCache = r;
  _wsTreeCacheTs = now;
  return r;
}

function _nbDefaultFilename(ext) {
  const d = new Date();
  const pad = n => String(n).padStart(2, '0');
  return `notebook_${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}_${pad(d.getHours())}-${pad(d.getMinutes())}.${ext}`;
}

async function _nbLoadCloudTree() {
  try {
    const r = await _getWsTree();
    return r.files || r || [];
  } catch (e) {
    return [];
  }
}

function _nbRenderCloudTree(items, prefix = '', depth = 0, opts = {}) {
  const { onPick, filterExt, filterExts, onlyDirs = false } = opts;
  const exts = filterExts || (filterExt ? [filterExt] : null);
  const padL = depth * 16;
  let html = '';
  for (const item of items) {
    const fp = prefix ? prefix + '/' + item.name : item.name;
    const extIcon = {ipynb:'📓',py:'🐍',pyw:'🪟',pyi:'📎'};
    if (item.type === 'dir') {
      const openKey = 'nb-cf-' + fp.replace(/[^a-zA-Z0-9_]/g, '_');
      html += `<div style="padding:2px 0;margin-left:${padL}px;">
        <span data-nb-cf-toggle="${escapeHtml(fp)}" data-nb-cf-key="${openKey}" style="cursor:pointer;font-size:13px;font-weight:500;color:#1e40af;display:inline-flex;align-items:center;gap:4px;padding:3px 6px;border-radius:4px;transition:background .12s;" onmouseover="this.style.background='#e0e7ff'" onmouseout="this.style.background=''">
          <span style="font-size:15px;">📁</span> ${escapeHtml(item.name)}
        </span>
        <div id="${openKey}" style="display:none;border-left:2px solid #c7d2fe;margin-left:${padL+8}px;"></div>
      </div>`;
    } else {
      if (onlyDirs) continue;
      if (exts && !exts.some(e => item.name.toLowerCase().endsWith(e.toLowerCase()))) continue;
      const ext = (item.name || '').split('.').pop().toLowerCase();
      const icon = extIcon[ext] || '📄';
      const sizeStr = (item.size || 0) > 1024 ? ((item.size/1024).toFixed(1) + ' KB') : (item.size + ' B');
      html += `<div style="padding:2px 0;margin-left:${padL}px;">
        <span style="display:flex;align-items:center;gap:6px;cursor:pointer;padding:4px 8px;border-radius:4px;transition:background .12s;color:#4f46e5;font-size:13px;" data-nb-cf-pick="${escapeHtml(fp)}" title="${escapeHtml(fp)} — ${sizeStr}" onmouseover="this.style.background='#ede9fe'" onmouseout="this.style.background=''">
          <span style="font-size:15px;">${icon}</span>
          <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(item.name)}</span>
          <span style="color:#9ca3af;font-size:11px;flex-shrink:0;">${sizeStr}</span>
        </span>
      </div>`;
    }
  }
  return html;
}

function showNbExportModal(selectedCells) {
  if (!selectedCells || selectedCells.length === 0) {
    return toast('请先勾选要导出的 cell', 'warn');
  }
  const fmtCards = NB_FORMATS.map((f, i) => `
    <label class="nb-exp-fmt-card" style="display:flex;align-items:flex-start;gap:10px;padding:10px 14px;border:2px solid ${i===0?'#3b82f6':'#e5e7eb'};border-radius:8px;cursor:pointer;background:${i===0?'#eff6ff':'#fff'};margin-bottom:6px;transition:all .15s;">
      <input type="radio" name="nb-exp-fmt" value="${f.ext}" ${i===0?'checked':''} style="flex-shrink:0;width:16px;height:16px;margin-top:2px;accent-color:#3b82f6;" />
      <span style="font-size:28px;flex-shrink:0;line-height:1.2;">${f.icon}</span>
      <span style="line-height:1.3;flex:1;">
        <span style="font-weight:600;font-size:14px;color:#1f2937;">.${f.ext} — ${f.label}</span>
        <span style="display:block;color:#6b7280;font-size:12px;margin-top:2px;">${f.desc}</span>
      </span>
    </label>
  `).join('');

  const body = `
    <div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:8px;padding:10px 14px;margin-bottom:16px;display:flex;align-items:center;gap:10px;">
      <span style="font-size:24px;">📋</span>
      <span style="font-size:13px;color:#1e40af;">将导出 <b style="font-size:16px;">${selectedCells.length}</b> 个 cell</span>
    </div>
    <div class="form-group" style="margin-bottom:12px;">
      <label style="display:block;margin-bottom:8px;font-weight:600;font-size:13px;color:#374151;">📄 文件格式</label>
      <div id="nb-exp-fmt-list">${fmtCards}</div>
    </div>
    <div class="form-group" style="margin-bottom:8px;">
      <label style="display:block;margin-bottom:8px;font-weight:600;font-size:13px;color:#374151;">💾 保存位置</label>
      <div style="display:flex;gap:8px;margin-bottom:8px;">
        <label style="flex:1;display:flex;align-items:flex-start;gap:10px;padding:10px 14px;border:2px solid #3b82f6;border-radius:8px;cursor:pointer;background:#eff6ff;">
          <input type="radio" name="nb-exp-dest" value="cloud" checked style="flex-shrink:0;width:16px;height:16px;margin-top:2px;accent-color:#3b82f6;" />
          <span style="line-height:1.4;">☁️ <b style="color:#1e40af;">保存到网盘</b><br><span style="font-size:11px;color:#6b7280;">方便跨设备访问</span></span>
        </label>
        <label style="flex:1;display:flex;align-items:flex-start;gap:10px;padding:10px 14px;border:2px solid #e5e7eb;border-radius:8px;cursor:pointer;background:#fff;">
          <input type="radio" name="nb-exp-dest" value="local" style="flex-shrink:0;width:16px;height:16px;margin-top:2px;accent-color:#6b7280;" />
          <span style="line-height:1.4;">💻 <b style="color:#374151;">下载到本地</b><br><span style="font-size:11px;color:#6b7280;">直接保存到电脑</span></span>
        </label>
      </div>
    </div>
    <div id="nb-exp-cloud-opts" class="form-group" style="background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:12px;">
      <label style="display:block;margin-bottom:6px;font-weight:600;font-size:12px;color:#374151;">📁 保存路径</label>
      <div style="display:flex;gap:6px;margin-bottom:8px;">
        <input id="nb-exp-path" value="${escapeHtml(NB_CLOUD_DIR + '/' + _nbDefaultFilename('ipynb'))}" style="flex:1;padding:8px 10px;border:1px solid #d1d5db;border-radius:6px;font-family:Consolas,monospace;font-size:12px;background:#fff;" />
        <button id="nb-exp-browse-btn" class="btn btn-sm" style="padding:6px 12px;background:#f3f4f6;border:1px solid #d1d5db;border-radius:6px;color:#374151;white-space:nowrap;">📂 浏览</button>
      </div>
      <div id="nb-exp-tree" style="max-height:180px;overflow:auto;border:1px solid #e5e7eb;border-radius:6px;padding:8px;background:#fff;font-size:12px;display:none;"></div>
      <small style="color:#9ca3af;font-size:11px;">默认保存到 <code style="background:#e5e7eb;padding:1px 4px;border-radius:3px;">${NB_CLOUD_DIR}/</code> 子目录</small>
    </div>
  `;
  modal('📤 导出 Notebook', body, async (root) => {
    const fmt = root.querySelector('input[name="nb-exp-fmt"]:checked').value;
    const dest = root.querySelector('input[name="nb-exp-dest"]:checked').value;
    if (dest === 'local') {
      await _nbDoExportLocal(selectedCells, fmt);
      return true;
    }
    const path = root.querySelector('#nb-exp-path').value.trim();
    if (!path) { toast('请填写保存路径', 'warn'); return false; }
    const expected = '.' + fmt;
    if (!path.toLowerCase().endsWith(expected)) { toast('文件名必须以 ' + expected + ' 结尾，当前：' + path, 'warn'); return false; }
    if (/[\x00-\x1f\\:*?"<>|]/.test(path)) { toast('路径含非法字符', 'warn'); return false; }
    await _nbDoExportCloud(selectedCells, fmt, path);
    return true;
  }, { width: '640px', okText: '导出' });

  // bind events
  const cloudOpts = document.getElementById('nb-exp-cloud-opts');
  const treeEl = document.getElementById('nb-exp-tree');
  document.querySelectorAll('input[name="nb-exp-dest"]').forEach(r => {
    r.addEventListener('change', () => {
      cloudOpts.style.opacity = r.value === 'cloud' && r.checked ? '1' : '0.5';
      cloudOpts.style.pointerEvents = r.value === 'cloud' && r.checked ? '' : 'none';
    });
  });
  // browse button
  const browseBtn = document.getElementById('nb-exp-browse-btn');
  if (browseBtn) {
    browseBtn.onclick = () => {
      const t = document.getElementById('nb-exp-tree');
      if (t) t.style.display = t.style.display === 'none' ? 'block' : 'none';
    };
  }

  const pathInput = document.getElementById('nb-exp-path');
  // format switch → update filename
  document.querySelectorAll('input[name="nb-exp-fmt"]').forEach(r => {
    r.addEventListener('change', () => {
      pathInput.value = NB_CLOUD_DIR + '/' + _nbDefaultFilename(r.value);
      // highlight selected card
      document.querySelectorAll('.nb-exp-fmt-card').forEach(c => {
        c.style.borderColor = '#e5e7eb'; c.style.background = '#fff';
      });
      const card = r.closest('.nb-exp-fmt-card');
      if (card) { card.style.borderColor = '#3b82f6'; card.style.background = '#eff6ff'; }
    });
  });
  // dest card highlighting
  document.querySelectorAll('input[name="nb-exp-dest"]').forEach(r => {
    r.addEventListener('change', () => {
      document.querySelectorAll('input[name="nb-exp-dest"]').forEach(r2 => {
        const card = r2.closest('label');
        if (card) { card.style.borderColor = '#e5e7eb'; card.style.background = '#fff'; }
      });
      const card = r.closest('label');
      if (card && r.checked) { card.style.borderColor = '#3b82f6'; card.style.background = '#eff6ff'; }
    });
  });

  (async () => {
    treeEl.innerHTML = '<div style="color:#9ca3af;padding:8px;text-align:center;">加载目录…</div>';
    const tree = await _nbLoadCloudTree();
    treeEl.innerHTML = tree.length
      ? _nbRenderCloudTree(tree, '', 0, { onlyDirs: true })
      : '<div style="color:#9ca3af;padding:8px;">📭 网盘为空，文件将保存到 ' + NB_CLOUD_DIR + '/ 子目录</div>';
    const bindTreeToggle = (container) => {
      container.querySelectorAll('[data-nb-cf-toggle]').forEach(el => {
        el.onclick = () => {
          const fp = el.dataset.nbCfToggle;
          const key = el.dataset.nbCfKey;
          const sub = document.getElementById(key);
          if (!sub) return;
          if (sub.style.display === 'none' || !sub.style.display) {
            sub.style.display = 'block';
            if (!sub.innerHTML) {
              const items = _nbFlattenTreeAtPath(tree, fp);
              sub.innerHTML = _nbRenderCloudTree(items, fp, 1, { onlyDirs: true });
              bindTreeToggle(sub);
            }
          } else {
            sub.style.display = 'none';
          }
        };
      });
      // click on directory name to fill path
      container.querySelectorAll('[data-nb-cf-toggle]').forEach(el => {
        el.addEventListener('dblclick', () => {
          const fp = el.dataset.nbCfToggle;
          const ext = pathInput.value.split('.').pop();
          pathInput.value = fp + '/' + _nbDefaultFilename(ext || 'ipynb');
        });
      });
    };
    bindTreeToggle(treeEl);
  })();
}

function _nbFlattenTreeAtPath(tree, targetPath) {
  if (!targetPath || targetPath === '.' ) return tree;
  const parts = targetPath.split('/');
  let cur = tree;
  for (const p of parts) {
    const found = cur.find(x => x.name === p && x.type === 'dir');
    if (!found) return [];
    cur = found.children || [];
  }
  return cur;
}

async function _nbDoExportLocal(selectedCells, fmt = 'ipynb') {
  try {
    const r = await api('/student/notebook/export', {
      method: 'POST',
      body: JSON.stringify({ cells: selectedCells, format: fmt, filename: _nbDefaultFilename(fmt) }),
    });
    const content = r.content || '';
    const blob = new Blob([content], { type: r.mime || 'text/plain' });
    const blobUrl = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = blobUrl;
    a.download = r.filename_hint || _nbDefaultFilename(fmt);
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(blobUrl); }, 1000);
    toast(`已下载 ${selectedCells.length} 个cell（.${fmt}）`);
  } catch (e) { toast(e.message, 'error'); }
}

async function _nbDoExportCloud(selectedCells, fmt = 'ipynb', path = '') {
  try {
    const r = await api('/student/notebook/export', {
      method: 'POST',
      body: JSON.stringify({ cells: selectedCells, format: fmt, filename: _nbDefaultFilename(fmt) }),
    });
    await api('/student/workspace/write', { method: 'POST', body: JSON.stringify({ path, content: r.content || '' }) });
    toast(`已保存到网盘：${path}（${selectedCells.length} 个cell，.${fmt}）`);
  } catch (e) { toast(e.message || '保存到网盘失败', 'error'); }
}

function showNbImportModal() {
  const body = `
    <div style="background:#fef3c7;border:1px solid #fcd34d;border-radius:8px;padding:10px 14px;margin-bottom:16px;display:flex;align-items:center;gap:10px;">
      <span style="font-size:24px;">💡</span>
      <span style="font-size:12px;color:#92400e;">支持 <b>.ipynb</b> / <b>.py</b> / <b>.pyw</b> / <b>.pyi</b> 文件，导入的 cell 将插入到当前选中位置</span>
    </div>
    <div class="form-group" style="margin-bottom:12px;">
      <label style="display:block;margin-bottom:8px;font-weight:600;font-size:13px;color:#374151;">📂 选择来源</label>
      <div style="display:flex;gap:8px;margin-bottom:8px;">
        <label style="flex:1;display:flex;align-items:flex-start;gap:10px;padding:10px 14px;border:2px solid #3b82f6;border-radius:8px;cursor:pointer;background:#eff6ff;">
          <input type="radio" name="nb-imp-src" value="cloud" checked style="flex-shrink:0;width:16px;height:16px;margin-top:2px;accent-color:#3b82f6;" />
          <span style="line-height:1.4;">☁️ <b style="color:#1e40af;">从网盘选择</b><br><span style="font-size:11px;color:#6b7280;">选择已上传的文件</span></span>
        </label>
        <label style="flex:1;display:flex;align-items:flex-start;gap:10px;padding:10px 14px;border:2px solid #e5e7eb;border-radius:8px;cursor:pointer;background:#fff;">
          <input type="radio" name="nb-imp-src" value="local" style="flex-shrink:0;width:16px;height:16px;margin-top:2px;accent-color:#6b7280;" />
          <span style="line-height:1.4;">💻 <b style="color:#374151;">本地上传</b><br><span style="font-size:11px;color:#6b7280;">从电脑选择文件</span></span>
        </label>
      </div>
    </div>
    <div id="nb-imp-cloud-opts" class="form-group" style="background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:12px;">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;">
        <span style="font-weight:600;font-size:12px;color:#374151;">📁 网盘文件</span>
        <span style="font-size:11px;color:#9ca3af;">点击文件选中</span>
      </div>
      <div id="nb-imp-picked" style="margin-bottom:8px;padding:8px 12px;background:#f0fdf4;border:1px solid #bbf7d0;border-radius:6px;font-size:12px;color:#6b7280;display:flex;align-items:center;gap:6px;">
        <span>📄</span><span id="nb-imp-picked-text">未选择文件 — 请在下方点击要导入的文件</span>
      </div>
      <div id="nb-imp-tree" style="max-height:280px;overflow:auto;border:1px solid #e5e7eb;border-radius:6px;padding:8px;background:#fff;font-size:13px;"></div>
      <small style="color:#9ca3af;font-size:11px;margin-top:4px;display:block;">仅显示 <code style="background:#e5e7eb;padding:1px 3px;border-radius:3px;">.ipynb .py .pyw .pyi</code> 文件</small>
    </div>
  `;
  modal('📥 导入 Notebook', body, async (root) => {
    const src = root.querySelector('input[name="nb-imp-src"]:checked').value;
    if (src === 'local') {
      _nbDoImportLocal();
      return true;
    }
    const picked = document.getElementById('nb-imp-picked');
    if (!picked || !picked.dataset.filepath) { toast('请先在下方文件列表中点击选择一个文件', 'warn'); return false; }
    await _nbDoImportCloud(picked.dataset.filepath);
    return true;
  }, { width: '640px', okText: '导入' });

  const cloudOpts = document.getElementById('nb-imp-cloud-opts');
  const treeEl = document.getElementById('nb-imp-tree');
  document.querySelectorAll('input[name="nb-imp-src"]').forEach(r => {
    r.addEventListener('change', () => {
      cloudOpts.style.opacity = r.value === 'cloud' && r.checked ? '1' : '0.5';
      cloudOpts.style.pointerEvents = r.value === 'cloud' && r.checked ? '' : 'none';
      // highlight card
      document.querySelectorAll('input[name="nb-imp-src"]').forEach(r2 => {
        const card = r2.closest('label');
        if (card) { card.style.borderColor = '#e5e7eb'; card.style.background = '#fff'; }
      });
      const card = r.closest('label');
      if (card && r.checked) { card.style.borderColor = '#3b82f6'; card.style.background = '#eff6ff'; }
    });
  });

  treeEl.innerHTML = '<div style="color:#9ca3af;padding:8px;text-align:center;">加载中…</div>';

  (async () => {
    const tree = await _nbLoadCloudTree();
    const hasFiles = tree.length > 0;
    treeEl.innerHTML = hasFiles
      ? _nbRenderCloudTree(tree, '', 0, { filterExts: NB_IMPORT_EXTS })
      : `<div style="text-align:center;padding:20px;color:#9ca3af;">
        <div style="font-size:36px;margin-bottom:8px;">📭</div>
        <div>网盘中暂无 Notebook 文件</div>
        <div style="font-size:11px;margin-top:4px;">请先在「我的网盘」中上传 .ipynb / .py 文件</div>
      </div>`;

    const bind = (container) => {
      container.querySelectorAll('[data-nb-cf-toggle]').forEach(el => {
        el.onclick = async () => {
          const fp = el.dataset.nbCfToggle;
          const key = el.dataset.nbCfKey;
          const sub = document.getElementById(key);
          if (!sub) return;
          if (sub.style.display === 'none' || !sub.style.display) {
            sub.style.display = 'block';
            if (!sub.innerHTML) {
              const items = _nbFlattenTreeAtPath(tree, fp);
              sub.innerHTML = _nbRenderCloudTree(items, fp, 1, { filterExts: NB_IMPORT_EXTS });
              bind(sub);
            }
          } else {
            sub.style.display = 'none';
          }
        };
      });
      container.querySelectorAll('[data-nb-cf-pick]').forEach(el => {
        el.onclick = () => {
          const fp = el.dataset.nbCfPick;
          const picked = document.getElementById('nb-imp-picked');
          picked.dataset.filepath = fp;
          const textEl = document.getElementById('nb-imp-picked-text');
          if (textEl) textEl.textContent = fp;
          picked.style.background = '#f0fdf4';
          picked.style.borderColor = '#4ade80';
        };
        el.addEventListener('dblclick', () => {
          const fp = el.dataset.nbCfPick;
          const picked = document.getElementById('nb-imp-picked');
          picked.dataset.filepath = fp;
          // trigger import
          $('#m-ok').click();
        });
      });
    };
    bind(treeEl);
  })();
}

async function _nbDoImportLocal() {
  const input = document.createElement('input');
  input.type = 'file';
  input.accept = '.ipynb,.py,.pyw,.pyi';
  input.onchange = async () => {
    const file = input.files[0];
    if (!file) return;
    try {
      const text = await file.text();
      const fmt = _nbExtFromFilename(file.name);
      await _nbImportNotebookContent(text, fmt);
    } catch (e) { toast(e.message, 'error'); }
  };
  input.click();
}

async function _nbDoImportCloud(path) {
  try {
    const r = await api('/student/workspace/read?path=' + encodeURIComponent(path));
    if (!r.content && r.content !== '') {
      toast('文件内容为空或无法读取（可能是二进制文件）', 'error');
      return;
    }
    const fmt = _nbExtFromFilename(path);
    if (!fmt) {
      toast('无法识别文件格式，仅支持 .ipynb / .py / .pyw / .pyi', 'error');
      return;
    }
    await _nbImportNotebookContent(r.content || '', fmt);
  } catch (e) { toast(e.message || '读取网盘文件失败', 'error'); }
}

function _nbExtFromFilename(name) {
  const m = (name || '').toLowerCase().match(/\.(ipynb|py|pyw|pyi)$/);
  return m ? m[1] : '';
}

async function _nbImportNotebookContent(text, fmt = '') {
  const r = await api('/student/notebook/import', {
    method: 'POST',
    body: JSON.stringify({ content: text, format: fmt }),
  });
  const importedCells = r.cells.map(c => ({ type: c.cell_type, source: c.source, output: '', selected: true }));
  const notebook = State._notebook;
  if (!notebook || !notebook.cells) {
    State._notebook = { cells: [], sessionId: 'nb-' + Date.now() };
  }
  const selectedIndices = [];
  notebook.cells.forEach((c, i) => { if (c.selected) selectedIndices.push(i); });
  if (selectedIndices.length > 0) {
    const firstIdx = selectedIndices[0];
    for (let k = selectedIndices.length - 1; k >= 0; k--) {
      notebook.cells.splice(selectedIndices[k], 1);
    }
    notebook.cells.splice(firstIdx, 0, ...importedCells);
  } else {
    notebook.cells.push(...importedCells);
  }
  nbRenderCells();
  const detected = r.format || fmt || '?';
  toast(`已导入 ${importedCells.length} 个cell（${detected}）`);
}

function nbStdinSummary(stdin) {
  const s = String(stdin || '');
  if (!s) return '标准输入';
  const lines = s.replace(/\n$/, '').split('\n').length;
  return `输入 ${lines} 行`;
}

function nbEditStdin(idx) {
  const nb = State._notebook;
  const cell = nb && nb.cells ? nb.cells[idx] : null;
  if (!cell) return;
  modal(`⌨ 标准输入 · 第 ${idx + 1} 个代码块`, `
    <div style="font-size:12px;color:#6b7280;margin-bottom:8px;line-height:1.7;">
      每行对应程序的一次 input()。例如 3 号题 C2-13：第一行填评委人数，接下来每行填一个评分：<br>
      <code style="background:#f3f4f6;padding:2px 6px;border-radius:4px;">3</code>
      <code style="background:#f3f4f6;padding:2px 6px;border-radius:4px;">80</code>
      <code style="background:#f3f4f6;padding:2px 6px;border-radius:4px;">90</code>
      <code style="background:#f3f4f6;padding:2px 6px;border-radius:4px;">70</code>
    </div>
    <textarea id="nb-stdin-edit" rows="12" spellcheck="false" placeholder="每行一个输入…" style="width:100%;box-sizing:border-box;padding:10px;border:1px solid #d1d5db;border-radius:8px;font-family:Consolas,monospace;font-size:13px;line-height:1.6;resize:vertical;">${escapeHtml(cell.stdin || '')}</textarea>`, () => {
    cell.stdin = $('#nb-stdin-edit')?.value || '';
    const btn = document.querySelector(`.nb-stdin-btn[data-stdin-idx="${idx}"]`);
    if (btn) btn.textContent = '⌨ ' + nbStdinSummary(cell.stdin);
    return true;
  }, { okText: '保存', width: '560px' });
  setTimeout(() => { const ta = $('#nb-stdin-edit'); if (ta) { ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length); } }, 50);
}

function nbRenderCells() {
  const root = $('#nb-cells');
  if (!root) return;
  const nb = State._notebook;
  const mdStyle = 'font-family:Consolas,\"Courier New\",monospace;font-size:13px;line-height:1.5;tab-size:4;-moz-tab-size:4;';

  // 销毁旧的 CodeMirror 实例（修复：原只按新数组索引销毁，删除 cell 后
  // 旧数组末尾实例的 key ≥ 新长度永不销毁 → EditorView 实例泄漏）。
  // 改为遍历渲染前的旧 DOM 元素销毁全部旧实例，覆盖已删除的索引。
  root.querySelectorAll('.nb-cm-wrap').forEach(el => {
    const i = parseInt(el.dataset.cmIdx);
    if (!Number.isNaN(i)) { try { window.CodeMirrorNB?.destroy(String(i)); } catch {} }
  });

  root.innerHTML = nb.cells.map((cell, idx) => `
    <div class="nb-cell" style="margin-bottom:10px;border:1px solid ${cell.type==='markdown'?'#e5c07b':'#3a3f47'};border-radius:6px;overflow:hidden;">
      <div style="display:flex;align-items:center;padding:4px 10px;background:${cell.type==='markdown'?'#fef9e7':'#1e2127'};border-bottom:1px solid ${cell.type==='markdown'?'#f0e5c0':'#3a3f47'};gap:8px;">
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;">
          <input type="checkbox" class="nb-cell-cb" data-cb-idx="${idx}" ${cell.selected?'checked':''} style="width:15px;height:15px;cursor:pointer;accent-color:#61afef;" />
        </label>
        <span style="font-size:11px;color:${cell.type==='markdown'?'#b8860b':'#61afef'};font-weight:600;">${cell.type==='markdown'?'📝 Markdown':'🐍 Python'} [${idx+1}]</span>
        <span style="flex:1;"></span>
        ${cell.type==='code' ? `<button class="btn btn-sm nb-stdin-btn" data-stdin-idx="${idx}" title="设置标准输入（支持多行，每行对应一次 input()）" style="font-size:11px;padding:2px 8px;border:1px solid #4a505a;border-radius:3px;background:#0d1117;color:#c9d1d9;cursor:pointer;">⌨ ${nbStdinSummary(cell.stdin)}</button>` : ''}
        ${cell.type==='code' ? `<button class="btn btn-sm nb-flow-btn" data-flow-idx="${idx}" title="运行并弹出流程图（回放真实执行步骤）" style="font-size:11px;padding:2px 8px;border:1px solid #2e86c1;border-radius:3px;background:#1a5276;color:#85c1e9;cursor:pointer;font-weight:600;">🧩 流程图</button>` : ''}
        ${cell.type==='code'?`<button class="btn btn-sm nb-run-btn" data-idx="${idx}" style="font-size:11px;padding:2px 10px;background:#98c379;color:#1e2127;border:none;border-radius:3px;cursor:pointer;font-weight:600;">▶ 运行</button>`:''}
        <button class="btn btn-sm nb-del-btn" data-idx="${idx}" style="font-size:11px;padding:2px 8px;background:transparent;color:#7f848e;border:1px solid #4a505a;border-radius:3px;cursor:pointer;">✕</button>
      </div>
      ${cell.type==='markdown' ? `
        <textarea class="nb-source" data-idx="${idx}" rows="3" style="width:100%;border:none;padding:10px 12px;${mdStyle}resize:vertical;outline:none;background:#fefefe;color:#383a42;" placeholder="输入 Markdown 内容…">${escapeHtml(cell.source)}</textarea>
        ${cell.source ? `<div class="nb-md-preview" style="padding:8px 16px;background:#fefefe;color:#383a42;line-height:1.6;">${renderMarkdown(cell.source)}</div>` : ''}
      ` : `
        <div class="nb-cm-wrap" data-cm-idx="${idx}" style="min-height:80px;"></div>
        <textarea class="nb-source-fallback" data-idx="${idx}" rows="5" style="display:none;width:100%;border:none;padding:10px 12px;font-family:Consolas,'Courier New',monospace;font-size:13px;line-height:1.6;tab-size:4;resize:vertical;outline:none;background:#282c34;color:#abb2bf;caret-color:#528bff;" placeholder="输入 Python 代码…">${escapeHtml(cell.source)}</textarea>
      `}
      ${cell.figure ? `<div style="border-top:1px solid #21262d;padding:8px;background:#fafafa;text-align:center;"><img src="${escapeHtml(String(cell.figure))}" style="max-width:100%;max-height:300px;border-radius:4px;" alt="matplotlib figure" /></div>` : ''}
      ${cell.output ? `<pre class="nb-output" style="margin:0;padding:10px 12px;background:#0d1117;color:${cell.output.includes('⚠')||cell.output.includes('Error')||cell.output.includes('Traceback')?'#e06c75':'#98c379'};font-family:Consolas,\"Courier New\",monospace;font-size:12px;line-height:1.5;max-height:180px;overflow:auto;white-space:pre-wrap;tab-size:4;-moz-tab-size:4;border-top:1px solid #21262d;">${escapeHtml(cell.output)}</pre>` : ''}
    </div>`).join('');

  // 初始化 CodeMirror 实例（仅代码 cell），不可用时降级为 textarea
  requestAnimationFrame(() => {
    root.querySelectorAll('.nb-cm-wrap').forEach(el => {
      const idx = parseInt(el.dataset.cmIdx);
      const fallback = el.parentElement.querySelector('.nb-source-fallback');
      if (window.CodeMirrorNB) {
        if (fallback) fallback.style.display = 'none';
        window.CodeMirrorNB.create(el, nb.cells[idx]?.source || '', (newVal) => {
          nb.cells[idx].source = newVal;
          // 协作同步
          if (State._collabRoom && nb.cells[idx]?.id) _onCellEdit(nb.cells[idx].id, newVal);
        });
      } else {
        // CodeMirror 未加载，使用 textarea 降级
        el.style.display = 'none';
        if (fallback) fallback.style.display = '';
      }
    });
  });

  // Markdown 及降级 textarea 事件
  root.querySelectorAll('.nb-source, .nb-source-fallback').forEach(ta => {
    ta.oninput = () => { const i = parseInt(ta.dataset.idx); nb.cells[i].source = ta.value; if (State._collabRoom && nb.cells[i]?.id) _onCellEdit(nb.cells[i].id, ta.value); };
  });
  // stdin 输入：多行输入弹窗（单行 input 无法为多个 input() 提供多行数据）
  root.querySelectorAll('.nb-stdin-btn').forEach(btn => {
    btn.onclick = () => nbEditStdin(parseInt(btn.dataset.stdinIdx));
  });
  // cell 复选框
  root.querySelectorAll('.nb-cell-cb').forEach(cb => {
    cb.onchange = () => {
      const i = parseInt(cb.dataset.cbIdx);
      nb.cells[i].selected = cb.checked;
      const allCb = $('#nb-select-all');
      if (allCb) allCb.checked = nb.cells.length > 0 && nb.cells.every(c => c.selected);
    };
  });
  root.querySelectorAll('.nb-run-btn').forEach(btn => btn.onclick = () => nbRunCell(parseInt(btn.dataset.idx)));
  root.querySelectorAll('.nb-flow-btn').forEach(btn => btn.onclick = () => nbRunCell(parseInt(btn.dataset.flowIdx), true));
  root.querySelectorAll('.nb-del-btn').forEach(btn => btn.onclick = () => {
    const i = parseInt(btn.dataset.idx);
    const deletedCellId = nb.cells[i]?.id;
    if (nb.cells.length <= 1) { nb.cells[0] = { type: 'code', source: '', output: '', selected: true }; }
    else { try { window.CodeMirrorNB?.destroy(String(i)); } catch {} nb.cells.splice(i, 1); }
    if (State._collabRoom && deletedCellId) _onCellDelete(deletedCellId);
    nbRenderCells();
    const allCb = $('#nb-select-all');
    if (allCb) allCb.checked = nb.cells.length > 0 && nb.cells.every(c => c.selected);
  });

  // 协作模式：渲染编辑权按钮
  setTimeout(() => _renderCellEditButtons(), 50);
}

// 全局：协作模式下列锁定 cell 阻止 focus 进入（只注册一次）
{
  let _lockGuardInstalled = false;
  window._installCollabLockGuard = () => {
    if (_lockGuardInstalled) return;
    _lockGuardInstalled = true;
    // 修复 P2：focusin 事件不可取消（原 preventDefault 无效，聚焦照样进入被锁
    // cell），改用 focus 事件（可取消）+ 保留 blur 兜底双重保障；锁状态判定
    // 同步改为 cellId 为键（与 _lockCellForPeer 配套）
    document.addEventListener('focus', (e) => {
      if (!State._collabRoom || !State._cellLockedByPeer) return;
      const cellsRoot = $('#nb-cells');
      if (!cellsRoot) return;
      let el = e.target;
      while (el && el !== cellsRoot) {
        if (el.classList.contains('nb-cell')) {
          const cells = Array.from(cellsRoot.querySelectorAll('.nb-cell'));
          const idx = cells.indexOf(el);
          if (idx >= 0) {
            const cellId = State._notebook?.cells[idx]?.id;
            const lockInfo = cellId ? State._cellLockedByPeer[cellId] : null;
            if (lockInfo && !lockInfo.releasedAt) {
              e.preventDefault();
              e.stopPropagation();
              // 兜底：个别浏览器不支持取消 focus 时，强制把焦点移开
              if (el.querySelector(':focus-within') || document.activeElement) {
                try { document.activeElement.blur(); } catch {}
              }
              return;
            }
          }
          break;
        }
        el = el.parentElement;
      }
    }, true); // capture phase to catch focus before it reaches the target
  };
}

async function nbRunCell(idx, withFlow = false) {
  const nb = State._notebook;
  const cell = nb.cells[idx];
  // V5.0（P1-2）：先判空/类型再赋值——原实现先 `cell.figure = null` 后判空，
  // idx 越界（协作远端删格/清空后遗留的运行按钮）时抛 TypeError，且 markdown
  // 单元格也会被执行置空 figure。
  if (!cell || cell.type !== 'code') return;
  if (cell._running) return toast('该代码块正在运行，请稍候…', 'warn');
  cell.figure = null; // Clear stale figure from previous run
  // 从 CodeMirror 或降级 textarea 同步最新代码
  if (window.CodeMirrorNB) {
    cell.source = window.CodeMirrorNB.getValue(String(idx));
  } else {
    const fb = document.querySelector(`.nb-source-fallback[data-idx="${idx}"]`);
    if (fb) cell.source = fb.value;
  }
  if (!cell.source.trim()) return toast('代码不能为空', 'warn');
  // 更新 UI 为运行中
  const root = $('#nb-cells');
  const cellEl = root.querySelectorAll('.nb-cell')[idx];
  cell._running = true;
  const nbFlowBtn = root.querySelector(`.nb-flow-btn[data-flow-idx="${idx}"]`);
  const nbRunBtn = root.querySelector(`.nb-run-btn[data-idx="${idx}"]`);
  if (nbFlowBtn) nbFlowBtn.disabled = true;
  if (nbRunBtn) nbRunBtn.disabled = true;
  const restoreNbButtons = () => {
    cell._running = false;
    if (nbFlowBtn && nbFlowBtn.isConnected) nbFlowBtn.disabled = false;
    if (nbRunBtn && nbRunBtn.isConnected) nbRunBtn.disabled = false;
  };
  let targetPre = cellEl?.querySelector('.nb-output');
  if (!targetPre) {
    targetPre = document.createElement('pre');
    targetPre.className = 'nb-output';
    targetPre.style.cssText = 'margin:0;padding:10px 12px;background:#0d1117;color:#98c379;font-family:Consolas,\"Courier New\",monospace;font-size:12px;line-height:1.5;max-height:180px;overflow:auto;white-space:pre-wrap;tab-size:4;-moz-tab-size:4;border-top:1px solid #21262d;';
    cellEl?.appendChild(targetPre);
  }
  targetPre.textContent = '运行中…';
  targetPre.style.display = '';
  targetPre.style.color = '#c9d1d9';
  const startTime = Date.now();
  // 终审修复（P2-5）：单 cell 运行只更新该 cell 的输出节点——原实现每次运行
  // 成功/失败后调用 nbRenderCells() 全量重建所有 CodeMirror 实例（滚动位置
  // 丢失、编辑器焦点与光标重置，大 notebook 明显卡顿）。改为就地更新输出
  // pre 与 figure 节点（样式与 nbRenderCells 内保持一致）；nbRunAll 仍全量刷新。
  const updateCellOutput = (cellObj, out, figure) => {
    const curIdx = nb.cells.indexOf(cellObj);
    if (curIdx < 0) return;  // cell 已被删除/清空，放弃局部更新
    const el = root.querySelectorAll('.nb-cell')[curIdx];
    if (!el) return;
    // 移除旧的输出与 figure 节点（含"运行中…"占位）
    el.querySelectorAll('.nb-output').forEach(p => p.remove());
    el.querySelectorAll('img[alt="matplotlib figure"]').forEach(img => { const d = img.closest('div'); if (d) d.remove(); });
    if (out) {
      const isErr = out.includes('⚠') || out.includes('Error') || out.includes('Traceback');
      const pre = document.createElement('pre');
      pre.className = 'nb-output';
      pre.style.cssText = `margin:0;padding:10px 12px;background:#0d1117;color:${isErr ? '#e06c75' : '#98c379'};font-family:Consolas,"Courier New",monospace;font-size:12px;line-height:1.5;max-height:180px;overflow:auto;white-space:pre-wrap;tab-size:4;-moz-tab-size:4;border-top:1px solid #21262d;`;
      pre.textContent = out;
      el.appendChild(pre);
    }
    if (figure) {
      const fig = document.createElement('div');
      fig.style.cssText = 'border-top:1px solid #21262d;padding:8px;background:#fafafa;text-align:center;';
      const img = document.createElement('img');
      img.src = figure;
      img.alt = 'matplotlib figure';
      img.style.cssText = 'max-width:100%;max-height:300px;border-radius:4px;';
      fig.appendChild(img);
      el.appendChild(fig);
    }
  };
  let timeoutMs = 25000;  // 兜底（start 请求失败/未返回时）与旧行为一致的 20s + 5s 缓冲
  try {
    // 终审修复（P2-6）：abort 时限与后端对齐——start 响应携带 timeout_seconds
    //（后端实际执行超时秒数），前端加 5 秒缓冲后作为 abort 时限，避免前端先于
    // 后端中止（"前端已超时、后端仍在计费运行"）
    const startRes = await api('/student/notebook/start', { method: 'POST', body: JSON.stringify({ session_id: nb.sessionId }) });
    timeoutMs = ((startRes && startRes.timeout_seconds) || 20) * 1000 + 5000;
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    const nbPayload = { session_id: nb.sessionId, code: cell.source, stdin: cell.stdin || '' };
    if (withFlow) nbPayload.flowchart = true;
    const r = await api('/student/notebook/run', { method: 'POST', body: JSON.stringify(nbPayload), signal: ctrl.signal });
    clearTimeout(timer);
    // Verify cell still exists after async operations
    const currentCell = nb.cells.find(c => c.id === cell.id);
    if (!currentCell) return;
    const elapsed = ((Date.now() - startTime) / 1000).toFixed(1);
    const out = (r.stdout||'') + (r.stderr ? '\n' + r.stderr : '');
    currentCell.output = (out || '（无输出）') + `\n\n[耗时 ${elapsed}s]`;
    if (r.figure) currentCell.figure = r.figure;
    updateCellOutput(currentCell, currentCell.output, currentCell.figure);
    if (withFlow && r.flowchart) {
      if (r.flowchart.ok) {
        openFlowchartModalData({
          code: currentCell.source,
          flowchart: r.flowchart,
          trace: r.trace || [],
          trace_truncated: !!r.trace_truncated,
          stdout: r.stdout || '',
          stderr: r.stderr || '',
          returncode: r.returncode
        }, `Notebook · 第 ${idx + 1} 个代码块`);
      } else {
        const blocked = _aiFlowBlockReason(currentCell.source, r.flowchart.error || '', r.stderr || '');
        if (blocked) {
          toast(blocked, 'warn');
        } else {
          toast('自动流程图未生成，正在尝试 AI 辅助绘制…', 'info');
          aiAssistFlowchart({
            code: currentCell.source,
            error: r.flowchart.error || '',
            title: `Notebook · 第 ${idx + 1} 个代码块`,
            stdout: r.stdout || '',
            stderr: r.stderr || '',
            returncode: r.returncode
          });
        }
      }
    }
  } catch (e) {
    const currentCell = nb.cells.find(c => c.id === cell.id);
    const elapsed = ((Date.now() - startTime) / 1000).toFixed(1);
    if (e.name === 'AbortError') {
      if (currentCell) currentCell.output = `⏱ 执行超时（超过 ${Math.round(timeoutMs / 1000)} 秒）\n[耗时 ${elapsed}s]`;
    } else {
      if (currentCell) currentCell.output = `⚠ ${e.message || '执行失败'}\n[耗时 ${elapsed}s]`;
    }
    if (currentCell) updateCellOutput(currentCell, currentCell.output, null);
  } finally {
    restoreNbButtons();
  }
}

let _nbAllRunning = false;
async function nbRunAll() {
  if (_nbAllRunning) return toast('正在运行全部单元格，请稍候…', 'warn');
  _nbAllRunning = true;
  try {
    return await _nbRunAllImpl();
  } finally {
    _nbAllRunning = false;
  }
}

async function _nbRunAllImpl() {
  const nb = State._notebook;
  // 从 CodeMirror 或降级 textarea 同步所有代码
  for (let i = 0; i < nb.cells.length; i++) {
    if (nb.cells[i].type !== 'code') continue;
    if (window.CodeMirrorNB) {
      nb.cells[i].source = window.CodeMirrorNB.getValue(String(i));
    } else {
      const fb = document.querySelector(`.nb-source-fallback[data-idx="${i}"]`);
      if (fb) nb.cells[i].source = fb.value;
    }
  }
  const selectedIndices = [];
  for (let i = 0; i < nb.cells.length; i++) {
    if (nb.cells[i].type === 'code' && nb.cells[i].selected && nb.cells[i].source.trim()) {
      selectedIndices.push(i);
    }
  }
  if (selectedIndices.length === 0) return toast('请先勾选并输入代码', 'warn');
  try {
    // 终审修复（P2-6）：与 nbRunCell 一致——abort 时限按 start 响应的
    // timeout_seconds + 5 秒缓冲计算，避免前端先于后端中止
    const startRes = await api('/student/notebook/start', { method: 'POST', body: JSON.stringify({ session_id: nb.sessionId }) });
    var timeoutMs = ((startRes && startRes.timeout_seconds) || 20) * 1000 + 5000;
  } catch (e) { toast('内核启动失败，已停止运行全部单元格', 'error'); return; }
  for (let i = 0; i < nb.cells.length; i++) {
    if (!selectedIndices.includes(i)) { nb.cells[i].output = ''; continue; }
    const startTime = Date.now();
    try {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), timeoutMs);
      const r = await api('/student/notebook/run', { method: 'POST', body: JSON.stringify({ session_id: nb.sessionId, code: nb.cells[i].source, stdin: nb.cells[i].stdin || '' }), signal: ctrl.signal });
      clearTimeout(timer);
      // Verify cell still exists after async operations
      if (i >= nb.cells.length || !nb.cells[i]) { nbRenderCells(); return; }
      const elapsed = ((Date.now() - startTime) / 1000).toFixed(1);
      nb.cells[i].output = ((r.stdout||'') + (r.stderr ? '\n' + r.stderr : '') || '（无输出）') + `\n\n[耗时 ${elapsed}s]`;
    } catch (e) {
      const elapsed = ((Date.now() - startTime) / 1000).toFixed(1);
      if (e.name === 'AbortError') {
        nb.cells[i].output = `⏱ 执行超时（超过 ${Math.round(timeoutMs / 1000)} 秒）\n[耗时 ${elapsed}s]`;
      } else {
        nb.cells[i].output = `⚠ ${e.message || '执行失败'}\n[耗时 ${elapsed}s]`;
      }
    }
  }
  nbRenderCells();
}

function renderVideoPane() {
  const main = $('#student-main');
  const model = State.currentModel;
  if (!model) { main.innerHTML = '<p style="color:#6b7280;text-align:center;padding-top:40px;">请先在左侧选择一个视频模型</p>'; return; }
  const vfmt = model.api_format || 'openai';
  const isLegacyVideo = ['openai', 'agnes_video', ''].includes(vfmt);
  const vNames = { agnes_video_25: 'Agnes Video 2.5', openai_video: 'OpenAI Sora 2', kling: '可灵 Kling', seedance: '火山方舟 Seedance', wan_video: '通义万相 Wan', minimax_video: 'MiniMax 海螺 Hailuo', minimax_video_v2: 'MiniMax H3（视频 V2）', veo: 'Google Veo' };
  const durOpts = { agnes_video_25: [4, 5, 6, 8, 10, 12], minimax_video_v2: [4, 5, 6, 8, 10, 15], openai_video: [4, 8, 12], kling: [5, 10], seedance: [5, 10], wan_video: [5, 10], minimax_video: [6, 10], veo: [4, 6, 8] }[vfmt] || [5];
  const paramsHtml = isLegacyVideo ? `
      <div style="display:flex; gap:12px;">
        <div class="form-group" style="flex:1;"><label>分辨率</label><select id="vid-resolution">
          <option value="1152x768">1152×768（横版 3:2）</option>
          <option value="768x1152">768×1152（竖版 2:3）</option>
          <option value="1024x1024">1024×1024（正方形）</option>
        </select></div>
        <div class="form-group" style="flex:1;"><label>时长</label><select id="vid-duration">
          <option value="81">约 3 秒</option>
          <option value="121" selected>约 5 秒</option>
          <option value="241">约 10 秒</option>
          <option value="441">约 18 秒</option>
        </select></div>
      </div>
      <div style="display:flex; gap:12px;">
        <div class="form-group" style="flex:1;"><label>帧率</label><select id="vid-fps">
          <option value="24" selected>24 FPS</option>
          <option value="30">30 FPS</option>
        </select></div>
        <div class="form-group" style="flex:1;"><label>参考图片 URL（可选）</label><input id="vid-image-url" placeholder="https://example.com/image.png" /></div>
      </div>` : `
      <div style="font-size:12px;color:#6b7280;margin-bottom:6px;">协议：${escapeHtml(vNames[vfmt] || vfmt)}</div>
      <div style="display:flex; gap:12px;">
        <div class="form-group" style="flex:1;"><label>画面比例</label><select id="vid-aspect">
          <option value="16:9">16:9 横屏</option>
          <option value="9:16">9:16 竖屏</option>
          ${['openai_video', 'veo'].includes(vfmt) ? '' : '<option value="1:1">1:1 方形</option>'}
        </select></div>
        <div class="form-group" style="flex:1;"><label>清晰度</label><select id="vid-res">
          <option value="720p" selected>720p</option>
          <option value="1080p">1080p</option>
          ${['agnes_video_25', 'minimax_video_v2'].includes(vfmt) ? '<option value="2k">2K 超清</option>' : ''}
        </select></div>
        <div class="form-group" style="flex:1;"><label>时长</label><select id="vid-dur">
          ${durOpts.map((d, i) => `<option value="${d}" ${i === 0 ? 'selected' : ''}>${d} 秒</option>`).join('')}
        </select></div>
      </div>
      <div class="form-group"><label>反向提示词（可选）</label><input id="vid-neg" placeholder="不希望出现的内容" /></div>
      <div class="form-group"><label>首帧参考图片 URL（可选，图生视频）</label><input id="vid-image-url" placeholder="https://example.com/image.png" /></div>`;
  main.innerHTML = `
    <div class="video-gen-wrap" style="max-width:640px;margin:0 auto;">
      <div class="form-group"><label>视频描述（Prompt）</label><textarea id="vid-prompt" rows="3" placeholder="描述你想生成的视频，例如：A cat walking on the beach at sunset"></textarea></div>
      ${paramsHtml}
      <button class="btn btn-primary btn-block" id="vid-gen-btn">🎬 生成视频</button>
      <div style="font-size:11px;color:#9ca3af;margin-top:8px;text-align:center;">⚠️ 视频仅限当前页面实时播放/下载，切换页面或刷新后不可再获取，请及时下载保存</div>
      <div id="vid-result"></div>
    </div>`;

  $('#vid-gen-btn').onclick = generateVideo;

  // 恢复「进行中的任务」轮询（仅当前会话有效）
  if (State.pendingVideo && (State.pendingVideo.videoId || State.pendingVideo.taskId)) {
    const t = State.pendingVideo;
    const elapsed = Date.now() - (t.startedAt || 0);
    if (elapsed < 720000) {
      toast('检测到进行中的视频任务，已自动恢复轮询…', 'info');
      pollVideoTask(t, $('#vid-gen-btn'));
    } else {
      setPendingVideo(null);
    }
  }
}

async function generateVideo() {
  const prompt = $('#vid-prompt').value.trim();
  if (!prompt) return toast('请输入视频描述', 'warn');
  const model = State.currentModel;
  const btn = $('#vid-gen-btn');
  btn.disabled = true; btn.textContent = '提交任务中…';

  const isLegacyVideo = !$('#vid-aspect');
  const resolution = isLegacyVideo ? $('#vid-resolution').value.split('x') : ['', ''];
  const numFrames = isLegacyVideo ? parseInt($('#vid-duration').value) : 0;
  const frameRate = isLegacyVideo ? parseInt($('#vid-fps').value) : 0;
  const imageUrl = $('#vid-image-url')?.value?.trim() || '';

  try {
    // 构建请求体（新协议发统一参数，由后端适配器翻译）
    const reqBody = isLegacyVideo ? {
      model: model.model_id,
      prompt,
      width: parseInt(resolution[0]),
      height: parseInt(resolution[1]),
      num_frames: numFrames,
      frame_rate: frameRate,
    } : {
      model: model.model_id,
      prompt,
      aspect_ratio: $('#vid-aspect').value,
      resolution: $('#vid-res').value,
      duration: parseInt($('#vid-dur').value),
    };
    const vneg = $('#vid-neg')?.value?.trim();
    if (vneg) reqBody.negative_prompt = vneg;
    if (imageUrl) reqBody.image = imageUrl;

    // 第一步：创建视频任务
    const resp = await fetch('/v1/videos/generations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${State.apiKey}` },
      body: JSON.stringify(reqBody),
    });
    if (!resp.ok) { const e = await resp.json().catch(() => ({})); throw new Error(e.error || e.detail || `HTTP ${resp.status}`); }
    const taskData = await resp.json();

    const videoId = taskData.video_id || '';
    const taskId = taskData.task_id || taskData.id || '';
    if (!videoId && !taskId) throw new Error('上游未返回任务 ID');

    // 记录「进行中的任务」（仅会话级别）：离开当前页面再切回可自动恢复轮询
    // （终审修复 P2-2：刷新后内存态丢失，任务不可恢复——上游仍会继续生成
    // 并计费，请等待完成或及时下载）。
    setPendingVideo({
      videoId, taskId, modelId: model.model_id,
      prompt, resolution: `${resolution[0]}x${resolution[1]}`,
      numFrames, frameRate, startedAt: Date.now(),
    });

    // 第二步：轮询等待结果（复用可恢复的轮询函数）
    await pollVideoTask(State.pendingVideo, btn);
  } catch (e) { toast(e.message || '生成失败', 'error'); }
  finally { btn.disabled = false; btn.textContent = '🎬 生成视频'; }
}

// 轮询单个视频任务直到完成/失败/超时；可用于首次生成，也可用于返回页面后恢复。
// task: { videoId, taskId, modelId, prompt, resolution, numFrames, frameRate }
async function pollVideoTask(task, btn) {
  if (!task) return;
  const { videoId, taskId, modelId } = task;
  if (btn) { btn.disabled = true; btn.textContent = '生成中… 0%'; }
  const resultEl = $('#vid-result');
  if (resultEl) resultEl.innerHTML = '<div style="text-align:center;padding:20px;color:#6b7280;"><div class="spinner" style="margin:0 auto 12px;width:32px;height:32px;border:3px solid #e5e7eb;border-top-color:#4f46e5;border-radius:50%;animation:spin 1s linear infinite;"></div>视频生成中，请耐心等待…<div id="vid-progress" style="margin-top:8px;font-size:13px;">0%</div></div>';

  let attempts = 0;
  const maxAttempts = 120; // 最多轮询 120 次（约 10 分钟）
  const pollInterval = 5000; // 5 秒轮询一次

  try {
    while (attempts < maxAttempts) {
      // 终审修复（F7）：用户切走 video 模式后立即终止轮询——原实现最长
      // 空转 120×5s≈10 分钟（DOM 存在性检查不报错但浪费请求）；任务已由
      // setPendingVideo 记录，切回 video 模式时自动恢复轮询
      if (State.currentMode !== 'video') return;
      await new Promise(r => setTimeout(r, pollInterval));
      attempts++;

      const params = new URLSearchParams({ model_id: modelId });
      if (videoId) params.set('video_id', videoId);
      else params.set('task_id', taskId);

      const pollResp = await fetch(`/v1/videos/result?${params}`, {
        headers: { 'Authorization': `Bearer ${State.apiKey}` },
      });
      if (!pollResp.ok) { const e = await pollResp.json().catch(() => ({})); throw new Error(e.error || `轮询失败 HTTP ${pollResp.status}`); }
      const pollData = await pollResp.json();

      const status = pollData.status || '';
      const progress = pollData.progress || 0;
      if (btn) btn.textContent = `生成中… ${progress}%`;
      const progEl = $('#vid-progress');
      if (progEl) progEl.textContent = `${progress}%`;

      if (status === 'completed') {
        // 提取视频 URL：兼容多种上游返回格式
        let videoUrl = pollData.video_url || pollData.url
                    || (pollData.data && (pollData.data.video_url || pollData.data.url))
                    || pollData.remixed_from_video_id || '';
        if (!videoUrl) throw new Error('视频生成完成但未返回 URL');

        // 提取工作区持久化路径（后端已完成代理下载并保存）
        const workspacePath = pollData.workspace_path
                    || (pollData.data && pollData.data.workspace_path)
                    || '';

        // 通过 fetch + Blob URL 播放/下载，避免 API Key 暴露在 URL 中
        // V5.1：Sora/Veo 成品需上游鉴权，后端返回平台内地址 /v1/videos/content，直接拉取
        const videoFetchUrl = videoUrl.startsWith('/v1/') ? videoUrl : `/v1/download?url=${encodeURIComponent(videoUrl)}`;
        let videoBlobUrl = '';
        try {
          const dlResp = await fetch(videoFetchUrl, {
            headers: { Authorization: `Bearer ${State.apiKey}` }
          });
          if (dlResp.ok) {
            const dlBlob = await dlResp.blob();
            videoBlobUrl = URL.createObjectURL(dlBlob);
          }
        } catch (e) { /* 回退到直接 URL（某些场景下可能失败） */ }
        // 修复 L2：代理失败时回退到原始 URL（原实现失败分支不赋值，
        // video src 为空串 → 播放器全黑）
        if (!videoBlobUrl && videoUrl && /^https?:\/\//i.test(videoUrl)) {
          videoBlobUrl = videoUrl;
        }

        if (resultEl) resultEl.innerHTML = `
          <div style="display:flex;align-items:center;justify-content:space-between;margin-top:16px;"><h4 style="margin:0;">生成结果</h4><button class="btn btn-sm btn-secondary" id="vid-clear-result" style="font-size:11px;">✕ 清除</button></div>
          <div style="border-radius:8px;overflow:hidden;background:var(--card-bg);max-width:640px;position:relative;">
            <video controls autoplay style="width:100%;display:block;" src="${escapeHtml(videoBlobUrl)}"></video>
            <button id="vid-dl-btn" title="下载视频" style="position:absolute;top:8px;right:8px;background:rgba(0,0,0,.55);color:#fff;border:none;border-radius:6px;padding:6px 12px;font-size:13px;cursor:pointer;opacity:0;transition:opacity .2s;">⬇ 下载视频</button>
          </div>`;
        // 清除结果按钮
        const vidClearBtn = $('#vid-clear-result');
        if (vidClearBtn) vidClearBtn.onclick = () => {
          resultEl.querySelector('video')?.pause(); resultEl.innerHTML = '';
          // 审查 P2：释放 blob URL（原实现从不回收，长会话累积内存）
          if (videoBlobUrl && videoBlobUrl.startsWith('blob:')) URL.revokeObjectURL(videoBlobUrl);
        };
        const vidDlBtn = $('#vid-dl-btn');
        if (vidDlBtn) {
          vidDlBtn.parentElement.addEventListener('mouseenter', () => vidDlBtn.style.opacity = '1');
          vidDlBtn.parentElement.addEventListener('mouseleave', () => vidDlBtn.style.opacity = '0');
          vidDlBtn.onclick = async (e) => {
            e.stopPropagation();
            try {
              vidDlBtn.textContent = '下载中…'; vidDlBtn.disabled = true;
              // 通过后端代理下载，避免跨域问题
              const resp = await fetch(videoFetchUrl, { headers: { Authorization: `Bearer ${State.apiKey}` } });
              if (!resp.ok) throw new Error('下载失败');
              const blob = await resp.blob();
              const blobUrl = URL.createObjectURL(blob);
              const a = document.createElement('a');
              a.href = blobUrl;
              a.download = `video_${Date.now()}.mp4`;
              document.body.appendChild(a);
              a.click();
              setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(blobUrl); }, 100);
            } catch { toast('下载失败，请右键视频另存为', 'error'); }
            finally { vidDlBtn.textContent = '⬇ 下载视频'; vidDlBtn.disabled = false; }
          };
        }

        // 视频仅实时播放/下载，不保存历史
        setPendingVideo(null);
        toast('视频生成完成');
        break;
      } else if (status === 'failed') {
        setPendingVideo(null);
        throw new Error(pollData.error?.message || pollData.error || '视频生成失败');
      }
    }

    if (attempts >= maxAttempts) { setPendingVideo(null); throw new Error('视频生成超时（已轮询 ' + maxAttempts + ' 次），请重试'); }
  } catch (e) { toast(e.message || '生成失败', 'error'); }
  finally { if (btn) { btn.disabled = false; btn.textContent = '🎬 生成视频'; } }
}

function renderImagePane() {
  const main = $('#student-main');
  const model = State.currentModel;
  if (!model) { main.innerHTML = '<p style="color:#6b7280;text-align:center;padding-top:40px;">请先在左侧选择一个图片模型</p>'; return; }
  const isAgnes = model.api_format === 'agnes_image' || (model.model_id || '').toLowerCase().includes('agnes');
  // V5.3 迭代：图生图/编辑模型（model_id 含 edit）需要参考图片输入
  const isEditModel = /edit/i.test(model.model_id || '');
  const fmt = model.api_format || 'openai';
  const extraAspects = isAgnes || ['seedream', 'qwen_image', 'gemini_image', 'chat_image'].includes(fmt);
  const fmtHint = { seedream: '火山方舟 Seedream', qwen_image: '通义万相 / Qwen-Image（服务端排队生成，约 10~60 秒）', gemini_image: 'Gemini 原生（Nano Banana 2 / Nano Banana Pro）', chat_image: '对话式出图（Nano Banana 等）', grok_image: 'xAI Grok Image（尺寸由模型决定，忽略所选尺寸）' }[fmt] || '';
  // V5.1：常用尺寸按比例分组；各协议由后端归一化（DALL·E 3 / gpt-image 按比例映射
  // 到官方支持尺寸，Seedream 按最大边归 1K/2K/4K，通义万相按比例取官方档位，Gemini 取比例）
  const sizeGroups = extraAspects ? [
    ['1:1 方形', ['512x512', '768x768', '1024x1024', '1440x1440', '2048x2048']],
    ['16:9 横屏', ['1024x576', '1280x720', '1792x1024', '1920x1080', '2560x1440']],
    ['9:16 竖屏', ['576x1024', '720x1280', '1024x1792', '1080x1920', '1440x2560']],
    ['4:3 / 3:4', ['1024x768', '768x1024', '1440x1080', '1080x1440', '2048x1536', '1536x2048']],
    ['3:2 / 2:3', ['1216x832', '832x1216', '1536x1024', '1024x1536', '1920x1280', '1280x1920']],
  ] : [
    ['常用', ['1024x1024', '1792x1024', '1024x1792', '512x512', '768x768', '1280x720', '720x1280', '1920x1080', '1080x1920']],
  ];
  main.innerHTML = `
    <div class="image-gen-wrap">
      <div class="image-gen-left">
        ${fmtHint ? `<div style="font-size:12px;color:#6b7280;margin-bottom:6px;">协议：${escapeHtml(fmtHint)}</div>` : ''}
        <div class="form-group"><label>图片描述（Prompt）</label><textarea id="img-prompt" rows="3" placeholder="描述你想生成的图片，例如：A colorful sunset over the mountains"></textarea></div>
        <div class="form-group"><label>参考图片（可选，图生图/编辑必填）</label>
          <div style="display:flex;gap:8px;align-items:center;">
            <input id="img-ref-url" placeholder="图片 URL（外网可访问的 http(s) 链接）" style="flex:1;" />
            <button type="button" class="btn btn-sm btn-secondary" id="img-ref-disk" style="white-space:nowrap;">📂 网盘选择</button>
            <button type="button" class="btn btn-sm btn-secondary" id="img-ref-local" style="white-space:nowrap;">📁 本地上传</button>
            <input type="file" id="img-ref-file" accept="image/*" style="display:none;" />
          </div>
          <div id="img-ref-picked" style="font-size:11px;color:#2563eb;margin-top:4px;display:none;"></div>
          <div style="font-size:11px;color:#9ca3af;margin-top:4px;">网盘选择/本地上传由服务器读取图片（支持 OpenAI 兼容、聚合器、Gemini、chat 出图、Grok）；通义万相/豆包图生图仅接受公网图片 URL，请用「复制公开链接」并确认部署有公网域名。</div>
        </div>
        ${fmt === 'qwen_image' ? '<div class="form-group"><label>反向提示词（可选）</label><input id="img-neg" placeholder="不希望出现的内容，例如：模糊, 低质量" /></div>' : ''}
        <div style="display:flex; gap:12px;">
          <div class="form-group" style="flex:1;"><label>尺寸</label><select id="img-size">
            ${sizeGroups.map(([g, sizes]) => `<optgroup label="${escapeHtml(g)}">${sizes.map(s => `<option value="${s}" ${s === '1024x1024' ? 'selected' : ''}>${s.replace('x', ' × ')}</option>`).join('')}</optgroup>`).join('')}
          </select></div>
          ${!isAgnes ? `<div class="form-group" style="flex:1;"><label>数量</label><select id="img-n">
            <option value="1">1 张</option>
            <option value="2">2 张</option>
            <option value="3">3 张</option>
            <option value="4">4 张</option>
          </select></div>` : ''}
        </div>
        ${isAgnes ? `<div style="display:flex; gap:12px;">
          <div class="form-group" style="flex:1;"><label>输出格式</label><select id="img-output-fmt">
            <option value="url">URL 链接</option>
            <option value="b64_json">Base64 数据</option>
          </select></div>
        </div>` : ''}
        <button class="btn btn-primary btn-block" id="img-gen-btn">🎨 生成图片</button>
        <div id="img-result"></div>
      </div>
      <div class="image-gen-right">
        <h4 style="margin:0 0 12px;">🖼️ 历史记录</h4>
        <div class="gen-cleanup-notice" style="font-size:11px;color:#f59e0b;background:#fffbeb;border:1px solid #fde68a;border-radius:6px;padding:8px 10px;margin-bottom:10px;line-height:1.5;">⏳ 生成文件 <strong>2 小时</strong> 后自动清理（每类最多保留 5 个，超出提前删除最旧文件）。<br>💡 想长期保留？请在<a href=\"javascript:;\" onclick=\"(function(){document.querySelector('.sidebar .nav-item[data-tab=files]')?.click()})()\" style=\"color:#d97706;font-weight:600;\">「我的网盘」</a>中新建目录，将 <code style=\"background:#fef3c7;padding:1px 4px;border-radius:3px;\">generated_images/</code> 中的文件移动过去。</div>
        <div id="img-history"></div>
      </div>
    </div>`;

  $('#img-gen-btn').onclick = generateImage;
  // V5.3 迭代：从网盘选择参考图——列网盘图片文件，选中后走 image_fp（服务器本地读取）
  State._imgRefFp = '';
  const _refPicked = $('#img-ref-picked');
  $('#img-ref-disk')?.addEventListener('click', async () => {
    try {
      const tree = await api('/student/workspace/tree');
      const files = [];
      const walk = (nodes, prefix) => {
        for (const n of nodes || []) {
          const p = prefix ? `${prefix}/${n.name}` : n.name;
          if (n.type === 'dir') walk(n.children || [], p);
          else if (['png','jpg','jpeg','webp','gif','bmp'].includes((n.name.split('.').pop() || '').toLowerCase())) {
            files.push({ name: p, size: n.size });
          }
        }
      };
      walk(tree.files || [], '');
      if (!files.length) { toast('网盘中没有图片文件（支持 png/jpg/jpeg/webp/gif/bmp）', 'warn'); return; }
      modal('📂 选择参考图片', `
        <div style="max-height:320px;overflow:auto;">
          ${files.slice(0, 200).map((f, i) => `<div data-ref-pick="${i}" style="padding:7px 10px;border-bottom:1px solid #f3f4f6;cursor:pointer;font-size:13px;word-break:break-all;">${escapeHtml(f.name)} <span style="color:#9ca3af;font-size:11px;">${f.size ? (f.size / 1024 / 1024).toFixed(2) + ' MB' : ''}</span></div>`).join('')}
          ${files.length > 200 ? '<div style="padding:7px 10px;color:#9ca3af;font-size:12px;">仅显示前 200 个图片文件</div>' : ''}
        </div>`, null, { okText: '取消', hideCancel: false });
      document.querySelectorAll('[data-ref-pick]').forEach(el => {
        el.onclick = () => {
          State._imgRefFp = files[parseInt(el.dataset.refPick)].name;
          if (_refPicked) {
            _refPicked.style.display = '';
            _refPicked.textContent = `已选择网盘图片：${State._imgRefFp}`;
          }
          if ($('#img-ref-url')) $('#img-ref-url').value = '';
          if ($('#img-ref-file')) $('#img-ref-file').value = '';
          _closeModalRoot();
        };
      });
    } catch (e) { toast(e.message || '网盘读取失败', 'error'); }
  });
  $('#img-ref-local')?.addEventListener('click', () => $('#img-ref-file')?.click());
  $('#img-ref-file')?.addEventListener('change', () => {
    State._imgRefFp = '';
    const f = $('#img-ref-file')?.files?.[0];
    if (f && _refPicked) {
      _refPicked.style.display = '';
      _refPicked.textContent = `已选择本地图片：${f.name}（${(f.size / 1024 / 1024).toFixed(2)} MB）`;
    }
  });
  $('#img-ref-url')?.addEventListener('input', () => {
    if (($('#img-ref-url')?.value || '').trim()) { State._imgRefFp = ''; if (_refPicked) _refPicked.style.display = 'none'; }
  });
  renderImageHistory();
}

async function generateImage() {
  const prompt = $('#img-prompt').value.trim();
  if (!prompt) return toast('请输入图片描述', 'warn');
  const size = $('#img-size').value;
  const model = State.currentModel;
  const isAgnes = model.api_format === 'agnes_image' || (model.model_id || '').toLowerCase().includes('agnes');
  const btn = $('#img-gen-btn');
  btn.disabled = true; btn.textContent = '生成中…';

  try {
    // 构建请求体
    const reqBody = { model: model.model_id, prompt, size };
    // V5.3 迭代：参考图——URL 直接透传；本地文件上传到网盘拿路径（image_fp），
    // 由后端读取转 data URL（避免前端把大图转 base64 塞爆 2MB 请求体）
    const refUrl = ($('#img-ref-url')?.value || '').trim();
    const refFile = $('#img-ref-file')?.files?.[0];
    let uploadedFp = '';
    if (State._imgRefFp) reqBody.image_fp = State._imgRefFp;
    else if (refUrl) reqBody.image_url = refUrl;
    else if (refFile) {
      if (refFile.size > 10 * 1024 * 1024) throw new Error('参考图片超过 10MB 上限');
      const up = await uploadFile('/student/workspace/upload', refFile);
      if (!up || !up.path) throw new Error('参考图片上传失败');
      uploadedFp = up.path;
      reqBody.image_fp = up.path;
    }

    if (isAgnes) {
      // Agnes Image 格式：response_format 放在 extra_body 中
      const outputFmt = $('#img-output-fmt')?.value || 'url';
      reqBody.extra_body = { response_format: outputFmt };
    } else {
      // OpenAI 格式（各新协议由后端适配器翻译）
      reqBody.n = parseInt($('#img-n')?.value || '1');
      // 编辑模型不强制 response_format（ModelScope 等聚合器可能不接受该参数）
      if (!/edit/i.test(model.model_id || '')) reqBody.response_format = 'url';
      const neg = $('#img-neg')?.value?.trim();
      if (neg) reqBody.negative_prompt = neg;
    }

    const resp = await fetch('/v1/images/generations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${State.apiKey}` },
      body: JSON.stringify(reqBody),
    });
    if (!resp.ok) { const e = await resp.json().catch(() => ({})); throw new Error(e.error || e.detail || `HTTP ${resp.status}`); }
    const data = await resp.json();

    let html = '<div style="display:flex;align-items:center;justify-content:space-between;margin-top:16px;"><h4 style="margin:0;">生成结果</h4><button class="btn btn-sm btn-secondary" id="img-clear-result" style="font-size:11px;">✕ 清除</button></div><div style="display:grid; grid-template-columns:repeat(auto-fill,minmax(200px,1fr)); gap:12px;">';
    (data.data || []).forEach((img, i) => {
      const src = img.url || (img.b64_json ? `data:image/png;base64,${img.b64_json}` : '');
      html += src ? `<div style="border-radius:8px; overflow:hidden; background:var(--card-bg); position:relative;">
        <img src="${escapeHtml(src)}" style="width:100%; display:block;" alt="${escapeHtml(prompt)}" onerror="this.style.display='none'" />
        <button class="img-dl-btn" data-img-src="${escapeHtml(src)}" data-img-idx="${i}" title="下载图片" style="position:absolute;bottom:8px;right:8px;background:rgba(0,0,0,.55);color:#fff;border:none;border-radius:6px;padding:5px 10px;font-size:12px;cursor:pointer;opacity:0;transition:opacity .2s;">⬇ 下载</button>
      </div>` : '';
    });
    html += '</div>';
    const imgResult = $('#img-result');
    if (!imgResult) { toast('生成完成，但界面已变更，请刷新重试', 'warn'); btn.disabled = false; btn.textContent = '🎨 生成图片'; return; }
    imgResult.innerHTML = html;
    // 下载按钮交互
    imgResult.querySelectorAll('.img-dl-btn').forEach(btn => {
      btn.parentElement.addEventListener('mouseenter', () => btn.style.opacity = '1');
      btn.parentElement.addEventListener('mouseleave', () => btn.style.opacity = '0');
      btn.onclick = async (e) => {
        e.stopPropagation();
        const src = btn.dataset.imgSrc;
        try {
          // base64 数据直接下载
          if (src.startsWith('data:')) {
            const a = document.createElement('a');
            a.href = src;
            a.download = `image_${Date.now()}_${btn.dataset.imgIdx}.png`;
            document.body.appendChild(a);
            a.click();
            setTimeout(() => document.body.removeChild(a), 100);
          } else {
            // URL 模式：通过后端代理下载，避免跨域问题
            btn.textContent = '下载中…'; btn.disabled = true;
            const proxyUrl = `/v1/download?url=${encodeURIComponent(src)}`;
            const resp = await fetch(proxyUrl, { headers: { Authorization: `Bearer ${State.apiKey}` } });
            if (!resp.ok) throw new Error('下载失败');
            const blob = await resp.blob();
            const blobUrl = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = blobUrl;
            a.download = `image_${Date.now()}_${btn.dataset.imgIdx}.png`;
            document.body.appendChild(a);
            a.click();
            setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(blobUrl); }, 100);
          }
        } catch { toast('下载失败，请右键图片另存为', 'error'); }
        finally { btn.textContent = '⬇ 下载'; btn.disabled = false; }
      };
    });
    // 清除结果按钮
    const imgClearBtn = $('#img-clear-result');
    if (imgClearBtn) imgClearBtn.onclick = () => { imgResult.innerHTML = ''; };

    // 保存到历史并持久化（workspace_paths 用于长期可靠下载）
    // 注意：b64_json 体积极大，存入 localStorage 极易超配额导致静默失败，
    // 此处仅保留 url / workspace_path，b64 数据不再进入历史持久化。
    State.imageHistory = State.imageHistory || [];
    const wsp = (data.data || []).map(img => (img && img.workspace_path) || '').filter(Boolean);
    const slimData = { ...data, data: (data.data || []).map(img => ({ url: img.url || '', workspace_path: img.workspace_path || '' })) };
    State.imageHistory.unshift({ prompt, size, n: isAgnes ? 1 : parseInt($('#img-n')?.value || '1'), data: slimData, time: Date.now(), workspace_paths: wsp });
    if (State.imageHistory.length > 30) State.imageHistory.length = 30;
    saveImageHistory();
    renderImageHistory();
    toast('生成完成');
  } catch (e) { toast(e.message || '生成失败', 'error'); }
  finally {
    // V5.3 迭代：清理上传的临时参考图（成功/失败都删，不占网盘配额）
    if (uploadedFp) {
      try { await api('/student/workspace/delete', { method: 'DELETE', body: JSON.stringify({ path: uploadedFp }) }); } catch {}
    }
    btn.disabled = false; btn.textContent = '🎨 生成图片';
  }
}

function renderImageHistory() {
  State.imageHistory = State.imageHistory || [];
  const h = $('#img-history');
  if (!h) return;
  if (!State.imageHistory.length) { h.innerHTML = '<p style=\"color:#6b7280;\">暂无记录</p>'; return; }
  h.innerHTML = State.imageHistory.slice(0, 10).map((item, idx) => {
    const imgs = (item.data && item.data.data) || [];
    const thumbs = imgs.map(img => {
      const src = img.url || (img.b64_json ? `data:image/png;base64,${img.b64_json}` : '');
      return src ? `<img src=\"${escapeHtml(src)}\" style=\"width:48px;height:48px;object-fit:cover;border-radius:4px;\" />` : '';
    }).join('');
    // 终审修复（P1-3）：过期标记——生成时间超过 2 小时保留期的条目提示
    // "可能已被自动清理"（定时清扫每 30 分钟执行，过期后可能尚未删除，
    // 故不置灰下载按钮，失败时给出明确提示）
    const expired = Date.now() - (item.time || 0) > 2 * 3600 * 1000;
    return `
    <div class=\"img-history-item\" style=\"margin-bottom:8px; padding:8px; background:var(--card-bg); border-radius:6px;\" data-idx=\"${idx}\">
      <div style=\"font-size:12px; color:var(--muted); margin-bottom:4px;\">${item.time ? new Date(item.time).toLocaleString('zh-CN') : '-'}${expired ? ' <span style=\"color:#f59e0b;font-weight:600;\">⏰ 已过 2 小时保留期，可能已被自动清理</span>' : ''}</div>
      <div style=\"font-size:13px; word-break:break-all;\">${escapeHtml(String(item.prompt || '').slice(0, 60))}${String(item.prompt || '').length>60?'…':''}</div>
      <div style=\"margin-top:4px; margin-bottom:6px; display:flex; gap:4px; flex-wrap:wrap;\">${thumbs}</div>
      <div style=\"display:flex; gap:6px;\">
        <button class=\"btn btn-sm btn-secondary history-replay-btn\" data-idx=\"${idx}\">↩ 回填</button>
        <button class=\"btn btn-sm btn-primary history-dl-img-btn\" data-idx=\"${idx}\" ${!imgs.length ? 'disabled' : ''}>⬇ 下载图片</button>
        <button class=\"btn btn-sm btn-danger history-del-btn\" data-idx=\"${idx}\" style=\"background:#ef4444;color:#fff;border:none;border-radius:4px;padding:4px 10px;cursor:pointer;font-size:12px;\">🗑 删除</button>
      </div>
    </div>`;
  }).join('');
  // 回填按钮
  $$('.history-replay-btn', h).forEach(btn => btn.onclick = (e) => {
    e.stopPropagation();
    const item = State.imageHistory[parseInt(btn.dataset.idx)];
    if (!item) return;
    $('#img-prompt').value = item.prompt;
    // V5.1：旧记录的尺寸可能不在当前尺寸列表（按协议变化）——不在列表时
    // 动态补入该选项，避免 select 赋空值导致生成请求缺 size
    const sizeSel = $('#img-size');
    if (sizeSel && item.size) {
      if (![...sizeSel.options].some(o => o.value === item.size)) {
        if (/^\d{3,4}x\d{3,4}$/.test(item.size)) {
          sizeSel.appendChild(new Option(item.size.replace('x', ' × '), item.size));
        }
      }
      if ([...sizeSel.options].some(o => o.value === item.size)) sizeSel.value = item.size;
    }
    const nEl = $('#img-n'); if (nEl) nEl.value = item.n;
  });
  // 下载按钮：优先使用 workspace_path（服务端暂存，2 小时后自动清理——终审
  // 修复：原"永不过期"注释与自动清理行为矛盾），回退到 data 中的 base64/URL
  // （旧记录兼容）。
  $$('.history-dl-img-btn', h).forEach(btn => btn.onclick = async (e) => {
    e.stopPropagation();
    const item = State.imageHistory[parseInt(btn.dataset.idx)];
    if (!item) return;
    const wspList = item.workspace_paths || [];
    const imgs = (item.data && item.data.data) || [];
    const count = Math.max(wspList.length, imgs.length);
    for (let i = 0; i < count; i++) {
      const wsp = wspList[i];
      try {
        const filename = `image_${item.time || Date.now()}_${i}.png`;
        if (wsp) {
          // 工作区路径 → 可靠下载
          await downloadFromWorkspace(wsp, filename);
        } else {
          // 旧记录：回退到 base64 / URL
          const img = imgs[i];
          const src = img && (img.url || (img.b64_json ? `data:image/png;base64,${img.b64_json}` : ''));
          if (!src) continue;
          if (src.startsWith('data:')) {
            const a = document.createElement('a'); a.href = src; a.download = filename;
            document.body.appendChild(a); a.click();
            setTimeout(() => document.body.removeChild(a), 100);
          } else {
            await downloadViaProxy(src, filename);
          }
        }
      } catch { toast(`第${i+1}张图片下载失败（生成文件超过 2 小时保留期可能已被自动清理，请重新生成）`, 'error'); }
    }
  });
  // 删除按钮
  $$('.history-del-btn', h).forEach(btn => btn.onclick = (e) => {
    e.stopPropagation();
    const idx = parseInt(btn.dataset.idx);
    const item = State.imageHistory[idx];
    // 同步删除工作区中的实际文件
    if (item && item.workspace_paths && item.workspace_paths.length) {
      api('/student/workspace/cleanup-generated', {
        method: 'POST',
        body: JSON.stringify({ paths: item.workspace_paths }),
      }).catch(() => {});
    }
    State.imageHistory.splice(idx, 1);
    saveImageHistory();
    renderImageHistory();
  });
}

// ============= 音频生成界面 =============
// V6.0：音频模型能力分类（与后端 services/audio_adapters 的格式清单保持一致）
const AUDIO_ASR_FORMATS = ['openai_asr', 'minimax_asr', 'deepseek_asr',
  'tencent_asr', 'ali_asr', 'volc_asr', 'iflytek_asr'];
const AUDIO_TTS_FORMATS = ['openai_tts', 'minimax_tts', 'deepseek_tts',
  'tencent_tts', 'ali_tts', 'volc_tts', 'iflytek_tts'];

function renderAudioPane() {
  const main = $('#student-main');
  const model = State.currentModel;
  if (!model) { main.innerHTML = '<p style="color:#6b7280;text-align:center;padding-top:40px;">请先在左侧选择一个音频模型</p>'; return; }
  const fmt = (model.api_format || '').toLowerCase();
  if (AUDIO_ASR_FORMATS.includes(fmt)) { renderAsrPane(main, model); return; }
  if (AUDIO_TTS_FORMATS.includes(fmt)) { renderTtsPane(main, model); return; }
  // V5.3 审查修复（P2）：音频类型但协议不是音乐/ASR/TTS 时，不再回退渲染音乐表单
  // （否则学生看到可操作界面、提交必然失败）——提示联系老师修正协议
  if (fmt && fmt !== 'minimax_music') {
    main.innerHTML = `<p style="color:#6b7280;text-align:center;padding-top:40px;line-height:1.9;">
      该音频模型的协议格式「${escapeHtml(model.api_format)}」不是音乐 / 语音识别 / 语音合成协议，<br>
      请联系老师登录管理后台，在「模型管理」中把它的「API 协议格式」改为正确的音频协议。</p>`;
    return;
  }
  const isCover = (model.model_id || '').includes('cover');
  main.innerHTML = `
    <div class="image-gen-wrap">
      <div class="image-gen-left">
        ${!isCover ? `
        <div class="form-group"><label>音乐描述（Prompt）</label><textarea id="audio-prompt" rows="2" placeholder="描述音乐风格、情绪和场景，例如：流行音乐, 难过, 适合在下雨的晚上"></textarea></div>
        <div class="form-group"><label>歌词（Lyrics）</label><textarea id="audio-lyrics" rows="6" placeholder="使用换行分隔每行，支持结构标签：[Intro] [Verse] [Pre Chorus] [Chorus] [Bridge] [Outro] 等&#10;&#10;示例：&#10;[Verse]&#10;街灯微亮晚风轻抚&#10;影子拉长独自漫步&#10;[Chorus]&#10;推开木门香气弥漫&#10;熟悉的角落陌生人看"></textarea></div>
        <div style="display:flex; gap:12px;">
          <div class="form-group" style="flex:1;"><label>音频格式</label><select id="audio-format">
            <option value="mp3">MP3</option>
            <option value="wav">WAV</option>
          </select></div>
          <div class="form-group" style="flex:1;"><label>采样率</label><select id="audio-sample-rate">
            <option value="44100" selected>44100 Hz</option>
            <option value="32000">32000 Hz</option>
            <option value="24000">24000 Hz</option>
            <option value="16000">16000 Hz</option>
          </select></div>
          <div class="form-group" style="flex:1;"><label>比特率</label><select id="audio-bitrate">
            <option value="256000" selected>256 kbps</option>
            <option value="128000">128 kbps</option>
            <option value="64000">64 kbps</option>
            <option value="32000">32 kbps</option>
          </select></div>
        </div>
        <div style="display:flex; gap:12px; align-items:center;">
          <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer;"><input type="checkbox" id="audio-instrumental" /> 纯音乐（无人声）</label>
          <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer;"><input type="checkbox" id="audio-lyrics-optimizer" /> 自动生成歌词</label>
        </div>
        ` : `
        <div class="form-group"><label>翻唱风格描述（Prompt）</label><textarea id="audio-prompt" rows="2" placeholder="描述目标翻唱风格，例如：爵士风格, 慢节奏, 慵懒, 10-30个字符"></textarea></div>
        <div class="form-group"><label>参考音频 URL（必填）</label><input id="audio-ref-url" placeholder="支持外部链接或网盘文件。网盘文件：在「我的网盘」中打开音频文件，复制 raw_url 填入此处，例如 http://localhost:8000/student/workspace/raw?token=...&fp=music%2Fdemo.mp3（链接10分钟有效，请生成后立即使用）" /><div style="font-size:12px;color:#f59e0b;margin-top:4px;">💡 翻唱人声音色跟随参考音频：若需男声/女声翻唱，请选择对应性别的参考音频（Prompt 中的性别描述不保证生效）</div></div>
        <div class="form-group"><label>歌词（可选，不填则自动从参考音频提取）</label><textarea id="audio-lyrics" rows="4" placeholder="翻唱歌词，不填则使用原音频歌词"></textarea></div>
        <div style="display:flex; gap:12px;">
          <div class="form-group" style="flex:1;"><label>音频格式</label><select id="audio-format">
            <option value="mp3">MP3</option>
            <option value="wav">WAV</option>
          </select></div>
          <div class="form-group" style="flex:1;"><label>采样率</label><select id="audio-sample-rate">
            <option value="44100" selected>44100 Hz</option>
            <option value="32000">32000 Hz</option>
            <option value="24000">24000 Hz</option>
            <option value="16000">16000 Hz</option>
          </select></div>
          <div class="form-group" style="flex:1;"><label>比特率</label><select id="audio-bitrate">
            <option value="256000" selected>256 kbps</option>
            <option value="128000">128 kbps</option>
            <option value="64000">64 kbps</option>
            <option value="32000">32 kbps</option>
          </select></div>
        </div>
        `}
        <button class="btn btn-primary btn-block" id="audio-gen-btn">🎵 生成音乐</button>
        <div id="audio-result"></div>
      </div>
      <div class="image-gen-right">
        <h4 style="margin:0 0 12px;">🎶 历史记录</h4>
        <div class="gen-cleanup-notice" style="font-size:11px;color:#f59e0b;background:#fffbeb;border:1px solid #fde68a;border-radius:6px;padding:8px 10px;margin-bottom:10px;line-height:1.5;">⏳ 生成文件 <strong>2 小时</strong> 后自动清理（每类最多保留 5 个，超出提前删除最旧文件）。<br>💡 想长期保留？请在<a href=\"javascript:;\" onclick=\"(function(){document.querySelector('.sidebar .nav-item[data-tab=files]')?.click()})()\" style=\"color:#d97706;font-weight:600;\">「我的网盘」</a>中新建目录，将 <code style=\"background:#fef3c7;padding:1px 4px;border-radius:3px;\">generated_audio/</code> 中的文件移动过去。</div>
        <div id="audio-history"></div>
      </div>
    </div>`;

  $('#audio-gen-btn').onclick = generateMusic;
  renderAudioHistory();
}

// ── V5.3：语音识别（ASR）面板 ─────────────────────────────────────────────

function renderAsrPane(main, model) {
  const fmt = (model.api_format || '').toLowerCase();
  // V5.3 审查修复（P2）：语言选项按协议收敛——讯飞仅中/英；阿里/火山自动识别
  // （后端不消费 language，选择粤语/日语等会得到错误结果且无提示）
  let langField;
  if (fmt === 'ali_asr' || fmt === 'volc_asr' || fmt === 'deepseek_asr') {
    langField = '<div style="font-size:12px;color:#9ca3af;padding-top:8px;">该协议自动识别语言（无需选择）</div>';
  } else if (fmt === 'iflytek_asr') {
    langField = `<select id="asr-lang">
      <option value="zh" selected>中文</option>
      <option value="en">English</option>
    </select>`;
  } else {
    langField = `<select id="asr-lang">
      <option value="zh" selected>中文</option>
      <option value="en">English</option>
      <option value="yue">粤语</option>
      <option value="ja">日本語</option>
      <option value="ko">한국어</option>
    </select>`;
  }
  main.innerHTML = `
    <div class="image-gen-wrap">
      <div class="image-gen-left">
        <div style="font-size:12px;color:#6b7280;margin-bottom:6px;">协议：${escapeHtml(model.api_format || '')}（上传音频文件 → 识别为文字）</div>
        <div class="form-group"><label>音频文件（wav / mp3 / m4a / pcm 等，≤25MB）</label>
          <input type="file" id="asr-file" accept=".wav,.mp3,.m4a,.aac,.flac,.ogg,.opus,.pcm,.amr,.webm,.silk,.speex,audio/*" />
        </div>
        <div style="display:flex; gap:12px;">
          <div class="form-group" style="flex:1;"><label>语言</label>${langField}</div>
        </div>
        <button class="btn btn-primary btn-block" id="asr-go-btn">🎤 开始识别</button>
        <div id="asr-result"></div>
      </div>
      <div class="image-gen-right">
        <h4 style="margin:0 0 12px;">📝 说明</h4>
        <div style="font-size:12px;color:#6b7280;line-height:1.9;">
          · 讯飞一句话识别仅支持 16kHz 单声道 WAV/PCM；<br>
          · 腾讯云一句话识别约 60 秒内、≤5MB；<br>
          · MiniMax asr-1.0 支持 wav/mp3/m4a/aac/flac/opus/ogg，≤500 秒、≤50MB；<br>
          · DeepSeek 仅支持 16 位 PCM WAV 或 Ogg Opus，≤120 秒、≤8MB；<br>
          · 识别结果可用于直接复制到对话/作业中。
        </div>
      </div>
    </div>`;
  $('#asr-go-btn').onclick = transcribeAudio;
}

async function transcribeAudio() {
  const model = State.currentModel;
  if (!model) return toast('请先选择音频模型', 'warn');
  const startMid = model.model_id;
  const f = $('#asr-file')?.files?.[0];
  if (!f) return toast('请先选择要识别的音频文件', 'warn');
  if (f.size > 25 * 1024 * 1024) return toast('音频文件超过 25MB 上限', 'warn');
  const btn = $('#asr-go-btn');
  btn.disabled = true; btn.textContent = '识别中…';
  // V5.3 审查修复（P2）：300s 超时（后端上游超时同为 300s），避免挂起时按钮永久禁用
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 300000);
  try {
    const fd = new FormData();
    fd.append('file', f);
    fd.append('model', model.model_id);
    fd.append('language', $('#asr-lang')?.value || 'zh');
    const resp = await fetch('/v1/audio/transcriptions', {
      method: 'POST',
      headers: { 'Authorization': `Bearer ${State.apiKey}` },
      body: fd,
      signal: ctrl.signal,
    });
    if (!resp.ok) {
      const e = await resp.json().catch(() => ({}));
      throw new Error((e.error && (e.error.message || (typeof e.error === 'string' ? e.error : ''))) || e.detail || `HTTP ${resp.status}`);
    }
    const data = await resp.json();
    // V5.3 审查修复（P2）：模型切换竞态——结果返回时若已切换模型则丢弃，避免归属错误
    if (State.currentModel?.model_id !== startMid) { toast('模型已切换，本次识别结果已丢弃', 'warn'); return; }
    const text = (data && data.text) || '';
    const box = $('#asr-result');
    if (!box) { toast('识别完成，但界面已变更，请刷新重试', 'warn'); return; }
    box.innerHTML = `
      <div style="margin-top:16px;background:var(--card-bg);border-radius:8px;padding:12px;">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
          <b>识别结果</b>
          <button class="btn btn-sm btn-secondary" id="asr-copy" style="font-size:11px;">📋 复制</button>
        </div>
        <div style="white-space:pre-wrap;font-size:13px;color:var(--text);">${escapeHtml(text || '（未识别到内容）')}</div>
      </div>`;
    // V5.3 审查修复（P2）：复用 copy() 的 execCommand 回退——局域网 HTTP 非安全
    // 上下文中 navigator.clipboard 不可用，原实现会误报"已复制"
    $('#asr-copy')?.addEventListener('click', () => copy(text || ''));
    toast('识别完成');
  } catch (e) {
    toast(e.name === 'AbortError' ? '识别超时，请重试' : (e.message || '识别失败'), 'error');
  } finally { clearTimeout(timer); btn.disabled = false; btn.textContent = '🎤 开始识别'; }
}

// ── V5.3：语音合成（TTS）面板 ─────────────────────────────────────────────

function renderTtsPane(main, model) {
  const fmt = (model.api_format || '').toLowerCase();
  const voiceOptions = {
    minimax_tts: [['male-qn-qingse', '青涩青年音色（男声）'], ['female-shaonv', '少女音色（女声）'],
                  ['male-qn-jingying', '精英青年音色（男声）'], ['female-yujie', '御姐音色（女声）'],
                  ['presenter_male', '主持人（男声）'], ['presenter_female', '主持人（女声）']],
    deepseek_tts: [['stella', 'stella 海星（女声）'], ['tide', 'tide 暗潮（男声）']],
    tencent_tts: [['101001', '101001 智瑜（女声）'], ['101002', '101002 智聆（女声）'],
                  ['101003', '101003 智美（女声）'], ['101004', '101004 智云（男声）']],
    ali_tts: [['longxiaochun_v2', '龙小淳（女声）'], ['longwan_v2', '龙婉（女声）'],
              ['longcheng_v2', '龙橙（男声）']],
    volc_tts: [['BV700_streaming', 'BV700 灿灿（女声）'], ['BV001_streaming', 'BV001 通用女声'],
               ['BV002_streaming', 'BV002 通用男声']],
    iflytek_tts: [['xiaoyan', 'xiaoyan 小燕（女声）'], ['aisjiuxu', 'aisjiuxu 许久（男声）'],
                  ['xiaofeng', 'xiaofeng 小峰（男声）'], ['aisxping', 'aisxping 小萍（女声）']],
  }[fmt];
  const voiceField = voiceOptions
    ? `<select id="tts-voice">${voiceOptions.map(([v, l]) => `<option value="${v}">${l}</option>`).join('')}</select>`
    : `<input id="tts-voice" placeholder="音色名，如 alloy / nova / onyx（可留空用默认）" />`;
  // V5.3 审查修复（P2）：输出格式按协议收敛——腾讯按句分段拼接（WAV 拼接不是合法
  // 单文件）、阿里返回格式不可控，均只提供 MP3；火山/OpenAI 可提供 WAV。
  // V6.0：DeepSeek 仅支持 WAV/PCM，前端默认并只提供 WAV。
  const mp3Only = ['tencent_tts', 'ali_tts', 'iflytek_tts'].includes(fmt);
  const wavOnly = ['deepseek_tts'].includes(fmt);
  main.innerHTML = `
    <div class="image-gen-wrap">
      <div class="image-gen-left">
        <div style="font-size:12px;color:#6b7280;margin-bottom:6px;">协议：${escapeHtml(model.api_format || '')}（文字 → 语音）</div>
        <div class="form-group"><label>合成文本</label>
          <textarea id="tts-text" rows="6" placeholder="输入要合成的文字（≤5000 字符）"></textarea>
        </div>
        <div style="display:flex; gap:12px;">
          <div class="form-group" style="flex:1;"><label>音色</label>${voiceField}</div>
          <div class="form-group" style="flex:1;"><label>音频格式</label><select id="tts-format">
            ${wavOnly ? '<option value="wav" selected>WAV</option>'
              : `<option value="mp3" selected>MP3</option>${mp3Only ? '' : '<option value="wav">WAV</option>'}`}
          </select></div>
        </div>
        <button class="btn btn-primary btn-block" id="tts-go-btn">🔊 合成语音</button>
        <div id="tts-result"></div>
      </div>
      <div class="image-gen-right">
        <h4 style="margin:0 0 12px;">📝 说明</h4>
        <div style="font-size:12px;color:#6b7280;line-height:1.9;">
          · 合成结果同时保存到「我的网盘」的 <code>generated_audio/</code>（2 小时后自动清理）；<br>
          · 腾讯云平台单次合成按句分段处理，长文本自动拼接；<br>
          · 合成文本会经过内容过滤（与生图提示词同口径）。
        </div>
      </div>
    </div>`;
  $('#tts-go-btn').onclick = synthesizeSpeech;
}

async function synthesizeSpeech() {
  const model = State.currentModel;
  if (!model) return toast('请先选择音频模型', 'warn');
  const startMid = model.model_id;
  const text = ($('#tts-text')?.value || '').trim();
  if (!text) return toast('请输入要合成的文本', 'warn');
  if (text.length > 5000) return toast('合成文本过长（≤5000 字符），请分段合成', 'warn');
  const btn = $('#tts-go-btn');
  btn.disabled = true; btn.textContent = '合成中…';
  // V5.3 审查修复（P2）：300s 超时（与后端上游超时一致）
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 300000);
  try {
    const fmtOut = $('#tts-format')?.value || 'mp3';
    const resp = await fetch('/v1/audio/speech', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${State.apiKey}` },
      body: JSON.stringify({
        model: model.model_id,
        input: text,
        voice: $('#tts-voice')?.value?.trim() || '',
        response_format: fmtOut,
      }),
      signal: ctrl.signal,
    });
    if (!resp.ok) {
      const e = await resp.json().catch(() => ({}));
      throw new Error((e.error && (e.error.message || (typeof e.error === 'string' ? e.error : ''))) || e.detail || `HTTP ${resp.status}`);
    }
    const blob = await resp.blob();
    // V5.3 审查修复（P2）：模型切换竞态与资源回收
    if (State.currentModel?.model_id !== startMid) { toast('模型已切换，本次合成结果已丢弃', 'warn'); return; }
    const wsPath = resp.headers.get('X-Workspace-Path') || '';
    const box = $('#tts-result');
    if (!box) { toast('合成完成，但界面已变更，请刷新重试', 'warn'); return; }
    _disposeAudioResult();
    const url = URL.createObjectURL(blob);
    _audioResultUrl = url;
    box.innerHTML = `
      <div style="margin-top:16px;background:var(--card-bg);border-radius:8px;padding:12px;">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <b>合成结果</b>
          <button class="btn btn-sm btn-secondary" id="tts-clear" style="font-size:11px;">✕ 清除</button>
        </div>
        <audio controls src="${url}" style="width:100%;margin-top:8px;"></audio>
        <div style="margin-top:8px;">
          <a class="btn btn-sm btn-secondary" href="${url}" download="tts_${Date.now()}.${fmtOut}" style="font-size:12px;">⬇️ 下载音频</a>
        </div>
        ${wsPath ? `<div style="font-size:11px;color:#9ca3af;margin-top:6px;">已保存到「我的网盘」：<code>${escapeHtml(wsPath)}</code></div>` : ''}
      </div>`;
    $('#tts-clear')?.addEventListener('click', () => { _disposeAudioResult(); box.innerHTML = ''; });
    toast('合成完成');
  } catch (e) {
    toast(e.name === 'AbortError' ? '合成超时，请重试' : (e.message || '合成失败'), 'error');
  } finally { clearTimeout(timer); btn.disabled = false; btn.textContent = '🔊 合成语音'; }
}

async function generateMusic() {
  const model = State.currentModel;
  if (!model) return toast('请先选择音频模型', 'warn');
  const isCover = (model.model_id || '').includes('cover');
  const prompt = $('#audio-prompt')?.value?.trim() || '';
  if (!prompt) return toast(isCover ? '请输入翻唱风格描述（10-300字符）' : '请输入音乐描述', 'warn');
  if (isCover && (prompt.length < 10 || prompt.length > 300)) return toast('翻唱风格描述需10-300字符', 'warn');

  const btn = $('#audio-gen-btn');
  btn.disabled = true; btn.textContent = '生成中…';

  try {
    const reqBody = {
      model: model.model_id,
      prompt,
    };

    const lyrics = $('#audio-lyrics')?.value?.trim() || '';
    const instrumental = !isCover && ($('#audio-instrumental')?.checked || false);
    const lyricsOptimizer = !isCover && ($('#audio-lyrics-optimizer')?.checked || false);

    // music-2.6-free 非纯音乐时 lyrics 必填（除非开启了自动生成歌词）
    if (!isCover && !instrumental && !lyricsOptimizer && !lyrics) {
      btn.disabled = false; btn.textContent = '🎵 生成音乐';
      return toast('非纯音乐模式下歌词为必填项，或勾选「自动生成歌词」', 'warn');
    }
    if (lyrics) reqBody.lyrics = lyrics;

    // 音频设置
    const fmt = $('#audio-format')?.value || 'mp3';
    const sampleRate = parseInt($('#audio-sample-rate')?.value || '44100');
    const bitrate = parseInt($('#audio-bitrate')?.value || '256000');
    reqBody.audio_setting = { sample_rate: sampleRate, bitrate, format: fmt };

    if (!isCover) {
      // 文本生成音乐选项
      if (instrumental) reqBody.is_instrumental = true;
      if (lyricsOptimizer) reqBody.lyrics_optimizer = true;
    } else {
      // 翻唱模式：必须提供参考音频
      const refUrl = $('#audio-ref-url')?.value?.trim() || '';
      if (!refUrl) return toast('翻唱模式必须提供参考音频 URL', 'warn');
      reqBody.audio_url = refUrl;
    }

    const resp = await fetch('/v1/music/generation', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${State.apiKey}` },
      body: JSON.stringify(reqBody),
    });
    if (!resp.ok) {
      const e = await resp.json().catch(() => ({}));
      const errMsg = e.error || e.detail || `HTTP ${resp.status}`;
      if (errMsg.includes('insufficient balance') || errMsg.includes('余额不足')) {
        throw new Error('MiniMax 账号余额不足（错误码 1008），请检查 API Key 对应账号是否已充值，或使用 free 版本模型');
      }
      if (errMsg.includes('invalid') && errMsg.includes('api key')) {
        throw new Error('API Key 无效（错误码 2049），请检查模型配置中的 API Key 是否正确');
      }
      throw new Error(errMsg);
    }
    const data = await resp.json();

    // 检查 MiniMax 业务状态
    const baseResp = data.base_resp || {};
    if (baseResp.status_code && baseResp.status_code !== 0) {
      throw new Error(baseResp.status_msg || '音乐生成失败');
    }

    // 提取音频数据
    const audioHex = data.data?.audio || '';
    const audioStatus = data.data?.status || 0;
    if (audioStatus === 1) throw new Error('音乐仍在合成中，请稍后重试');
    if (!audioHex && audioStatus !== 2) throw new Error('未收到音频数据');

    // hex 转为 Blob URL 用于播放
    const hexToBlob = (hex) => {
      const matches = (hex || '').match(/[\da-f]{2}/gi);
      if (!matches || !matches.length) return new Blob([], { type: 'audio/mpeg' });
      const bytes = new Uint8Array(matches.map(b => parseInt(b, 16)));
      const mimeMap = { mp3: 'audio/mpeg', wav: 'audio/wav', pcm: 'audio/pcm' };
      return new Blob([bytes], { type: mimeMap[fmt] || 'audio/mpeg' });
    };
    const audioBlob = hexToBlob(audioHex);
    const audioUrl = URL.createObjectURL(audioBlob);

    const resultEl = $('#audio-result');
    if (!resultEl) { URL.revokeObjectURL(audioUrl); toast('生成完成，但界面已变更，请刷新重试', 'warn'); btn.disabled = false; btn.textContent = '🎵 生成音乐'; return; }
    // V5.3 审查修复（P2）：替换结果前暂停并回收上一首的 blob URL
    _disposeAudioResult();
    _audioResultUrl = audioUrl;
    resultEl.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;margin-top:16px;"><h4 style="margin:0;">生成结果</h4><button class="btn btn-sm btn-secondary" id="audio-clear-result" style="font-size:11px;">✕ 清除</button></div>
      <div style="border-radius:8px;overflow:hidden;background:var(--card-bg);padding:16px;max-width:500px;">
        <audio controls autoplay style="width:100%;" src="${audioUrl}"></audio>
        <div style="margin-top:8px;display:flex;gap:8px;">
          <button class="btn btn-sm btn-secondary" id="audio-dl-btn">⬇ 下载音频</button>
        </div>
      </div>`;

    // 下载按钮
    const dlBtn = $('#audio-dl-btn');
    if (dlBtn) {
      dlBtn.onclick = () => {
        const a = document.createElement('a');
        a.href = audioUrl;
        a.download = `music_${Date.now()}.${fmt}`;
        document.body.appendChild(a);
        a.click();
        setTimeout(() => document.body.removeChild(a), 100);
      };
    }
    // 清除结果按钮（同时释放 blob URL 避免内存泄漏）
    const audioClearBtn = $('#audio-clear-result');
    if (audioClearBtn) audioClearBtn.onclick = () => {
      _disposeAudioResult();
      resultEl.innerHTML = '';
    };

    // 保存到历史并持久化（workspace_path 用于长期可靠下载，不再存 hex 到 localStorage）
    State.audioHistory = State.audioHistory || [];
    // 提取工作区路径：data.data 可能是单曲 dict 或数组
    const audioData = data.data;
    const musicItems = Array.isArray(audioData) ? audioData : (audioData ? [audioData] : []);
    const workspacePath = musicItems[0]?.workspace_path || '';
    State.audioHistory.unshift({
      prompt, lyrics, isCover, fmt, sampleRate, bitrate,
      workspacePath,
      // 保留 hex 用于即时播放和旧版兼容（仅存当前会话内存，不存 localStorage）
      audioHex: audioHex.length <= 1_000_000 ? audioHex : '',
      audioHexTruncated: audioHex.length > 1_000_000,
      audioBlobMime: { mp3: 'audio/mpeg', wav: 'audio/wav', pcm: 'audio/pcm' }[fmt] || 'audio/mpeg',
      time: Date.now(),
    });
    if (State.audioHistory.length > 20) State.audioHistory.length = 20;
    saveAudioHistory();
    renderAudioHistory();
    toast('音乐生成完成');
  } catch (e) { toast(e.message || '生成失败', 'error'); }
  finally { btn.disabled = false; btn.textContent = '🎵 生成音乐'; }
}

function renderAudioHistory() {
  State.audioHistory = State.audioHistory || [];
  const h = $('#audio-history');
  if (!h) return;
  if (!State.audioHistory.length) { h.innerHTML = '<p style=\"color:#6b7280;\">暂无记录</p>'; return; }
  h.innerHTML = State.audioHistory.slice(0, 10).map((item, idx) => {
    // 终审修复（P1-3）：过期标记——同图片历史
    const expired = Date.now() - (item.time || 0) > 2 * 3600 * 1000;
    return `
    <div class=\"img-history-item\" style=\"margin-bottom:8px; padding:8px; background:var(--card-bg); border-radius:6px;\" data-idx=\"${idx}\">
      <div style=\"font-size:12px; color:var(--muted); margin-bottom:4px;\">${item.time ? new Date(item.time).toLocaleString('zh-CN') : '-'}${expired ? ' <span style=\"color:#f59e0b;font-weight:600;\">⏰ 已过 2 小时保留期，可能已被自动清理</span>' : ''}</div>
      <div style=\"font-size:13px; word-break:break-all;\">${escapeHtml(String(item.prompt || '').slice(0, 50))}${String(item.prompt || '').length>50?'…':''}</div>
      <div style=\"font-size:11px; color:var(--muted); margin-top:2px;\">${item.isCover ? '翻唱' : '原创'} · ${item.fmt?.toUpperCase() || 'MP3'} · ${item.sampleRate || 44100}Hz${item.audioHexTruncated ? ' · ⚠️原始文件过大，仅保存元数据' : ''}</div>
      <div style=\"margin-top:6px; display:flex; gap:6px;\">
        <button class=\"btn btn-sm btn-secondary history-replay-btn\" data-idx=\"${idx}\">↩ 回填</button>
        <button class=\"btn btn-sm btn-primary history-dl-audio-btn\" data-idx=\"${idx}\" ${!item.workspacePath && !item.audioHex ? 'disabled' : ''}>⬇ 下载</button>
        <button class=\"btn btn-sm btn-danger history-del-btn\" data-idx=\"${idx}\" style=\"background:#ef4444;color:#fff;border:none;border-radius:4px;padding:4px 10px;cursor:pointer;font-size:12px;\">🗑 删除</button>
      </div>
    </div>
  `; }).join('');
  // 回填按钮
  $$('.history-replay-btn', h).forEach(btn => btn.onclick = (e) => {
    e.stopPropagation();
    const item = State.audioHistory[parseInt(btn.dataset.idx)];
    if (!item) return;
    const promptEl = $('#audio-prompt');
    if (promptEl) promptEl.value = item.prompt;
    const lyricsEl = $('#audio-lyrics');
    if (lyricsEl && item.lyrics) lyricsEl.value = item.lyrics;
  });
  // 下载按钮：优先使用 workspace_path（服务端暂存，2 小时后自动清理——终审
  // 修复：原"永不过期"注释与自动清理行为矛盾），回退到 hex 重建 blob（旧记录兼容）。
  $$('.history-dl-audio-btn', h).forEach(btn => btn.onclick = async (e) => {
    e.stopPropagation();
    const item = State.audioHistory[parseInt(btn.dataset.idx)];
    if (!item) return;
    if (!item.workspacePath && !item.audioHex) return;
    btn.textContent = '下载中…'; btn.disabled = true;
    const filename = `music_${item.time || Date.now()}.${item.fmt || 'mp3'}`;
    try {
      if (item.workspacePath) {
        await downloadFromWorkspace(item.workspacePath, filename);
      } else {
        // 旧记录：从 hex 重建 blob
        // 终审修复（P1）：原正则写成了 /[\\da-f]{2}/gi（双反斜杠）——匹配"反斜杠+d"，
        // 而 audioHex 是纯十六进制串，match 恒返回 null → 旧记录下载必失败且误报
        // "文件已被清理"。改为单反斜杠 /[\da-f]{2}/gi。
        const bytes = new Uint8Array(item.audioHex.match(/[\da-f]{2}/gi).map(b => parseInt(b, 16)));
        const mime = item.audioBlobMime || 'audio/mpeg';
        const blob = new Blob([bytes], { type: mime });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a'); a.href = url;
        a.download = filename;
        document.body.appendChild(a); a.click();
        setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(url); }, 100);
      }
    } catch { toast('下载失败（生成文件超过 2 小时保留期可能已被自动清理，请重新生成）', 'error'); }
    finally { btn.textContent = '⬇ 下载'; btn.disabled = false; }
  });
  // 删除按钮
  $$('.history-del-btn', h).forEach(btn => btn.onclick = (e) => {
    e.stopPropagation();
    const idx = parseInt(btn.dataset.idx);
    const item = State.audioHistory[idx];
    // 同步删除工作区中的实际文件
    if (item && item.workspacePath) {
      api('/student/workspace/cleanup-generated', {
        method: 'POST',
        body: JSON.stringify({ paths: [item.workspacePath] }),
      }).catch(() => {});
    }
    State.audioHistory.splice(idx, 1);
    saveAudioHistory();
    renderAudioHistory();
  });
}

// ============= 管理员界面 =============
async function renderAdmin() {
  document.body.innerHTML = `
    <div class="app-layout">
      <div class="topbar">
        <div class="brand">🛠️ 教师管理后台</div>
        <div class="right">
          <span>👤 ${escapeHtml(State.profile?.username || '')}</span>
          <button class="btn btn-sm btn-secondary" id="logout">退出</button>
        </div>
      </div>
      <div class="main">
        <div class="sidebar">
          <div class="nav-item active" data-tab="overview">📊 概览面板</div>
          <div class="nav-item" data-tab="classes">🏫 班级管理</div>
          <div class="nav-item" data-tab="students">👨‍🎓 学生与邀请码</div>
          <div class="nav-item" data-tab="attendance">🗓️ 考勤记录</div>
          <div class="nav-item" data-tab="models">🤖 模型管理</div>
          <div class="nav-item" data-tab="usage">📈 用量审计</div>
          <div class="nav-item" data-tab="conversations">💬 对话记录</div>
          <div class="nav-item" data-tab="assignments">📋 作业管理</div>
          <div class="nav-item" data-tab="assignment-stats">📊 作业统计</div>
          <div class="nav-item" data-tab="python-stats">🧪 题库学情</div>
          <div class="nav-item" data-tab="workspace">☁️ 网盘管理</div>
          <div class="nav-item" data-tab="collab">🤝 协作管理</div>
          <div class="nav-item" data-tab="config">⚙️ 系统配置</div>
          <div class="nav-item" data-tab="account">🔐 账号设置</div>
        </div>
        <div class="content" id="admin-content"></div>
      </div>
    </div>
    <div id="toast-wrap" class="toast-wrap"></div>
    <div id="modal-root"></div>`;
  $('#logout').onclick = logout;

  $$('.sidebar .nav-item').forEach(el => el.onclick = () => {
    $$('.sidebar .nav-item').forEach(x => x.classList.remove('active'));
    el.classList.add('active');
    State.adminTab = el.dataset.tab;
    nsSet('adminTab', el.dataset.tab);
    loadAdminTab(el.dataset.tab);
  });
  const initAdminTab = State.adminTab || 'overview';
  $$('.sidebar .nav-item').forEach(x => x.classList.toggle('active', x.dataset.tab === initAdminTab));
  loadAdminTab(initAdminTab);
}

var _adminTabGen = 0;
async function loadAdminTab(tab) {
  ++_adminTabGen;
  const c = $('#admin-content');
  if (!c) return;
  c.innerHTML = '<p style="color:#6b7280;">加载中…</p>';
  try {
    if (tab === 'overview') return tabOverview(c);
    if (tab === 'classes') return tabClasses(c);
    if (tab === 'students') return tabStudents(c);
    if (tab === 'attendance') return tabAttendance(c);
    if (tab === 'models') return tabModels(c);
    if (tab === 'usage') return tabUsage(c);
    if (tab === 'conversations') return tabConversations(c);
    if (tab === 'assignments') return tabAssignments(c);
    if (tab === 'assignment-stats') return tabAssignmentStats(c);
    if (tab === 'python-stats') return tabPythonStats(c);
    if (tab === 'workspace') return tabWorkspace(c);
    if (tab === 'collab') return tabCollab(c);
    if (tab === 'config') return tabConfig(c);
    if (tab === 'account') return tabAccount(c);
  } catch (e) { c.innerHTML = `<p style="color:#ef4444;">${escapeHtml(e.message)}</p>`; }
}

async function tabOverview(c) {
  const myGen = _adminTabGen;
  const o = await api('/admin/usage/overview');
  if (_adminTabGen !== myGen) return;
  c.innerHTML = `
    ${o.sandbox_isolation === 'degraded' ? `
    <div style="background:#fef2f2;border:1px solid #fecaca;padding:12px 16px;margin-bottom:16px;border-radius:8px;color:#b91c1c;font-size:13px;line-height:1.7;">
      ⚠️ <b>代码沙箱无 OS 级隔离（已降级为进程内防护）</b>：进程内防护可被 Python 内省绕过，
      学生运行代码时可能读取服务器敏感文件（deploy/.env 等）。请将后端注册为 NSSM 服务
      （以 LocalSystem 运行）或改用容器沙箱（SANDBOX_URL），详见部署指南。
    </div>` : ''}
    <div class="stat-grid">
      <div class="stat-card"><div class="label">班级总数</div><div class="value">${o.total_classes}</div></div>
      <div class="stat-card"><div class="label">学生总数</div><div class="value">${o.total_students}</div></div>
      <div class="stat-card"><div class="label">活跃学生</div><div class="value">${o.active_students}</div></div>
      <div class="stat-card"><div class="label">总请求</div><div class="value">${o.total_requests}</div></div>
      <div class="stat-card"><div class="label">总 Token</div><div class="value">${Number(o.total_tokens||0).toLocaleString()}</div></div>
      <div class="stat-card"><div class="label">总费用 (USD)</div><div class="value">$${Number(o.total_cost||0).toFixed(4)}</div></div>
    </div>
    <div class="card"><h2>📈 近 7 天用量趋势</h2><canvas id="trend"></canvas></div>
    <div style="display:grid; grid-template-columns:1fr 1fr; gap:16px;">
      <div class="card"><h2>🏆 Top 10 学生</h2><table><thead><tr><th>姓名</th><th>学号</th><th>Tokens</th></tr></thead><tbody>${(o.top_students||[]).map(s=>`<tr><td>${escapeHtml(s.name)}</td><td>${escapeHtml(s.student_id)}</td><td>${Number(s.tokens||0).toLocaleString()}</td></tr>`).join('') || '<tr><td colspan="3" style="color:#6b7280;">暂无数据</td></tr>'}</tbody></table></div>
      <div class="card"><h2>🔥 Top 10 模型</h2><table><thead><tr><th>模型</th><th>Tokens</th></tr></thead><tbody>${(o.top_models||[]).map(m=>`<tr><td>${escapeHtml(m.model)}</td><td>${Number(m.tokens||0).toLocaleString()}</td></tr>`).join('') || '<tr><td colspan="2" style="color:#6b7280;">暂无数据</td></tr>'}</tbody></table></div>
    </div>
    <div style="margin-top:16px; text-align:right;">
      <button class="btn btn-danger" id="clear-all">清除全部用量数据</button>
    </div>`;
  $('#clear-all').onclick = () => confirmDlg('确定要清除全部用量日志和对话记录吗？此操作不可恢复！', async () => {
    try {
      const r = await api('/admin/usage/clear', { method: 'POST' });
      toast(`已清除：用量 ${r.deleted_usage_logs} 条，对话 ${r.deleted_conversation_logs} 条`);
      loadAdminTab('overview');
    } catch (e) { toast(e.message || '操作失败', 'error'); }
  });
  if (window.__loadChartJS) {
    await window.__loadChartJS();
    // 修复 P2：后端未返回趋势数据时显示"暂无数据"提示（参考 tabAssignmentStats
    // 的兜底写法）——原实现直接 o.trend_7d.map 展开，缺字段时整页红错误
    const trendData = o.trend_7d || [];
    if (!trendData.length) {
      const trendEl = $('#trend');
      if (trendEl) {
        trendEl.style.display = 'none';
        trendEl.parentElement.innerHTML += '<p style="color:#6b7280;font-size:13px;">暂无数据</p>';
      }
    } else {
      const oldTrend = Chart.getChart($('#trend'));
      if (oldTrend) oldTrend.destroy();
      new Chart($('#trend'), {
        type: 'line',
        data: { labels: trendData.map(x => x.date.slice(5)), datasets: [{ label: 'Tokens', data: trendData.map(x => x.tokens), borderColor: '#4f46e5', backgroundColor: 'rgba(79,70,229,.1)', fill: true, tension: .3 }] },
        options: { responsive: true, plugins: { legend: { display: false } } },
      });
    }
  }
}

async function tabClasses(c) {
  const myGen = _adminTabGen;
  const list = await api('/admin/classes');
  if (_adminTabGen !== myGen) return;
  c.innerHTML = `
    <div class="card">
      <div class="toolbar"><h2>🏫 班级列表</h2><div style="flex:1;"></div><button class="btn" id="add-class">+ 新建班级</button></div>
      <table><thead><tr><th>班级名称</th><th>年级</th><th>学生数</th><th>已生成邀请码</th><th>状态</th><th>操作</th></tr></thead>
      <tbody>${list.map(c=>`
        <tr>
          <td>${escapeHtml(c.class_name)}</td>
          <td>${escapeHtml(c.grade||'')}</td>
          <td>${c.student_count}</td>
          <td>${c.coded_count}</td>
          <td>${c.is_active?'<span class="tag tag-success">启用</span>':'<span class="tag tag-danger">停用</span>'}</td>
          <td>
            <button class="btn btn-sm btn-secondary" data-edit="${c.id}">编辑</button>
            <button class="btn btn-sm btn-secondary" data-gen="${c.id}" data-name="${escapeHtml(c.class_name)}">批量生成邀请码</button>
            <button class="btn btn-sm btn-warning" data-reset="${c.id}" data-name="${escapeHtml(c.class_name)}">批量重置邀请码</button>
            <button class="btn btn-sm btn-secondary" data-quota="${c.id}" data-name="${escapeHtml(c.class_name)}" title="清零本班学生的 AI 对话每分钟/每小时次数">重置AI次数</button>
            <button class="btn btn-sm btn-secondary" data-relogin="${c.id}" data-name="${escapeHtml(c.class_name)}" title="将本班学生全部重置为未登录状态">重置登录</button>
            <button class="btn btn-sm btn-secondary" data-toggle="${c.id}" data-active="${!c.is_active}" data-name="${escapeHtml(c.class_name)}">${c.is_active?'停用':'启用'}</button>
            <button class="btn btn-sm btn-secondary" data-export="${c.id}" data-name="${escapeHtml(c.class_name)}">导出邀请码</button>
            <button class="btn btn-sm btn-danger" data-del="${c.id}">删除</button>
          </td>
        </tr>`).join('') || '<tr><td colspan="6" style="color:#6b7280;">暂无班级</td></tr>'}
      </tbody></table>
    </div>`;
  $('#add-class').onclick = () => modal('新建班级', `
    <div class="form-group"><label>班级名称</label><input id="m-name" placeholder="如 计科2101" /></div>
    <div class="form-group"><label>年级</label><input id="m-grade" placeholder="如 2021级" /></div>`,
    async () => { await api('/admin/classes', { method: 'POST', body: JSON.stringify({ class_name: $('#m-name').value, grade: $('#m-grade').value }) }); toast('已创建'); loadAdminTab('classes'); });

  c.querySelectorAll('[data-edit]').forEach(b => b.onclick = async () => {
    const cls = list.find(x => x.id == b.dataset.edit);
    modal('编辑班级', `
      <div class="form-group"><label>班级名称</label><input id="m-name" value="${escapeHtml(cls.class_name)}" /></div>
      <div class="form-group"><label>年级</label><input id="m-grade" value="${escapeHtml(cls.grade||'')}" /></div>`,
      async () => { await api(`/admin/classes/${cls.id}`, { method: 'PUT', body: JSON.stringify({ class_name: $('#m-name').value, grade: $('#m-grade').value }) }); toast('已保存'); loadAdminTab('classes'); });
  });
  c.querySelectorAll('[data-gen]').forEach(b => b.onclick = async () => {
    // V5.1.1 审查修复（P2，XSS）：dataset 读出的是实体解码后的原文——班级名来自
    // 管理员输入或 Excel 导入的「班级」列，直接拼进 modal HTML 可执行脚本
    modal('批量生成邀请码', `<p>为「${escapeHtml(b.dataset.name)}」生成邀请码。如班级已有学生名单，将为缺失邀请码的学生补齐；如班级为空，可指定生成数量：</p>
      <div class="form-group"><label>生成数量（仅对空班级有效）</label><input id="m-count" type="number" value="0" /></div>`,
      async () => { const r = await api('/admin/students/generate-codes', { method: 'POST', body: JSON.stringify({ class_id: b.dataset.gen, student_count: +$('#m-count').value }) }); toast(`成功生成 ${r.generated} 个邀请码`); loadAdminTab('classes'); });
  });
  c.querySelectorAll('[data-toggle]').forEach(b => b.onclick = async () => {
    const isActive = b.dataset.active === 'true';
    const action = isActive ? '启用' : '停用';
    const effect = isActive 
      ? '启用后，该班级的学生可以正常登录和使用AI功能。' 
      : '停用后，该班级的所有学生将无法登录和使用AI功能，相当于批量停用整个班级。';
    confirmDlg(`确定要${action}「${b.dataset.name || '该班级'}」吗？\n\n${effect}`, async () => {
      try {
        const r = await api(`/admin/classes/${b.dataset.toggle}/toggle?is_active=${b.dataset.active}`, { method: 'PUT' });
        toast(r.message || '已更新');
        loadAdminTab('classes');
      } catch (e) { toast(e.message, 'error'); }
    });
  });
  c.querySelectorAll('[data-del]').forEach(b => b.onclick = () => confirmDlg('确定删除该班级及其下所有学生？', async () => { await api(`/admin/classes/${b.dataset.del}`, { method: 'DELETE' }); toast('已删除'); loadAdminTab('classes'); }));
  c.querySelectorAll('[data-export]').forEach(b => b.onclick = () => downloadFile(`/admin/students/export?class_id=${b.dataset.export}`, `邀请码_${b.dataset.name}.xlsx`));
  c.querySelectorAll('[data-quota]').forEach(b => b.onclick = () => {
    confirmDlg(`确定清零「${b.dataset.name}」全部学生的 AI 使用次数吗？\n\n清零后学生可立即继续使用（用量审计记录保留）。`, async () => {
      try {
        const r = await api('/admin/students/reset-quota', { method: 'POST', body: JSON.stringify({ class_id: b.dataset.quota }) });
        toast(`已重置 ${r.students} 名学生的 AI 次数`);
      } catch (e) { toast(e.message, 'error'); }
    });
  });
  c.querySelectorAll('[data-relogin]').forEach(b => b.onclick = () => {
    confirmDlg(`确定将「${b.dataset.name}」全部学生重置为未登录状态吗？\n\n已登录的学生会被强制下线，可在任意机器重新登录。`, async () => {
      try {
        const r = await api('/admin/students/reset-login', { method: 'POST', body: JSON.stringify({ class_id: b.dataset.relogin }) });
        toast(`已重置 ${r.reset} 名学生的登录状态`);
      } catch (e) { toast(e.message, 'error'); }
    });
  });
  c.querySelectorAll('[data-reset]').forEach(b => b.onclick = () => {
    confirmDlg(`确定要重置「${b.dataset.name}」所有学生的邀请码吗？`, async () => {
      try {
        const r = await api('/admin/students/batch-reset-codes', { method: 'POST', body: JSON.stringify({ class_id: b.dataset.reset }) });
        toast(`已重置 ${r.reset} 个邀请码`);
        loadAdminTab('classes');
      } catch (e) { toast(e.message, 'error'); }
    });
  });
}

async function tabStudents(c) {
  const myGen = _adminTabGen;
  const classes = await api('/admin/classes');
  if (_adminTabGen !== myGen) return;
  c.innerHTML = `
    <div class="card">
      <h2>📥 导入学生名单</h2>
      <div class="upload-area" id="upload">
        <p>拖拽 .xlsx / .csv 文件到此 或 <a id="pick">点击选择</a></p>
        <p style="font-size:12px; margin-top:6px;">必须包含「学号 / 姓名 / 班级 / 年级」四列 · <a id="dl-tpl">下载模板</a></p>
        <input type="file" id="file" accept=".xlsx,.csv" style="display:none;" />
      </div>
    </div>
    <div class="card">
      <div class="toolbar">
        <h2>👨‍🎓 学生列表</h2>
        <select id="f-class"><option value="">全部班级</option>${classes.map(c=>`<option value="${c.id}">${escapeHtml(c.class_name)}</option>`).join('')}</select>
        <select id="f-status"><option value="">全部状态</option><option value="true">启用</option><option value="false">停用</option></select>
        <input id="f-q" placeholder="搜索学号/姓名" />
        <button class="btn" id="f-go">查询</button>
        <div style="flex:1;"></div>
        <button class="btn btn-secondary" id="batch-enable">批量启用</button>
        <button class="btn btn-secondary" id="batch-disable">批量停用</button>
        <button class="btn btn-danger" id="batch-delete">🗑️ 批量删除</button>
        <button class="btn btn-secondary" id="batch-reset-codes">批量重置邀请码</button>
        <button class="btn btn-secondary" id="batch-reset-quota" title="清零所选学生的 AI 对话次数">批量重置AI次数</button>
        <button class="btn btn-secondary" id="batch-reset-login" title="将所选学生重置为未登录状态">批量重置登录</button>
        <button class="btn btn-secondary" id="export-all">导出全部</button>
      </div>
      <!-- 修复：此前合并时误删了 <table> 开标签，导致浏览器解析时丢弃 thead/tbody，
            stu-tbody 不在 DOM → loadStu 提前 return → 学生列表空白、导入无反馈 -->
      <table>
        <thead><tr><th><input type="checkbox" id="ck-all" /></th><th>学号</th><th>姓名</th><th>班级</th><th>邀请码</th><th>状态</th><th>登录状态</th><th>创建时间</th><th>操作</th></tr></thead>
        <tbody id="stu-tbody"></tbody>
      </table>
      <div class="pagination" id="stu-pager"></div>
    </div>`;
  const upload = $('#upload'), file = $('#file');
  $('#pick').onclick = e => { e.preventDefault(); file.click(); };
  $('#dl-tpl').onclick = e => { e.preventDefault(); downloadFile('/admin/students/template', '学生名单模板.xlsx'); };
  ['dragover'].forEach(ev => upload.addEventListener(ev, e => { e.preventDefault(); upload.classList.add('drag'); }));
  ['dragleave', 'drop'].forEach(ev => upload.addEventListener(ev, e => { e.preventDefault(); upload.classList.remove('drag'); }));
  // 修复：此前合并时误删的 doImport（学生名单导入）
  async function doImport(f) {
    try {
      const r = await uploadFile('/admin/students/import', f);
      toast(`导入完成：成功${r.success} 跳过${r.skipped} 失败${r.failed}`);
      loadStu(1);
    } catch (e) { toast(e.message, 'error'); }
  }
  upload.addEventListener('drop', async e => { if (e.dataTransfer.files[0]) await doImport(e.dataTransfer.files[0]); });
  // 修复：此前合并时误删的 file.onchange——点击选择文件后无任何反应（导入失效）
  file.onchange = async () => { if (file.files[0]) await doImport(file.files[0]); };
  const state = { page: 1 };
  // 修复 P2：批量勾选跨页保留——仿照网盘管理页 wsSel 的既有写法，用集合保存
  // 全部已选学生 id：翻页/筛选后重渲染按集合回填勾选态，批量操作作用于全部
  // 已选项（原实现只读当前页 DOM 的 .ck:checked，翻页即丢失勾选）
  const selIds = new Set();
  async function loadStu(page) {
    state.page = page;
    if (!$('#stu-tbody')) return;
    // 修复：分页/筛选竞态防护——快速切换时丢弃晚到的旧响应
    const gen = (state._stuGen = (state._stuGen || 0) + 1);
    // 修复：此前合并时误删了本函数的请求代码（r 未定义导致列表空白）
    const params = new URLSearchParams({ page, page_size: 20 });
    if ($('#f-class').value) params.set('class_id', $('#f-class').value);
    if ($('#f-status').value) params.set('is_active', $('#f-status').value);
    if ($('#f-q').value) params.set('keyword', $('#f-q').value);
    const r = await api('/admin/students?' + params.toString());
    if (gen !== state._stuGen || !$('#stu-tbody')) return;  // 过期响应丢弃
    const stutbody = $('#stu-tbody'); if (stutbody) stutbody.innerHTML = r.items.map(s => `
      <tr>
        <td><input type="checkbox" class="ck" data-id="${s.id}" ${selIds.has(String(s.id)) ? 'checked' : ''} /></td>
        <td>${escapeHtml(s.student_id)}</td>
        <td>${escapeHtml(s.name)}</td>
        <td>${escapeHtml(s.class_name)}</td>
        <td><code style="font-size:12px;">${escapeHtml(s.invite_code)}</code> <span class="copy-btn" data-copy="${escapeHtml(s.invite_code)}">📋</span></td>
        <td>${s.is_active?'<span class="tag tag-success">启用</span>':'<span class="tag tag-danger">停用</span>'}</td>
        <td style="font-size:12px;line-height:1.5;">${s.online ? '<span class="tag tag-success">在线</span>' : '<span class="tag" style="background:#f3f4f6;color:#6b7280;">离线</span>'}${s.login_ip ? `<br><span title="最近登录 IP / 机器名">${escapeHtml(s.login_ip)}${s.login_hostname ? ' · ' + escapeHtml(s.login_hostname) : ''}</span>` : ''}</td>
        <td>${(s.created_at||'').replace('T',' ').slice(0,16)}</td>
        <td>
          <button class="btn btn-sm btn-secondary" data-toggle="${s.id}" data-active="${!s.is_active}">${s.is_active?'停用':'启用'}</button>
          <button class="btn btn-sm btn-secondary" data-reset="${s.id}">重置邀请码</button>
          <button class="btn btn-sm btn-secondary" data-quota1="${s.id}" title="清零该学生 AI 对话次数">重置次数</button>
          <button class="btn btn-sm btn-secondary" data-relogin1="${s.id}" title="重置为未登录状态，可在任意机器重新登录">重置登录</button>
          <button class="btn btn-sm" data-revoke="${s.id}" style="background:#fef2f2;color:#dc2626;" title="立即吊销该学生的全部登录令牌，其将被强制下线">吊销令牌</button>
        </td>
      </tr>`).join('') || '<tr><td colspan="9" style="color:#6b7280;">暂无数据</td></tr>';
    $('#stu-tbody').querySelectorAll('[data-quota1]').forEach(b => b.onclick = async () => {
      try {
        await api('/admin/students/reset-quota', { method: 'POST', body: JSON.stringify({ student_ids: [b.dataset.quota1] }) });
        toast('已重置该学生的 AI 次数');
      } catch (e) { toast(e.message, 'error'); }
    });
    $('#stu-tbody').querySelectorAll('[data-relogin1]').forEach(b => b.onclick = async () => {
      try {
        await api('/admin/students/reset-login', { method: 'POST', body: JSON.stringify({ student_ids: [b.dataset.relogin1] }) });
        toast('已重置为未登录状态');
        loadStu(state.page);
      } catch (e) { toast(e.message, 'error'); }
    });
    $('#stu-tbody').querySelectorAll('[data-copy]').forEach(el => el.onclick = () => copy(el.dataset.copy));
    // 修复：启/停用切换此前无 try/catch——接口失败时无任何提示；
    // 与同函数内 [data-reset] / [data-revoke] 的既有模式保持一致
    $('#stu-tbody').querySelectorAll('[data-toggle]').forEach(b => b.onclick = async () => {
      try {
        await api(`/admin/students/${b.dataset.toggle}/toggle?is_active=${b.dataset.active}`, { method: 'PUT' });
        loadStu(state.page);
      } catch (e) { toast(e.message, 'error'); }
    });
    $('#stu-tbody').querySelectorAll('[data-reset]').forEach(b => b.onclick = async () => {
      try {
        const r = await api(`/admin/students/${b.dataset.reset}/reset-code`, { method: 'POST' });
        toast(`已重置：${r.invite_code}`);
        loadStu(state.page);
      } catch (e) { toast(e.message, 'error'); }
    });
    // 吊销令牌：确认后递增该学生 token_version，其全部登录态立即失效
    $('#stu-tbody').querySelectorAll('[data-revoke]').forEach(b => b.onclick = () => {
      const sid = b.dataset.revoke;
      const stuName = (b.closest('tr')?.querySelector('td:nth-child(3)')?.textContent || '').trim();
      confirmDlg(`确定吊销学生「${escapeHtml(stuName || sid)}」的全部登录令牌吗？<br><span style="color:#dc2626;font-size:12px;">该学生将被立即强制下线，需使用邀请码重新登录。此操作不影响账号本身，可随时重新登录。</span>`, async () => {
        try {
          const r = await api('/admin/revoke-tokens', { method: 'POST', body: JSON.stringify({ target_type: 'student', target: sid }) });
          toast(r.message || '已吊销该学生的全部登录令牌');
          loadStu(state.page);
        } catch (e) { toast(e.message || '吊销失败', 'error'); }
      }, { html: true });
    });
    // 修复 P2：行勾选同步到跨页选中集合（原实现无 onchange，翻页后勾选丢失）
    stutbody.querySelectorAll('.ck').forEach(cb => cb.onchange = () => {
      if (cb.checked) selIds.add(cb.dataset.id); else selIds.delete(cb.dataset.id);
    });
    // 重渲染后按当前页勾选情况恢复表头全选框状态
    const allCkEl = $('#ck-all');
    const pageCks = Array.from(stutbody.querySelectorAll('.ck'));
    if (allCkEl) allCkEl.checked = pageCks.length > 0 && pageCks.every(cb => cb.checked);
    const pages = Math.ceil(r.total / r.page_size) || 1;
    // 终审十七批（P2）：页码窗口化 + 首页/上一页/下一页/末页——原实现只渲染前
    // 10 页（每页 20 条），学生总数超过 200 时第 201 名起永远无法翻页看到。
    // 与 tabConversations 的 c-page 同款窗口化写法。
    const STU_PAGE_WINDOW = 5;
    let stuPageHtml = '';
    if (pages > 1) {
      stuPageHtml += `<button data-p="1" ${page<=1?'disabled':''}>首页</button>`;
      stuPageHtml += `<button data-p="${page-1}" ${page<=1?'disabled':''}>上一页</button>`;
      const start = Math.max(1, page - STU_PAGE_WINDOW);
      const end = Math.min(pages, page + STU_PAGE_WINDOW);
      for (let i = start; i <= end; i++) {
        stuPageHtml += `<button class="${i===page?'active':''}" data-p="${i}">${i}</button>`;
      }
      stuPageHtml += `<button data-p="${page+1}" ${page>=pages?'disabled':''}>下一页</button>`;
      stuPageHtml += `<button data-p="${pages}" ${page>=pages?'disabled':''}>末页</button>`;
    }
    $('#stu-pager').innerHTML = stuPageHtml;
    $('#stu-pager').querySelectorAll('button:not([disabled])').forEach(b => b.onclick = () => loadStu(+b.dataset.p));
  }
  $('#f-go').onclick = () => loadStu(1);
  $('#export-all').onclick = () => { const cid = $('#f-class').value; downloadFile('/admin/students/export' + (cid ? `?class_id=${cid}` : ''), '邀请码导出.xlsx'); };
  // 修复 P2：表头全选只影响本页 DOM，并同步到跨页选中集合（仿 wsSel 的本页语义）
  $('#ck-all').onchange = e => {
    const v = e.target.checked;
    document.querySelectorAll('#stu-tbody .ck').forEach(cb => {
      cb.checked = v;
      if (v) selIds.add(cb.dataset.id); else selIds.delete(cb.dataset.id);
    });
  };
  const batch = async (active) => {
    const ids = Array.from(selIds);
    if (!ids.length) return toast('请先勾选学生', 'warn');
    // 终审修复：批量启停补 try/catch——原裸调用失败时 unhandled rejection、
    // 界面无反馈且列表不刷新，用户误以为已生效（与下方 reset-codes/delete 一致）
    try {
      await api('/admin/students/batch-toggle', { method: 'PUT', body: JSON.stringify({ student_ids: ids, is_active: active }) });
      toast('已更新'); loadStu(state.page);
    } catch (e) { toast(e.message || '操作失败', 'error'); }
  };
  $('#batch-enable').onclick = () => batch(true);
  $('#batch-disable').onclick = () => batch(false);
  $('#batch-reset-codes').onclick = async () => {
    const ids = Array.from(selIds);
    if (!ids.length) return toast('请先勾选学生', 'warn');
    confirmDlg(`确定要重置选中的 ${ids.length} 个学生的邀请码吗？`, async () => {
      try {
        const r = await api('/admin/students/batch-reset-codes', { method: 'POST', body: JSON.stringify({ student_ids: ids }) });
        toast(`已重置 ${r.reset} 个邀请码`);
        loadStu(state.page);
      } catch (e) { toast(e.message || '重置失败', 'error'); }
    });
  };
  $('#batch-reset-quota').onclick = () => {
    const ids = Array.from(selIds);
    if (!ids.length) return toast('请先勾选学生', 'warn');
    confirmDlg(`确定清零选中的 ${ids.length} 名学生的 AI 使用次数吗？`, async () => {
      try {
        const r = await api('/admin/students/reset-quota', { method: 'POST', body: JSON.stringify({ student_ids: ids }) });
        toast(`已重置 ${r.students} 名学生的 AI 次数`);
      } catch (e) { toast(e.message || '重置失败', 'error'); }
    });
  };
  $('#batch-reset-login').onclick = () => {
    const ids = Array.from(selIds);
    if (!ids.length) return toast('请先勾选学生', 'warn');
    confirmDlg(`确定将选中的 ${ids.length} 名学生重置为未登录状态吗？已登录的会被强制下线。`, async () => {
      try {
        const r = await api('/admin/students/reset-login', { method: 'POST', body: JSON.stringify({ student_ids: ids }) });
        toast(`已重置 ${r.reset} 名学生的登录状态`);
        loadStu(state.page);
      } catch (e) { toast(e.message || '重置失败', 'error'); }
    });
  };
  $('#batch-delete').onclick = async () => {
    const ids = Array.from(selIds);
    if (!ids.length) return toast('请先勾选学生', 'warn');
    confirmDlg(`确定要删除选中的 ${ids.length} 个学生吗？删除后无法恢复！`, async () => {
      try {
        const r = await api('/admin/students/batch-delete', { method: 'POST', body: JSON.stringify({ student_ids: ids }) });
        toast(`已删除 ${r.deleted} / ${r.total} 个学生`);
        // 修复 P2：被删除的学生从跨页集合中清除，避免残留勾选影响后续批量操作
        ids.forEach(id => selIds.delete(id));
        loadStu(state.page);
      } catch (e) {
        toast(e.message || '删除失败', 'error');
      }
    });
  };
  loadStu(1);
}

// ============= V5.1 考勤记录 =============
async function tabAttendance(c) {
  const myGen = _adminTabGen;
  const alive = () => _adminTabGen === myGen && document.contains(c);
  const classes = await api('/admin/classes');
  if (!alive()) return;
  const localDay = d => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  const today = localDay(new Date());
  const tomorrow = localDay(new Date(Date.now() + 86400000));
  const options = classes.map(x => `<option value="${escapeHtml(x.id)}">${escapeHtml(x.class_name)}</option>`).join('');
  const startOptions = classes.filter(x => x.is_active).map(x => `<option value="${escapeHtml(x.id)}">${escapeHtml(x.class_name)}</option>`).join('');
  const sortOptions = '<option value="ip">IP 地址</option><option value="hostname">机器名</option><option value="student_id">学号</option>';
  c.innerHTML = `
    <div class="card">
      <h2>▶ 开始考勤</h2>
      <div class="toolbar">
        <label>班级 <select id="att-new-class"><option value="">请选择班级</option>${startOptions}</select></label>
        <label>时长 <select id="att-duration"><option>10</option><option>15</option><option>20</option><option>30</option><option selected>45</option><option>60</option><option>90</option><option value="custom">自定义</option></select> 分钟</label>
        <input type="number" id="att-custom-duration" min="1" max="720" value="45" aria-label="自定义考勤分钟数" style="width:95px;display:none;" />
        <input id="att-note" maxlength="200" placeholder="备注，如第2节课" />
        <button class="btn btn-success" id="att-begin">开始考勤</button>
      </div>
      <p class="att-help">从服务器当前时间开始；期间登录、心跳在线和开始时已在线均计到课。同一班级一天可开多轮，新一轮会结束该班未结束的上一轮。</p>
      <div id="att-active" aria-live="polite"></div>
    </div>
    <div class="card">
      <div class="toolbar"><h2>🗓️ 考勤轮次</h2>
        <label>从 <input type="date" id="att-from" value="${today}" /></label>
        <label>至 <input type="date" id="att-to" value="${today}" /></label>
        <select id="att-class" aria-label="筛选班级"><option value="">全部班级</option>${options}</select>
        <button class="btn" id="att-go">查询</button>
        <button class="btn btn-danger" id="att-clear">🗑️ 清除记录</button>
      </div>
      <p class="att-help">只显示老师开启过的轮次。未开启、已清除的轮次不会产生缺勤；旧登录记录仅保留为下方审计流水。跨天轮次归属开始日。</p>
      <div class="att-table"><table><thead><tr><th>班级</th><th>开始</th><th>计划时长</th><th>状态</th><th>应到</th><th>出勤</th><th>未到/缺勤</th><th>备注</th><th>操作</th></tr></thead><tbody id="att-rounds"></tbody></table></div>
      <div class="pagination" id="att-pager"></div>
    </div>
    <div class="card" id="att-detail-card">
      <div class="toolbar"><h2 id="att-detail-title">考勤明细</h2>
        <label>排序 <select id="att-sort">${sortOptions}</select></label>
        <select id="att-order" aria-label="排序方向"><option value="asc">从小到大 / 升序</option><option value="desc">从大到小 / 降序</option></select>
        <select id="att-filter" aria-label="出勤状态"><option value="">全部学生</option><option>出勤</option><option>未到</option><option>缺勤</option></select>
        <button class="btn btn-secondary" id="att-single-export" disabled>导出当前轮次</button>
      </div>
      <div id="att-summary"></div>
      <div class="att-table"><table><thead><tr><th>学号</th><th>姓名</th><th>状态</th><th>首次到课</th><th>最后在线</th><th>来源</th><th>IP</th><th>机器名</th></tr></thead><tbody id="att-tbody"><tr><td colspan="8">请选择一个轮次</td></tr></tbody></table></div>
      <p class="att-help">默认按IP数值升序（.2在.10前），支持机器名自然排序（PC-2在PC-10前）；未知IP/机器名始终放最后。机器名来自服务器反向DNS，解析不到时显示“—”。</p>
    </div>
    <div class="card">
      <div class="toolbar"><h2>📤 导出考勤结果</h2>
        <select id="att-exp-class" aria-label="导出班级"><option value="">请选择班级</option>${options}</select>
        <label>从 <input type="datetime-local" id="att-start" value="${today}T00:00" /></label>
        <label>至 <input type="datetime-local" id="att-end" value="${tomorrow}T00:00" /></label>
        <button class="btn btn-primary" id="att-export">导出 Excel</button>
      </div>
      <p class="att-help">按轮次开始时间筛选，起点包含、终点不含；使用服务器本地时间，最长93天。明细沿用上方排序；汇总按轮次计数，进行中未到不算缺勤。</p>
    </div>
    <div class="card"><div class="toolbar"><h2>🧾 登录流水</h2>
      <input id="lg-q" placeholder="学号/姓名/IP/机器名" /><button class="btn" id="lg-go">查询</button></div>
      <div class="att-table"><table><thead><tr><th>登录时间</th><th>班级</th><th>学号</th><th>姓名</th><th>IP</th><th>机器名</th><th>浏览器</th></tr></thead><tbody id="lg-tbody"></tbody></table></div>
      <div class="pagination" id="lg-pager"></div>
    </div>`;
  const el = id => c.querySelector('#' + id);
  let selected = '', page = 1, rows = [], detailSeq = 0, listSeq = 0, timer = null;
  const sorting = () => ({sort_by: el('att-sort').value, order: el('att-order').value});
  const tag = status => `<span class="tag ${status === '出勤' ? 'tag-success' : status === '未到' ? 'tag-warning' : 'tag-danger'}">${status}</span>`;
  const renderRows = () => {
    const filtered = rows.filter(r => !el('att-filter').value || r.status === el('att-filter').value);
    el('att-tbody').innerHTML = filtered.map(r => `<tr class="${r.status === '缺勤' ? 'att-absent' : ''}">
      <td>${escapeHtml(r.student_id)}</td><td>${escapeHtml(r.name)}</td><td>${tag(r.status)}</td>
      <td>${escapeHtml(r.first_seen_at || '—')}</td><td>${escapeHtml(r.last_seen_at || '—')}</td><td>${escapeHtml(r.source)}</td>
      <td>${escapeHtml(r.ip || '—')}</td><td>${escapeHtml(r.hostname || '—')}</td></tr>`).join('') || '<tr><td colspan="8">暂无符合条件的学生</td></tr>';
  };
  const clearDetails = () => {
    selected = ''; rows = []; ++detailSeq;
    el('att-detail-title').textContent = '考勤明细'; el('att-summary').textContent = '';
    el('att-single-export').disabled = true;
    el('att-tbody').innerHTML = '<tr><td colspan="8">暂无轮次，请先开始考勤</td></tr>';
  };
  const loadDetails = async id => {
    const seq = ++detailSeq;
    selected = id;
    if (!id) { clearDetails(); return; }
    try {
      const result = await api(`/admin/attendance/sessions/${id}?` + new URLSearchParams(sorting()));
      if (!alive() || seq !== detailSeq || selected !== id) return;
      rows = result.items;
      const s = result.session, n = result.summary;
      el('att-detail-title').textContent = `${s.class_name} · ${s.started_at}`;
      el('att-summary').textContent = `应到 ${n.total}　出勤 ${n.present}　未到 ${n.pending}　缺勤 ${n.absent}　${s.active ? '进行中' : '已结束'}`;
      el('att-single-export').disabled = false;
      renderRows();
    } catch (e) { if (alive() && seq === detailSeq) { clearDetails(); toast(e.message, 'error'); } }
  };
  const exportOne = id => downloadFile('/admin/attendance/sessions/export?' + new URLSearchParams({session_id: id, ...sorting()}), '轮次考勤.xlsx');
  const finish = id => confirmDlg('提前结束本轮考勤？结束后不再计入新到课记录。', async () => {
    await api(`/admin/attendance/sessions/${id}/end`, {method: 'POST'});
    if (alive()) { toast('考勤已结束'); await loadRounds(page); }
  });
  const remove = id => confirmDlg('删除本轮考勤及全部到课记录？建议先导出。此操作不可恢复。', async () => {
    await api(`/admin/attendance/sessions/${id}`, {method: 'DELETE'});
    if (alive()) { if (selected === id) clearDetails(); await loadRounds(1); }
  });
  const loadRounds = async (nextPage = 1) => {
    page = nextPage;
    const seq = ++listSeq;
    clearTimeout(timer);
    const p = new URLSearchParams({start: el('att-from').value, end: el('att-to').value, page, page_size: 20});
    if (el('att-class').value) p.set('class_id', el('att-class').value);
    const activeParams = new URLSearchParams({active_only: true, page_size: 100});
    if (el('att-class').value) activeParams.set('class_id', el('att-class').value);
    try {
      const [list, active] = await Promise.all([api('/admin/attendance/sessions?' + p), api('/admin/attendance/sessions?' + activeParams)]);
      if (!alive() || seq !== listSeq) return;
      el('att-active').innerHTML = active.items.map(s => `<div class="att-active-row">${escapeHtml(s.class_name)} · 剩余约 ${Math.ceil(s.remaining_seconds / 60)} 分钟 <button class="btn btn-sm btn-warning" data-end="${s.id}">结束考勤</button></div>`).join('');
      el('att-rounds').innerHTML = list.items.map(s => `<tr><td>${escapeHtml(s.class_name)}</td><td>${escapeHtml(s.started_at)}</td><td>${s.duration_minutes} 分钟</td>
        <td>${s.active ? '进行中' : '已结束'}</td><td>${s.total_students}</td><td>${s.present}</td><td>${s.active ? s.pending + ' 未到' : s.absent + ' 缺勤'}</td><td>${escapeHtml(s.note)}</td>
        <td class="att-actions"><button class="btn btn-sm btn-secondary" data-detail="${s.id}">查看明细</button><button class="btn btn-sm btn-secondary" data-export="${s.id}">导出</button>
        ${s.active ? `<button class="btn btn-sm btn-warning" data-end="${s.id}">结束</button>` : ''}<button class="btn btn-sm btn-danger" data-remove="${s.id}">删除轮次</button></td></tr>`).join('') || '<tr><td colspan="9">暂无考勤轮次</td></tr>';
      c.querySelectorAll('[data-detail]').forEach(b => b.onclick = () => loadDetails(b.dataset.detail));
      c.querySelectorAll('[data-export]').forEach(b => b.onclick = () => exportOne(b.dataset.export));
      c.querySelectorAll('[data-end]').forEach(b => b.onclick = () => finish(b.dataset.end));
      c.querySelectorAll('[data-remove]').forEach(b => b.onclick = () => remove(b.dataset.remove));
      const pages = Math.max(1, Math.ceil(list.total / list.page_size));
      el('att-pager').innerHTML = `<button id="att-prev" ${page <= 1 ? 'disabled' : ''}>上一页</button><span>${page} / ${pages}（${list.total}轮）</span><button id="att-next" ${page >= pages ? 'disabled' : ''}>下一页</button>`;
      el('att-prev').onclick = () => loadRounds(page - 1); el('att-next').onclick = () => loadRounds(page + 1);
      if (!list.items.length) clearDetails();
      else await loadDetails(list.items.some(s => s.id === selected) ? selected : list.items[0].id);
      if (active.items.length && alive()) timer = setTimeout(() => { if (alive()) loadRounds(page); }, 15000);
    } catch (e) { if (alive() && seq === listSeq) toast(e.message, 'error'); }
  };
  el('att-duration').onchange = () => { el('att-custom-duration').style.display = el('att-duration').value === 'custom' ? '' : 'none'; };
  el('att-begin').onclick = async () => {
    const cid = el('att-new-class').value;
    const duration = Number(el('att-duration').value === 'custom' ? el('att-custom-duration').value : el('att-duration').value);
    if (!cid) return toast('请选择班级', 'warn');
    if (!Number.isInteger(duration) || duration < 1 || duration > 720) return toast('时长须为1–720分钟', 'warn');
    const btn = el('att-begin'); btn.disabled = true;
    try {
      const previous = await api('/admin/attendance/sessions?' + new URLSearchParams({class_id: cid, start: today, end: today, page_size: 1}));
      if (!alive()) return;
      const begin = async () => {
        btn.disabled = true;
        try {
          const r = await api('/admin/attendance/sessions', {method: 'POST', body: JSON.stringify({class_id: cid, duration_minutes: duration, note: el('att-note').value})});
          if (!alive()) return;
          selected = r.session.id; el('att-class').value = cid; el('att-exp-class').value = cid;
          el('att-from').value = r.session.date; el('att-to').value = r.session.date;
          toast(`已开始考勤，${r.seeded}名在线学生计入`); await loadRounds(1);
        } finally { if (alive()) btn.disabled = false; }
      };
      const last = previous.items[0];
      if (last && (last.active || Date.now() - new Date(last.effective_end.replace(' ', 'T')).getTime() < 1800000)) {
        confirmDlg(last.active ? '该班仍在考勤中，开始新轮将结束上一轮。继续？' : '该班30分钟内已有考勤结束，确定再开一轮？', begin);
      } else await begin();
    } catch (e) { if (alive()) toast(e.message, 'error'); }
    finally { if (alive()) btn.disabled = false; }
  };
  const loadLogins = async (p = 1) => {
    const query = new URLSearchParams({page: p, page_size: 20, keyword: el('lg-q').value.trim()});
    if (el('att-class').value) query.set('class_id', el('att-class').value);
    try {
      const r = await api('/admin/attendance/logins?' + query);
      if (!alive()) return;
      el('lg-tbody').innerHTML = r.items.map(x => `<tr>${['login_at','class_name','student_id','name','ip','hostname','user_agent'].map(k => `<td>${escapeHtml(x[k] || '')}</td>`).join('')}</tr>`).join('') || '<tr><td colspan="7">暂无登录流水</td></tr>';
      el('lg-pager').innerHTML = `<button id="lg-prev" ${p <= 1 ? 'disabled' : ''}>上一页</button><span>${p} / ${Math.max(1, Math.ceil(r.total / r.page_size))}</span><button id="lg-next" ${p * r.page_size >= r.total ? 'disabled' : ''}>下一页</button>`;
      el('lg-prev').onclick = () => loadLogins(p - 1); el('lg-next').onclick = () => loadLogins(p + 1);
    } catch (e) { if (alive()) toast(e.message, 'error'); }
  };
  el('att-go').onclick = () => { loadRounds(1); loadLogins(1); };
  el('lg-go').onclick = () => loadLogins(1);
  el('att-sort').onchange = el('att-order').onchange = () => { if (selected) loadDetails(selected); };
  el('att-filter').onchange = renderRows;
  el('att-single-export').onclick = () => { if (selected) exportOne(selected); };
  el('att-export').onclick = () => {
    const cid = el('att-exp-class').value;
    if (!cid || !el('att-start').value || !el('att-end').value) return toast('请选择班级与起止时间', 'warn');
    downloadFile('/admin/attendance/sessions/export?' + new URLSearchParams({class_id: cid, start: el('att-start').value, end: el('att-end').value, ...sorting()}), '轮次考勤.xlsx');
  };
  el('att-clear').onclick = () => modal('清除考勤轮次', `
    <div class="form-group"><label>范围</label><select id="clr-mode"><option value="before">指定日期之前（不含该日）</option><option value="all">全部日期</option></select></div>
    <div class="form-group"><label>日期</label><input type="date" id="clr-date" value="${today}" /></div>
    <div class="form-group"><label>班级</label><select id="clr-class"><option value="">全部班级</option>${options}</select></div>
    <label><input type="checkbox" id="clr-logins" /> 同时清除登录流水（默认保留）</label>
    <p class="att-help">删除轮次及到课记录后不会再自动生成缺勤。此操作不可恢复，请先导出。</p>`, async bodyEl => {
    const mode = bodyEl.querySelector('#clr-mode').value;
    const body = {logins: bodyEl.querySelector('#clr-logins').checked};
    if (mode === 'before') {
      body.before = bodyEl.querySelector('#clr-date').value;
      if (!body.before) { toast('请选择日期', 'warn'); return false; }
    } else body.all = true;
    if (bodyEl.querySelector('#clr-class').value) body.class_id = bodyEl.querySelector('#clr-class').value;
    const r = await api('/admin/attendance/clear', {method: 'POST', body: JSON.stringify(body)});
    if (alive()) { clearDetails(); toast(`已清除 ${r.deleted_sessions} 轮考勤、${r.deleted_records} 条到课记录`); await loadRounds(1); await loadLogins(1); }
  }, {danger: true, okText: '确认清除'});
  await loadRounds(1);
  if (alive()) loadLogins(1);
}

async function tabModels(c) {
  const myGen = _adminTabGen;
  const all = await api('/admin/models');
  if (_adminTabGen !== myGen) return;
  const group = (t, chinese) => all.filter(m => m.model_type === t && m.is_chinese === chinese);
  const tagColors = { chat: 'tag-success', code: 'tag-info', image: 'tag-warning', video: 'tag-danger', audio: 'tag-purple' };
  const renderRow = m => `
    <tr>
      <td><input type="checkbox" data-sel="${m.id}" data-section-row="${m.model_type}-${m.is_chinese ? 'cn' : 'intl'}" style="margin-right:8px;" /></td>
      <td><code>${escapeHtml(m.model_id)}</code>${m.upstream_model_id && m.upstream_model_id !== m.model_id ? `<div style="font-size:10px;color:#9ca3af;">上游：<code>${escapeHtml(m.upstream_model_id)}</code></div>` : ''}</td>
      <td>${escapeHtml(m.model_name)} ${m.is_chinese ? '🇨🇳' : ''} ${m.has_custom_api ? '<span style="font-size:10px;color:#6b7280;margin-left:4px;" title="使用自定义API配置">🔧</span>' : ''}</td>
      <td>${escapeHtml(m.provider)}</td>
      <td><span class="tag ${tagColors[m.model_type]||'tag-success'}">${m.model_type}${m.api_format && m.api_format !== 'openai' ? ' / ' + escapeHtml(m.api_format) : ''}</span>${m.client_profile ? ` <span class="tag tag-info" title="客户端标识">${escapeHtml(m.client_profile)}</span>` : ''}</td>
      <td>${m.max_tokens != null ? `<code>${m.max_tokens}</code>` : '<span style="color:#9ca3af;">上游默认</span>'}</td>
      <td><label class="switch"><input type="checkbox" ${m.is_active?'checked':''} data-toggle="${m.id}" /><span class="slider"></span></label></td>
      <td>
        <button class="btn btn-sm btn-secondary" data-edit="${m.id}">编辑</button>
        ${['chat', 'code', 'image'].includes(m.model_type) ? `<button class="btn btn-sm btn-secondary" data-test="${m.id}" title="${m.model_type === 'image' ? '真实生成一张小图测试上游连通性（消耗上游少量额度）' : '发送极短请求测试上游连通性'}">测试</button>` : ''}
        <button class="btn btn-sm btn-danger" data-del="${m.id}">删除</button>
      </td>
    </tr>`;

  const typeLabels = { chat: '💬 通用对话', code: '💻 编程辅助', image: '🎨 图像模型', video: '🎬 视频模型', audio: '🎵 音频模型' };
  let tablesHtml = '';
  let first = true;
  ['chat','code','image','video','audio'].forEach(type => {
    tablesHtml += `<h3 style="margin:${first?12:18}px 0 6px;">${typeLabels[type]}</h3>`;
    first = false;
    // 国内模型
    tablesHtml += `<h4 style="margin:10px 0 4px;color:#374151;">🇨🇳 国内模型 <label style="font-weight:normal;cursor:pointer;margin-left:12px;font-size:13px;color:#6b7280;"><input type="checkbox" class="sel-section" data-section="${type}-cn" /> 全选</label></h4>
      <table style="margin-bottom:14px;"><thead><tr><th></th><th>模型 ID</th><th>显示名</th><th>厂商</th><th>类型</th><th>输出</th><th>启用</th><th>操作</th></tr></thead>
        <tbody>${group(type, true).map(renderRow).join('') || '<tr><td colspan="8" style="color:#6b7280;">暂无</td></tr>'}</tbody></table>`;
    // 国外模型
    tablesHtml += `<h4 style="margin:10px 0 4px;color:#374151;">🌍 国外模型 <label style="font-weight:normal;cursor:pointer;margin-left:12px;font-size:13px;color:#6b7280;"><input type="checkbox" class="sel-section" data-section="${type}-intl" /> 全选</label></h4>
      <table style="margin-bottom:14px;"><thead><tr><th></th><th>模型 ID</th><th>显示名</th><th>厂商</th><th>类型</th><th>输出</th><th>启用</th><th>操作</th></tr></thead>
        <tbody>${group(type, false).map(renderRow).join('') || '<tr><td colspan="8" style="color:#6b7280;">暂无</td></tr>'}</tbody></table>`;
  });

  c.innerHTML = `
    <div class="card">
      <div class="toolbar"><h2>🤖 模型管理</h2><div style="flex:1;"></div>
        <button class="btn btn-primary" id="sync-models">🔄 从聚合器同步</button>
        <button class="btn btn-success" id="batch-enable">✅ 批量授权</button>
        <button class="btn btn-warning" id="batch-disable">⛔ 批量关闭</button>
        <button class="btn btn-warning" id="disable-embedding">🚫 停用Embedding</button>
        <button class="btn btn-danger" id="batch-delete">🗑️ 批量删除</button>
        <button class="btn btn-secondary" id="add-model">+ 添加模型</button>
      </div>
      ${tablesHtml}
    </div>`;

  // 全选功能：每个 section（国内/国外）独立全选
  c.querySelectorAll('.sel-section').forEach(header => {
    const section = header.dataset.section;
    const checkboxes = c.querySelectorAll(`input[data-section-row="${section}"]`);
    if (checkboxes.length === 0) { header.disabled = true; header.parentElement.style.color = '#d1d5db'; return; }
    header.onclick = (e) => {
      checkboxes.forEach(cb => cb.checked = e.target.checked);
    };
    checkboxes.forEach(cb => {
      cb.onclick = () => {
        const allChecked = Array.from(checkboxes).every(c => c.checked);
        const anyChecked = Array.from(checkboxes).some(c => c.checked);
        header.checked = allChecked;
        header.indeterminate = !allChecked && anyChecked;
      };
    });
  });

  $('#sync-models').onclick = async () => {
    try {
      const r = await api('/admin/models/sync', { method: 'POST' });
      if (r.added > 0) {
        toast(`同步完成：新增 ${r.added} 个模型（默认停用，需授权后学生可见），更新 ${r.updated}，共 ${r.total} 个模型`);
      } else {
        toast(`同步完成：新增 ${r.added}, 更新 ${r.updated}, 共 ${r.total} 个模型`);
      }
      loadAdminTab('models');
    } catch (e) {
      toast(e.message || '同步失败', 'error');
    }
  };
  const getSelectedIds = () => Array.from(c.querySelectorAll('input[data-sel]:checked')).map(el => el.dataset.sel);

  const batchToggle = async (isActive, label) => {
    const selected = getSelectedIds();
    if (selected.length === 0) return toast('请先选择模型', 'warn');
    try {
      const r = await api('/admin/models/batch-toggle', { method: 'POST', body: JSON.stringify({ model_ids: selected, is_active: isActive }) });
      toast(`${label}成功：${r.toggled} / ${r.total} 个模型`);
      loadAdminTab('models');
    } catch (e) {
      toast(e.message || `${label}失败`, 'error');
    }
  };

  $('#batch-enable').onclick = () => batchToggle(true, '批量授权');
  $('#batch-disable').onclick = () => batchToggle(false, '批量关闭');

  $('#disable-embedding').onclick = () => {
    confirmDlg('确定要停用所有 embedding 模型吗？\n\n这些模型通常用于文本向量计算，不适合学生直接对话使用。', async () => {
      try {
        const r = await api('/admin/models/disable-embedding', { method: 'POST' });
        toast(r.message || `已停用 ${r.disabled} 个 embedding 模型`);
        loadAdminTab('models');
      } catch (e) {
        toast(e.message || '停用失败', 'error');
      }
    });
  };

  $('#batch-delete').onclick = () => {
    const selected = getSelectedIds();
    if (selected.length === 0) return toast('请先选择要删除的模型', 'warn');
    confirmDlg(`确定要删除选中的 ${selected.length} 个模型吗？`, async () => {
      try {
        const r = await api('/admin/models/batch-delete', { method: 'POST', body: JSON.stringify({ model_ids: selected }) });
        toast(`已删除 ${r.deleted} / ${r.total} 个模型`);
        loadAdminTab('models');
      } catch (e) {
        toast(e.message || '删除失败', 'error');
      }
    });
  };
  $('#add-model').onclick = () => modelForm({});
  // 终审十七批（P3）：启用开关补 try/catch + 状态回滚——原裸调用失败时无任何
  // 提示，复选框停留在翻转后的状态与服务端不一致，刷新后才暴露
  c.querySelectorAll('[data-toggle]').forEach(el => el.onchange = async () => {
    const want = el.checked;
    try {
      await api(`/admin/models/${el.dataset.toggle}/toggle?is_active=${want}`, { method: 'PUT' });
      toast('已更新');
    } catch (e) {
      el.checked = !want;
      toast(e.message || '更新失败', 'error');
    }
  });
  c.querySelectorAll('[data-test]').forEach(b => b.onclick = async () => {
    const orig = b.textContent; b.disabled = true; b.textContent = '测试中…';
    try {
      const tc = new AbortController(); const tt = setTimeout(() => tc.abort(), 130000);
      const r = await api(`/admin/models/${b.dataset.test}/test`, { method: 'POST', signal: tc.signal }).finally(() => clearTimeout(tt));
      if (_adminTabGen !== myGen || !b.isConnected) return;
      const rows = r.results.map(x => `<tr><td>${x.format === 'anthropic' ? 'Anthropic' : 'OpenAI'}</td><td>${x.ok ? '<span class="tag tag-success">成功</span>' : '<span class="tag tag-danger">失败</span>'}</td><td>${x.status || '-'}</td><td>${x.latency_ms != null ? x.latency_ms + ' ms' : '-'}</td><td style="font-size:11px;word-break:break-all;">${escapeHtml(x.url)}</td><td style="font-size:11px;word-break:break-all;max-width:260px;">${escapeHtml(x.detail || '')}</td></tr>`).join('');
      modal(`连通性测试：${escapeHtml(r.model_id)}`, `<table><thead><tr><th>协议</th><th>结果</th><th>HTTP</th><th>耗时</th><th>地址</th><th>详情</th></tr></thead><tbody>${rows}</tbody></table>
        <p style="margin-top:12px;font-weight:600;color:${r.ok ? '#059669' : '#b45309'};">${escapeHtml(r.suggestion)}</p>`, null, { okText: '关闭', hideCancel: true });
    } catch (e) { toast(e.message || '测试失败', 'error'); }
    finally { b.disabled = false; b.textContent = orig; }
  });
  c.querySelectorAll('[data-edit]').forEach(b => b.onclick = () => modelForm(all.find(x => x.id == b.dataset.edit)));
  c.querySelectorAll('[data-del]').forEach(b => b.onclick = () => confirmDlg('删除该模型？', async () => { await api(`/admin/models/${b.dataset.del}`, { method: 'DELETE' }); toast('已删除'); loadAdminTab('models'); }));
}
function modelForm(m) {
  const isEdit = !!m.id;
  const hasCustomApi = m.has_custom_api || m.api_key || m.api_url;
  const typeIcons = { chat: '💬', code: '💻', image: '🎨', video: '🎬', audio: '🎵' };
  const typeLabels = { chat: '对话模型', code: '编程模型', image: '图像模型', video: '视频模型', audio: '音频模型' };
  
  modal(isEdit ? '编辑模型' : '添加模型', `
    <style>
      .model-form { max-width: 520px; }
      .model-form .form-section { background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:16px;margin-bottom:16px; }
      .model-form .form-section-title { font-size:14px;font-weight:600;color:#374151;margin-bottom:12px;display:flex;align-items:center;gap:8px; }
      .model-form .form-row { display:grid;grid-template-columns:1fr 1fr;gap:12px; }
      .model-form .form-row.single { grid-template-columns:1fr; }
      .model-form .input-group { position:relative; }
      .model-form .input-group input, .model-form .input-group select { width:100%;padding:10px 12px;border:1px solid #d1d5db;border-radius:6px;font-size:13px;transition:border-color 0.2s; }
      .model-form .input-group input:focus, .model-form .input-group select:focus { border-color:#3b82f6;outline:none;box-shadow:0 0 0 3px rgba(59,130,246,0.1); }
      .model-form .input-group label { display:block;font-size:12px;color:#6b7280;margin-bottom:4px;font-weight:500; }
      /* V5.3 补：勾选框行（1M 上下文 / 完整URL）——.input-group input 的通配规则会把
         checkbox 撑成 100% 宽的大输入框，导致选框与文字错位；此处恢复原生尺寸并对齐 */
      .model-form .input-group label input[type="checkbox"] { width:16px;height:16px;padding:0;border:none;border-radius:0;flex:0 0 auto;margin:0;accent-color:#3b82f6; }
      .model-form .type-select { display:flex;gap:8px;margin-top:4px; }
      .model-form .type-btn { flex:1;padding:8px 12px;border:1px solid #e5e7eb;border-radius:6px;background:#fff;cursor:pointer;text-align:center;font-size:12px;transition:all 0.2s; }
      .model-form .type-btn:hover { background:#f3f4f6; }
      .model-form .type-btn.active { border-color:#3b82f6;background:#eff6ff;color:#2563eb; }
      .model-form .api-toggle { display:flex;align-items:center;gap:12px;padding:12px;background:#fff;border:1px solid #e5e7eb;border-radius:6px;margin-top:8px; }
      .model-form .api-toggle input[type="checkbox"] { accent-color:#3b82f6;width:18px;height:18px; }
      .model-form .api-fields { margin-top:12px;padding-top:12px;border-top:1px solid #e5e7eb; }
      .model-form .notice { background:#fffbeb;border:1px solid #fde68a;border-radius:6px;padding:12px;font-size:12px;color:#92400e;line-height:1.6; }
    </style>
    <div class="model-form">
      ${!isEdit ? '<div class="notice" style="margin-bottom:16px;">💡 新添加的模型默认停用，保存后需在模型列表中点击「批量授权」按钮，学生才能看到并使用该模型。</div>' : ''}
      
      <div class="form-section">
        <div class="form-section-title">📋 基本信息</div>
        <div class="form-row">
          <div class="input-group">
            <label>模型 ID *</label>
            <input id="m-mid" value="${escapeHtml(m.model_id||'')}" placeholder="例如 gpt-4o、deepseek-flash" />
          </div>
          <div class="input-group">
            <label>显示名称 *</label>
            <input id="m-mname" value="${escapeHtml(m.model_name||'')}" placeholder="例如 GPT-4o" />
          </div>
        </div>
        <div class="form-row single" style="margin-top:12px;">
          <div class="input-group">
            <label>上游模型 ID（可选，同名模型跨厂商时使用）</label>
            <input id="m-upmid" value="${escapeHtml(m.upstream_model_id||'')}" placeholder="真实发给上游的模型名，例如 deepseek-v3" />
            <div style="font-size:11px;color:#9ca3af;margin-top:4px;">
              平台内「模型 ID」必须唯一；若两家厂商都提供 <code>deepseek-v3</code>，可把模型 ID 设为
              <code>deepseek-v3@厂商A</code>，此处填 <code>deepseek-v3</code>。留空则与模型 ID 相同。
            </div>
          </div>
        </div>
        <div class="form-row single">
          <div class="input-group">
            <label>厂商 / 提供商</label>
            <input id="m-mp" value="${escapeHtml(m.provider||'')}" placeholder="例如 OpenAI、DeepSeek" />
          </div>
        </div>
        <div class="input-group">
          <label>模型类型</label>
          <div class="type-select">
            <!-- 修复（P3）：type-btn 选择器限定弹窗作用域（this.closest('.modal')）——原全局
                 document.querySelectorAll 会误伤页面上其他 model-form 弹窗的同名按钮；
                 无弹窗根时回退全局 -->
            ${['chat','code','image','video','audio'].map(t => `
              <div class="type-btn ${m.model_type===t?'active':''}" data-type="${t}" onclick="const _tBtnRoot=this.closest('.modal');(_tBtnRoot||document).querySelectorAll('.type-btn').forEach(b=>b.classList.remove('active'));this.classList.add('active');document.getElementById('m-mt').value='${t}';">
                ${typeIcons[t]} ${typeLabels[t]}
              </div>
            `).join('')}
          </div>
          <input type="hidden" id="m-mt" value="${m.model_type||'chat'}" />
        </div>
        <div class="form-row single" style="margin-top:12px;">
          <div class="input-group">
            <label>API 协议格式</label>
            <select id="m-af">
              ${[
                ['openai', 'OpenAI 兼容格式（最常用；对话/编程/DALL·E/gpt-image 等）'],
                ['anthropic', 'Anthropic 兼容格式（Claude；Claude Code 须选此项）'],
                ['openai_responses', 'OpenAI Responses API（/v1/responses 全兼容端点，如 SenseNova）'],
                ['minimax_music', '音频 · MiniMax Music（音乐生成）'],
                ['openai_asr', '音频 · OpenAI 兼容语音识别（/audio/transcriptions）'],
                ['openai_tts', '音频 · OpenAI 兼容语音合成（/audio/speech）'],
                ['minimax_asr', '音频 · MiniMax 语音识别（asr-1.0）'],
                ['minimax_tts', '音频 · MiniMax 语音合成（speech-2.8）'],
                ['deepseek_asr', '音频 · DeepSeek 语音识别（/v1/tools/asr）'],
                ['deepseek_tts', '音频 · DeepSeek 语音合成（/v1/tools/tts）'],
                ['tencent_asr', '音频 · 腾讯云一句话识别'],
                ['tencent_tts', '音频 · 腾讯云语音合成'],
                ['ali_asr', '音频 · 阿里百炼语音识别（Qwen-ASR）'],
                ['ali_tts', '音频 · 阿里百炼语音合成（CosyVoice）'],
                ['volc_asr', '音频 · 火山引擎语音识别'],
                ['volc_tts', '音频 · 火山引擎语音合成'],
                ['iflytek_asr', '音频 · 讯飞语音听写（一句话识别）'],
                ['iflytek_tts', '音频 · 讯飞在线语音合成'],
                ['agnes_image', '图像 · Agnes Image（2.0 / 2.1 / 2.5）'],
                ['seedream', '图像 · 火山方舟 Seedream（豆包）'],
                ['qwen_image', '图像 · 阿里百炼 通义万相 / Qwen-Image（DashScope）'],
                ['gemini_image', '图像 · Google Gemini 原生（Nano Banana 2 / Pro）'],
                ['chat_image', '图像 · 经 /chat/completions 出图（OpenRouter/聚合平台的 Nano Banana 等）'],
                ['grok_image', '图像 · xAI Grok Image'],
                ['agnes_video', '视频 · Agnes Video（旧版 /v1/videos）'],
                ['agnes_video_25', '视频 · Agnes Video 2.5 / 2.5 Flash'],
                ['openai_video', '视频 · OpenAI Sora 2'],
                ['kling', '视频 · 可灵 Kling'],
                ['seedance', '视频 · 火山方舟 Seedance'],
                ['wan_video', '视频 · 阿里百炼 通义万相 Wan'],
                ['minimax_video', '视频 · MiniMax 海螺 Hailuo（旧版 /v1）'],
                ['minimax_video_v2', '视频 · MiniMax H3（V2 /v2/video_generation）'],
                ['veo', '视频 · Google Veo（原生 predictLongRunning）'],
              ].map(([v, l]) => `<option value="${v}" ${(m.api_format || 'openai') === v ? 'selected' : ''}>${l}</option>`).join('')}
            </select>
          </div>
        </div>
        <div id="m-cred-hint" style="font-size:11px;color:#9ca3af;margin-top:6px;"></div>
        <div class="form-row single" id="m-1m-row" style="margin-top:8px;display:${(m.api_format||'openai')==='anthropic'?'':'none'};">
          <div class="input-group">
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer;">
              <input type="checkbox" id="m-1m-context" ${m.enable_1m_context?'checked':''} />
              启用 1M 上下文（仅 Anthropic 格式生效）
            </label>
            <div style="font-size:11px;color:#9ca3af;margin-top:4px;">部分中转站要求携带 anthropic-beta: context-1m-2025-08-07 才允许长上下文（否则报「1m上下文已经全量可用，请启用上下文后重试」）。勾选后自动附加该 beta，并与 Claude Code 预设值合并（不覆盖）。</div>
          </div>
        </div>
        <div class="form-row" style="margin-top:12px;">
          <div class="input-group">
            <label>客户端标识（第三方中转站兼容）</label>
            <select id="m-cp">
              ${[['', '无（默认）'], ['browser', '浏览器 UA'], ['claude_code', 'Claude Code 专用渠道'], ['codex', 'Codex 专用渠道']]
                .map(([v, l]) => `<option value="${v}" ${(m.client_profile || '') === v ? 'selected' : ''}>${l}</option>`).join('')}
            </select>
            <div style="font-size:11px;color:#9ca3af;margin-top:4px;">中转站提示「仅限 Claude Code / Codex 使用」或 401/403 时选择对应项，平台会附加该客户端的 User-Agent 与标识头。</div>
          </div>
          <div class="input-group">
            <label>自定义附加请求头（JSON，可选）</label>
            <textarea id="m-eh" rows="3" placeholder='{"User-Agent": "xxx", "X-Custom": "1"}' style="width:100%;font-family:Consolas,monospace;font-size:12px;border:1px solid #d1d5db;border-radius:6px;padding:6px;">${escapeHtml(m.extra_headers && Object.keys(m.extra_headers).length ? JSON.stringify(m.extra_headers) : '')}</textarea>
          </div>
        </div>
        <div class="form-row single" style="margin-top:12px;">
          <div class="input-group">
            <label>最大输出 tokens（可选）</label>
            <input id="m-max-tokens" type="number" min="0" step="1" value="${m.max_tokens ?? ''}" placeholder="留空则不限制；Anthropic 未填时使用兼容兜底" />
            <div style="font-size:11px;color:#9ca3af;margin-top:4px;">OpenAI 兼容格式留空时不向上游传 max_tokens；Anthropic 兼容格式如上游模型有明确输出上限，建议按该模型填写。</div>
          </div>
        </div>
      </div>
      
      <div class="form-section">
        <div class="form-section-title">🔑 API 配置（可选）</div>
        <div style="font-size:12px;color:#6b7280;margin-bottom:8px;">默认继承系统配置中的 API Key 和 Base URL。如需为该模型单独配置，请勾选下方选项。</div>
        <div class="api-toggle">
          <input type="checkbox" id="m-use-custom-api" ${hasCustomApi?'checked':''} />
          <label for="m-use-custom-api" style="font-size:13px;color:#374151;cursor:pointer;">使用自定义 API 配置</label>
        </div>
        <div class="api-fields" id="custom-api-fields" style="${hasCustomApi?'':'display:none;'}">
          <div class="form-row">
            <div class="input-group">
              <label>自定义 API Key</label>
              <input id="m-api-key" type="password" value="${isEdit ? '' : escapeHtml(m.api_key||'')}" placeholder="${isEdit ? '留空则不修改当前密钥' : '留空则继承系统配置'}" style="font-family:Consolas,monospace;font-size:12px;" />
            </div>
            <div class="input-group">
              <label>自定义 Base URL</label>
              <input id="m-api-url" value="${escapeHtml(m.api_url||'')}" placeholder="例如 https://api.example.com/v1" style="font-family:Consolas,monospace;font-size:12px;" />
            </div>
          </div>
          <div class="form-row single">
            <div class="input-group">
              <label style="display:flex;align-items:center;gap:6px;cursor:pointer;">
                <input type="checkbox" id="m-full-url" ${m.full_url?'checked':''} />
                完整URL（勾选后该地址原样使用，不再自动拼接 /v1/chat/completions 等路径）
              </label>
              <div style="font-size:11px;color:#9ca3af;margin-top:4px;">协议优先按 URL 后缀自动识别（/responses、/messages、/chat/completions、/audio/speech、/audio/transcriptions、/images/generations 等），无法识别时按上方「API 协议格式」；视频/通义万相等异步协议的轮询地址会从该完整 URL 自动反推。</div>
            </div>
          </div>
          <div style="font-size:11px;color:#9ca3af;margin-top:8px;">⚠️ 配置自定义 API 后，需要重启后端服务才能生效。</div>
        </div>
      </div>
    </div>`,
    async () => {
      const useCustomApi = document.getElementById('m-use-custom-api')?.checked;
      const customApiKeyRaw = useCustomApi ? ($('#m-api-key')?.value || '') : null;
      const customApiUrl = useCustomApi ? $('#m-api-url')?.value || null : null;
      const rawMaxTokens = ($('#m-max-tokens')?.value || '').trim();
      const maxTokens = rawMaxTokens === '' ? null : Number(rawMaxTokens);
      if (maxTokens !== null && (!Number.isInteger(maxTokens) || maxTokens < 0)) {
        toast('最大输出 tokens 必须为空或非负整数', 'warn');
        return false;
      }
      let extraHeaders = {};
      const ehRaw = ($('#m-eh')?.value || '').trim();
      if (ehRaw) {
        try { extraHeaders = JSON.parse(ehRaw); } catch { toast('自定义附加请求头不是合法 JSON', 'warn'); return false; }
        if (!extraHeaders || typeof extraHeaders !== 'object' || Array.isArray(extraHeaders)) { toast('自定义附加请求头必须是 JSON 对象', 'warn'); return false; }
      }
      const body = {
        model_id: $('#m-mid').value,
        upstream_model_id: ($('#m-upmid')?.value || '').trim() || null,
        model_name: $('#m-mname').value,
        provider: $('#m-mp').value,
        model_type: $('#m-mt').value,
        api_format: $('#m-af').value,
        api_url: customApiUrl,
        max_tokens: maxTokens,
        client_profile: $('#m-cp')?.value || '',
        extra_headers: extraHeaders,
        // V5.3：完整URL（原样使用，不再拼接路径）与 1M 上下文开关
        full_url: !!(useCustomApi && $('#m-full-url')?.checked),
        // 1M 仅 Anthropic 生效：按当前协议计算（隐藏状态下不得残留旧勾选）
        enable_1m_context: ($('#m-af')?.value === 'anthropic') && !!$('#m-1m-context')?.checked,
      };
      // 修复：编辑模式不回填脱敏密钥（契约审计 F2）。
      // 勾选自定义且输入了新值 → 提交新 Key；勾选但留空 → 不提交 api_key（保留原密钥）；
      // 未勾选 → 显式 null（清除自定义 Key，保持原行为）
      if (customApiKeyRaw === null) {
        body.api_key = null;
      } else if (customApiKeyRaw) {
        body.api_key = customApiKeyRaw;
      }
      
      if (!body.model_id || !body.model_name) {
        toast('请填写模型 ID 和显示名称', 'warn');
        return false;
      }
      
      if (isEdit) await api(`/admin/models/${m.id}`, { method: 'PUT', body: JSON.stringify(body) });
      else await api('/admin/models', { method: 'POST', body: JSON.stringify(body) });
      
      if (!isEdit) {
        toast('已添加（默认停用，需授权后学生可见）');
      } else {
        toast('已保存');
      }
      // V5.3 审查修复（P2）：先刷模型列表再弹"重启提醒"——原提醒分支 return false
      // 时不刷新列表，关闭提醒后仍显示旧数据
      loadAdminTab('models');

      if (customApiKeyRaw || customApiUrl) {
        modal('⚠️ 重要提醒', `
          <div style="background:#fffbeb;border:2px solid #f59e0b;border-radius:8px;padding:16px;margin-bottom:16px;">
            <div style="font-size:16px;font-weight:700;color:#b45309;margin-bottom:12px;">🔄 请重启后端服务</div>
            <div style="font-size:13px;color:#92400e;line-height:1.8;">
              您为模型「${escapeHtml(body.model_name)}」配置了 <b>自定义 API Key</b> 或 <b>自定义 API URL</b>。<br><br>
              这些配置在多个独立进程中使用，为确保所有进程都能正确使用新配置，请：<br>
              1. <b>退出当前程序或关闭后端服务</b><br>
              2. <b>重新启动后端服务</b><br><br>
              否则可能出现部分请求仍使用旧配置的情况。
            </div>
          </div>
        `, null, { okText: '我知道了', hideCancel: true });
        // 修复 M2：打开提醒弹窗后返回 false，避免外层 modal 关闭逻辑清空新弹窗
        return false;
      }
      loadAdminTab('models');
    });
  
  document.getElementById('m-use-custom-api')?.addEventListener('change', function() {
    const fields = document.getElementById('custom-api-fields');
    if (fields) fields.style.display = this.checked ? 'block' : 'none';
  });
  // V5.3：协议格式联动——1M 上下文勾选仅 Anthropic 显示；厂商音频凭证填写提示
  const _credHints = {
    openai_asr: 'OpenAI 兼容语音识别端点（/v1/audio/transcriptions）；API Key 留空则继承系统配置。',
    openai_tts: 'OpenAI 兼容语音合成端点（/v1/audio/speech）；API Key 留空则继承系统配置。',
    minimax_asr: 'MiniMax 语音识别：API Key 填 MiniMax API Key；Base URL 建议 https://api.minimax.cn/v1（国际站 https://api.minimax.io/v1）；模型 ID 用 asr-1.0。',
    minimax_tts: 'MiniMax 语音合成：API Key 填 MiniMax API Key；Base URL 建议 https://api.minimax.cn/v1；模型 ID 如 speech-2.8-hd。',
    deepseek_asr: 'DeepSeek 语音识别：API Key 填 DeepSeek API Key；Base URL 填 https://api.deepseek.com（自动拼接 /v1/tools/asr）；仅支持 WAV/Ogg Opus（≤8MB、≤120 秒）。',
    deepseek_tts: 'DeepSeek 语音合成：API Key 填 DeepSeek API Key；Base URL 填 https://api.deepseek.com（自动拼接 /v1/tools/tts）；音色 stella（女声）/ tide（男声），仅 WAV/PCM。',
    tencent_asr: '腾讯云一句话识别：API Key 填 JSON，如 {"secret_id":"AKID...","secret_key":"..."}；支持 wav/mp3/m4a/pcm（≤5MB、约 60 秒内）。',
    tencent_tts: '腾讯云语音合成：API Key 填 JSON，如 {"secret_id":"AKID...","secret_key":"..."}；音色（语音合成面板）填数字，如 101001。',
    ali_asr: '阿里百炼语音识别：API Key 填 DashScope API Key；推荐模型 qwen3-asr-flash。',
    ali_tts: '阿里百炼语音合成：API Key 填 DashScope API Key；音色如 longxiaochun_v2（CosyVoice）。',
    volc_asr: '火山引擎语音识别：API Key 填 JSON，如 {"app_id":"...","access_token":"..."}。',
    volc_tts: '火山引擎语音合成：API Key 填 JSON，如 {"app_id":"...","access_token":"..."}；音色如 BV700_streaming。',
    iflytek_asr: '讯飞一句话识别：API Key 填 JSON，如 {"app_id":"...","api_key":"...","api_secret":"..."}；仅支持 16kHz 单声道 WAV/PCM。',
    iflytek_tts: '讯飞在线合成：API Key 填 JSON，如 {"app_id":"...","api_key":"...","api_secret":"..."}；音色如 xiaoyan。',
    gemini_image: 'Gemini 原生图像（Nano Banana 2 / Pro）：API Key 填 Gemini API Key；Base URL 填 https://generativelanguage.googleapis.com/v1beta（或根地址，平台自动补 /v1beta/models/...:generateContent）；模型 ID 如 gemini-3.1-flash-image、gemini-3-pro-image。',
    veo: 'Google Veo：API Key 填 Gemini API Key；Base URL 填 https://generativelanguage.googleapis.com（或 /v1beta）；模型 ID 以官方最新视频模型列表为准（如 veo-3.1-generate-preview；Google 已提示 preview 型号将迁移）；仅支持 16:9/9:16，时长 4/6/8 秒（1080p 需 8 秒）。',
  };
  const _syncFormatUi = () => {
    const f = document.getElementById('m-af')?.value || 'openai';
    const row1m = document.getElementById('m-1m-row');
    if (row1m) row1m.style.display = f === 'anthropic' ? '' : 'none';
    // 1M 仅 anthropic 生效：切到其它协议时清除勾选，避免隐藏状态残留
    if (f !== 'anthropic') { const cb = document.getElementById('m-1m-context'); if (cb) cb.checked = false; }
    // V5.3 审查修复（P2）：音频/图像/视频协议自动切换模型类型——原实现需教师
    // 手动再点类型按钮，容易创建"chat 类型的 ASR 模型"导致学生端入口错误
    const _fmtType = (() => {
      if (['minimax_music', 'openai_asr', 'openai_tts', 'minimax_asr', 'minimax_tts',
           'deepseek_asr', 'deepseek_tts', 'tencent_asr', 'tencent_tts',
           'ali_asr', 'ali_tts', 'volc_asr', 'volc_tts', 'iflytek_asr', 'iflytek_tts'].includes(f)) return 'audio';
      if (['agnes_image', 'seedream', 'qwen_image', 'gemini_image', 'chat_image', 'grok_image'].includes(f)) return 'image';
      if (['agnes_video', 'agnes_video_25', 'openai_video', 'kling', 'seedance',
           'wan_video', 'minimax_video', 'minimax_video_v2', 'veo'].includes(f)) return 'video';
      return null;
    })();
    if (_fmtType) {
      const mt = document.getElementById('m-mt');
      if (mt) mt.value = _fmtType;
      document.querySelectorAll('#modal-root .type-btn').forEach(b => b.classList.toggle('active', b.dataset.type === _fmtType));
    }
    const hint = document.getElementById('m-cred-hint');
    if (hint) {
      let hintText = _credHints[f] || '';
      const mid = (document.getElementById('m-mid')?.value || '').toLowerCase();
      if (f === 'openai' && mid.includes('gemini')) {
        hintText = 'Google Gemini 对话/编程模型：协议选「OpenAI 兼容格式」；Base URL 填 https://generativelanguage.googleapis.com/v1beta/openai（或只填 https://generativelanguage.googleapis.com/v1beta / 根地址，平台自动补 /openai/chat/completions）；模型 ID 如 gemini-3.5-flash、gemini-3.1-pro-preview、gemini-3-flash-preview。OpenAI 兼容层不支持 /v1/responses，请不要选 Responses 协议。';
      }
      hint.textContent = hintText;
    }
  };
  document.getElementById('m-af')?.addEventListener('change', _syncFormatUi);
  document.getElementById('m-mid')?.addEventListener('input', _syncFormatUi);
  _syncFormatUi();
}

async function tabUsage(c) {
  const myGen = _adminTabGen;
  const classes = await api('/admin/classes');
  if (_adminTabGen !== myGen) return;
  c.innerHTML = `
    <div class="card">
      <div class="toolbar">
        <h2>📈 用量审计</h2>
        <select id="u-class"><option value="">全部班级</option>${classes.map(c=>`<option value="${c.id}">${escapeHtml(c.class_name)}</option>`).join('')}</select>
        <input id="u-model" placeholder="模型ID（可选）" />
        <input id="u-start" type="datetime-local" />
        <input id="u-end" type="datetime-local" />
        <button class="btn" id="u-go">查询</button>
        <button class="btn btn-secondary" id="u-export">导出</button>
        <button class="btn btn-danger" id="u-del">删除</button>
      </div>
      <div class="stat-grid" id="u-sum"></div>
      <h3 style="margin:8px 0;">班级用量对比</h3>
      <div style="position:relative;"><canvas id="u-bar" height="80"></canvas></div>
      <h3 style="margin:14px 0 8px;">明细</h3>
      <table><thead><tr><th>时间</th><th>姓名</th><th>班级</th><th>模型</th><th>输入</th><th>输出</th><th>合计</th><th>费用</th></tr></thead>
        <tbody id="u-body"></tbody></table>
      <div id="u-page"></div>
    </div>`;
  // 分页：每页 65 条（与网盘管理一致），翻页时保留当前筛选条件
  let currentPage = 1;
  const pageSize = 65;
  let loadGen = 0;  // 分页/筛选竞态防护
  async function load(resetPage) {
    if (resetPage) currentPage = 1;
    if (!$('#u-sum')) return;
    const gen = ++loadGen;
    const params = new URLSearchParams();
    if ($('#u-class').value) params.set('class_id', $('#u-class').value);
    if ($('#u-model').value) params.set('model', $('#u-model').value);
    if ($('#u-start').value) params.set('start', $('#u-start').value);
    if ($('#u-end').value) params.set('end', $('#u-end').value);
    params.set('page', currentPage);
    params.set('page_size', pageSize);
    try {
      // 修复：主统计接口此前无 try/catch——接口异常时页面停留空白且无任何提示；
      // 失败时在 #u-sum 渲染红色错误占位 + toast，不再静默
      const r = await api('/admin/usage/statistics?' + params.toString());
      if (gen !== loadGen || !$('#u-sum')) return;  // 过期响应丢弃
      const usum = $('#u-sum'); if (usum) usum.innerHTML = `
        <div class="stat-card"><div class="label">总请求</div><div class="value">${r.total}</div></div>
        <div class="stat-card"><div class="label">总 Token</div><div class="value">${Number(r.sum_total||0).toLocaleString()}</div></div>
        <div class="stat-card"><div class="label">总费用</div><div class="value">$${Number(r.sum_cost||0).toFixed(4)}</div></div>`;
      const ubody = $('#u-body'); if (ubody) ubody.innerHTML = r.items.map(x => `<tr>
        <td>${(x.created_at||'').replace('T',' ').slice(0,19)}</td>
        <td>${escapeHtml(x.name)}</td><td>${escapeHtml(x.class_name)}</td><td>${escapeHtml(x.model_name)}</td>
        <td>${x.prompt_tokens}</td><td>${x.completion_tokens}</td><td>${x.total_tokens}</td><td>$${Number(x.cost||0).toFixed(4)}</td>
      </tr>`).join('') || '<tr><td colspan="8" style="color:#6b7280;">暂无</td></tr>';
      // 分页控件（统计卡与班级图表为全筛选条件聚合，不受分页影响）
      const pages = Math.max(1, Math.ceil((r.total || 0) / pageSize));
      const ustart = (currentPage - 1) * pageSize + 1;
      const uend = Math.min(currentPage * pageSize, r.total);
      const upage = $('#u-page');
      if (upage) upage.innerHTML = `
        <div style="display:flex;align-items:center;gap:12px;font-size:13px;color:#6b7280;flex-wrap:wrap;margin-top:12px;">
          <span>共 <b>${r.total}</b> 条，当前显示 <b>${ustart}-${uend}</b></span>
          <div style="flex:1;"></div>
          <button class="btn btn-sm" id="u-page-prev" ${currentPage <= 1 ? 'disabled' : ''}>« 上一页</button>
          <span>第 <b>${currentPage}</b> / ${pages} 页</span>
          <button class="btn btn-sm" id="u-page-next" ${currentPage >= pages ? 'disabled' : ''}>下一页 »</button>
        </div>`;
      const upv = $('#u-page-prev'); if (upv) upv.onclick = () => { if (currentPage > 1) { currentPage--; load(); } };
      const unx = $('#u-page-next'); if (unx) unx.onclick = () => { currentPage++; load(); };
    } catch (e) {
      // 修复：统计/明细接口失败不再静默——#u-sum 渲染红色错误占位 + toast
      if (gen !== loadGen) return;  // 过期错误丢弃，避免覆盖新请求的结果
      const usum = $('#u-sum');
      if (usum) usum.innerHTML = `<div style="color:red;padding:12px">加载失败：${escapeHtml(e.message)}</div>`;
      toast(e.message || '加载失败', 'error');
    }
    try {
      const bar = await api('/admin/usage/by-class');
      const canvas = $('#u-bar');
      if (!canvas) return;
      // 修复：图表重绘成功后移除上次失败插入的错误占位（该占位在 canvas 父容器内，
      // 不影响 canvas 本体；若不移除，错误提示会残留到下一次成功渲染）
      canvas.parentElement?.querySelectorAll('.u-bar-error').forEach(e => e.remove());
      if (window.__loadChartJS) {
        await window.__loadChartJS();
        const oldBar = Chart.getChart(canvas);
        // V4.4.6（性能）：canvas 常驻（不随筛选重建），复用实例更新数据——
        // 此前每次筛选销毁重建（闪烁 + 重复初始化开销）
        if (oldBar && bar && bar.length > 0) {
          oldBar.data.labels = bar.map(b => b.class_name || '(未命名)');
          oldBar.data.datasets[0].data = bar.map(b => b.total_tokens);
          oldBar.update();
        } else {
          if (oldBar) oldBar.destroy();
          if (bar && bar.length > 0) {
            new Chart(canvas, {
              type: 'bar',
              data: { labels: bar.map(b => b.class_name || '(未命名)'), datasets: [{ label: 'Tokens', data: bar.map(b => b.total_tokens), backgroundColor: '#4f46e5' }] },
              options: { responsive: true, plugins: { legend: { display: false } } },
            });
          }
        }
      }
    } catch (e) {
      // V4.4.6（P1）：此前静默吞掉——Chart.js 加载失败或绘图异常时页面无任何
      // 提示，统计页只剩空 div。给容器加错误占位 + toast
      console.error('Chart error:', e);
      const _bar = $('#u-bar');
      if (_bar) {
        // 修复：canvas 的 innerHTML 只是 fallback 内容，浏览器不会显示——
        // 改为在父容器（position:relative 的 #u-bar 外层 div）内插入兄弟错误节点；
        // 保留 canvas 本体，后续筛选/翻页可正常重绘
        const wrap = _bar.parentElement;
        let errEl = wrap.querySelector('.u-bar-error');
        if (!errEl) {
          errEl = document.createElement('div');
          errEl.className = 'u-bar-error';
          errEl.style.color = '#ef4444'; errEl.style.fontSize = '13px'; errEl.style.padding = '8px';
          wrap.insertBefore(errEl, _bar);
        }
        errEl.textContent = '图表加载失败，请刷新重试';
      }
      toast('图表加载失败，请稍后重试', 'warn');
    }
  }
  $('#u-go').onclick = () => load(true);  // 重新查询：重置到第 1 页
  // V5.0（P3-6）：导出必须携带与列表一致的筛选参数——原实现只带 class_id，
  // 带模型/日期筛选查看后导出得到全量数据，导出结果与页面不一致
  $('#u-export').onclick = () => {
    const params = new URLSearchParams();
    if ($('#u-class').value) params.set('class_id', $('#u-class').value);
    if ($('#u-model').value) params.set('model', $('#u-model').value);
    if ($('#u-start').value) params.set('start', $('#u-start').value);
    if ($('#u-end').value) params.set('end', $('#u-end').value);
    downloadFile('/admin/usage/export' + (params.toString() ? '?' + params.toString() : ''), '用量统计.xlsx');
  };
  $('#u-del').onclick = () => {
    const params = new URLSearchParams();
    if ($('#u-class').value) params.set('class_id', $('#u-class').value);
    if ($('#u-model').value) params.set('model', $('#u-model').value);
    if ($('#u-start').value) params.set('start', $('#u-start').value);
    if ($('#u-end').value) params.set('end', $('#u-end').value);
    if (params.toString() === '') return toast('请先设置筛选条件', 'warn');
    confirmDlg('确定要删除当前筛选条件下的用量记录吗？此操作不可恢复！', async () => {
      try {
        const r = await api('/admin/usage/logs?' + params.toString(), { method: 'DELETE' });
        toast(`已删除 ${r.deleted_count} 条记录`); load(true);
      } catch (e) { toast(e.message || '删除失败', 'error'); }
    });
  };
  load(true);
}

async function tabConversations(c) {
  const myGen = _adminTabGen;
  const classes = await api('/admin/classes');
  if (_adminTabGen !== myGen) return;
  c.innerHTML = `
    <div class="card">
      <div class="toolbar">
        <h2>💬 对话记录管理</h2>
        <select id="c-class"><option value="">全部班级</option>${classes.map(c=>`<option value="${c.id}">${escapeHtml(c.class_name)}</option>`).join('')}</select>
        <input id="c-student" placeholder="学生姓名（可选）" />
        <input id="c-ip" placeholder="机器 IP（可选）" />
        <input id="c-start" type="datetime-local" />
        <input id="c-end" type="datetime-local" />
        <button class="btn" id="c-go">查询</button>
        <button class="btn btn-secondary" id="c-export">导出 Excel</button>
        <button class="btn btn-danger" id="c-delete">批量删除</button>
      </div>
      <div style="margin:12px 0; color:#6b7280;">提示：可按班级、姓名、IP、时间范围筛选对话记录</div>
      <table><thead><tr><th><input type="checkbox" id="c-sel-all" /></th><th>时间</th><th>班级</th><th>学生 ID</th><th>姓名</th><th>机器 IP</th><th>模型</th><th>消息数</th><th>操作</th></tr></thead>
        <tbody id="c-body"></tbody></table>
      <div class="pagination" id="c-page"></div>
    </div>`;
  
  let currentPage = 1;
  const pageSize = 65;  // 与用量审计/网盘管理统一：每页 65 条
  let total = 0;
  let selectedIds = new Set();
  // V5.0（P2-5）：本页 load() 缺少竞态守卫（其余页面均已修复此模式）——
  // 快速切换筛选/连点翻页时慢的旧响应覆盖新结果，表格与筛选条件不一致。
  // 与 tabUsage loadGen / tabWorkspace wsSeq 同一模式：模块级递增序号。
  let convLoadGen = 0;

  async function load() {
    if (!$('#c-body')) return;
    const gen = ++convLoadGen;
    const params = new URLSearchParams();
    if ($('#c-class').value) params.set('class_id', $('#c-class').value);
    if ($('#c-student').value) params.set('student_name', $('#c-student').value);
    if ($('#c-ip').value) params.set('client_ip', $('#c-ip').value);
    if ($('#c-start').value) params.set('start', $('#c-start').value);
    if ($('#c-end').value) params.set('end', $('#c-end').value);
    params.set('page', currentPage);
    params.set('page_size', pageSize);

    const r = await api('/admin/usage/conversations?' + params.toString());
    if (!$('#c-body') || gen !== convLoadGen) return;
    total = r.total;

    const cbody = $('#c-body'); if (cbody) cbody.innerHTML = r.items.map(x => `
      <tr>
        <td><input type="checkbox" data-id="${x.id}" ${selectedIds.has(x.id)?'checked':''} /></td>
        <td>${(x.created_at||'').replace('T',' ').slice(0,19)}</td>
        <td>${escapeHtml(x.class_name)}</td>
        <td>${escapeHtml(x.student_id)}</td>
        <td>${escapeHtml(x.student_name)}</td>
        <td>${escapeHtml(x.client_ip)}</td>
        <td>${escapeHtml(x.model_name)}</td>
        <td>${x.message_count}${x.status === 'error' ? ' <span class="tag tag-danger" title="AI 调用失败：' + escapeHtml(String(x.error_info||'').slice(0,200)) + '">失败</span>' : ''}</td>
        <td><button class="btn btn-sm btn-secondary" data-view-conv="${escapeHtml(String(x.id))}">查看</button></td>
      </tr>
    `).join('') || '<tr><td colspan="9" style="color:#6b7280;">暂无</td></tr>';
    // V4.4.6（P1）：改 data- 属性 + 委托绑定（原为 onclick 字符串拼接，依赖
    // id 格式约定——未来 id 含引号/反斜杠会破坏属性或逃逸事件上下文）
    const _cbody = $('#c-body');
    if (_cbody) _cbody.querySelectorAll('[data-view-conv]').forEach(b => b.onclick = () => viewConversation(b.dataset.viewConv));
    // V5.0（P1-1）：行勾选绑定 onchange 同步表头全选态——原实现行勾选只写
    // DOM/selectedIds，表头视觉状态不随翻页/查询复位：翻页后表头仍显示"全选"，
    // 点"批量删除"却实际无勾选 → 误走"按筛选条件删除"分支，整班记录被误删。
    const _syncSelAll = () => {
      const cbs = Array.from(document.querySelectorAll('#c-body input[type="checkbox"]'));
      const checked = cbs.filter(cb => cb.checked).length;
      const selAll = $('#c-sel-all');
      if (selAll) {
        selAll.checked = cbs.length > 0 && checked === cbs.length;
        selAll.indeterminate = checked > 0 && checked < cbs.length;
      }
    };
    if (_cbody) _cbody.querySelectorAll('#c-body input[type="checkbox"]').forEach(cb => {
      cb.onchange = () => {
        if (cb.checked) selectedIds.add(cb.dataset.id); else selectedIds.delete(cb.dataset.id);
        _syncSelAll();
      };
    });
    
    // 分页（终审修复 P2：内联 onclick 依赖 window 全局——改为 data- 属性 +
    // 委托绑定，与 data-view-conv 同一风格；页码为纯数字无注入风险，此举为
    // 维护一致性）
    // 终审九批（P3）：页码窗口化——原实现每页渲染一个按钮，数据增长后 DOM
    // 节点线性膨胀（page_size=65 下 10 万条会话即约 1,500 个按钮）且无法跳页
    const totalPages = Math.ceil(total / pageSize);
    const PAGE_WINDOW = 5;
    let pageHtml = '';
    if (totalPages > 1) {
      pageHtml += `<button class="btn btn-sm" data-page="1" ${currentPage<=1?'disabled':''}>首页</button>`;
      pageHtml += `<button class="btn btn-sm" data-page="${currentPage-1}" ${currentPage<=1?'disabled':''}>上一页</button>`;
      const start = Math.max(1, currentPage - PAGE_WINDOW);
      const end = Math.min(totalPages, currentPage + PAGE_WINDOW);
      for (let i = start; i <= end; i++) {
        pageHtml += `<button class="btn btn-sm ${i===currentPage?'btn-primary':''}" data-page="${i}">${i}</button>`;
      }
      pageHtml += `<button class="btn btn-sm" data-page="${currentPage+1}" ${currentPage>=totalPages?'disabled':''}>下一页</button>`;
      pageHtml += `<button class="btn btn-sm" data-page="${totalPages}" ${currentPage>=totalPages?'disabled':''}>末页</button>`;
    }
    const cpage = $('#c-page');
    cpage.innerHTML = pageHtml;
    cpage.querySelectorAll('[data-page]').forEach(b => {
      b.onclick = () => {
        const p = parseInt(b.dataset.page, 10);
        if (p >= 1 && p <= totalPages && p !== currentPage) {
          currentPage = p; selectedIds.clear(); load();
        }
      };
    });
    
    // 全选（V5.0 P1-1：点击表头全选时同步 DOM 与 selectedIds；翻页/查询时
    // selectedIds 清空后由本页重渲染时置为非勾选——表头状态不再凭记忆残留）
    const _selAllEl = $('#c-sel-all');
    if (_selAllEl) {
      _selAllEl.checked = false;
      _selAllEl.indeterminate = false;
      _selAllEl.onclick = (e) => {
        document.querySelectorAll('#c-body input[type="checkbox"]').forEach(cb => cb.checked = e.target.checked);
        selectedIds = e.target.checked ? new Set(r.items.map(x => x.id)) : new Set();
        _syncSelAll();
      };
    }
  }

  window.viewConversation = async (id) => {
  try {
    const conv = await api(`/admin/usage/conversations/${id}`);
    let msgHtml = `<div style="margin-bottom:16px; padding-bottom:12px; border-bottom:1px solid var(--border); font-size:13px; color:var(--muted);">
      <div><b>学生：</b>${escapeHtml(conv.student_name)} | <b>班级：</b>${escapeHtml(conv.class_name)} | <b>模型：</b>${escapeHtml(conv.model_name)}</div>
      <div><b>时间：</b>${escapeHtml((conv.created_at||'').replace('T',' ').slice(0,19))} | <b>IP：</b>${escapeHtml(conv.client_ip)} | <b>消息数：</b>${(conv.messages||[]).length}</div>
      ${conv.status === 'error' ? `<div style="margin-top:6px;color:#dc2626;"><b>⚠️ 本次调用失败：</b>${escapeHtml(String(conv.error_info||'AI 调用失败'))}</div>` : ''}
    </div>`;
    (conv.messages||[]).forEach(m => {
      const role = m.role === 'user' ? '用户' : (m.role === 'assistant' ? 'AI' : m.role);
      const isUser = m.role === 'user';
      msgHtml += `<div style="display:flex; margin-bottom:12px; ${isUser?'justify-content:flex-end':''}">
        <div style="max-width:80%; padding:10px 14px; border-radius:12px; line-height:1.6; word-break:break-word; background:${isUser?'var(--primary)':'var(--card-bg)'}; color:${isUser?'#fff':'var(--text)'};">
          <!-- 终审修复（P2-1）：未知 role 原样内插未转义，改用 escapeHtml 防注入 -->
          <div style="font-size:11px; opacity:0.7; margin-bottom:4px;">${escapeHtml(role)}</div>
          <div style="white-space:pre-wrap;">${escapeHtml(String(m.content||''))}</div>
        </div>
      </div>`;
    });
    if (conv.response_content) {
      const lastMsg = conv.messages && conv.messages.length ? conv.messages[conv.messages.length-1] : null;
      if (!lastMsg || lastMsg.role !== 'assistant' || lastMsg.content !== conv.response_content) {
        msgHtml += `<div style="display:flex; margin-bottom:12px;">
          <div style="max-width:80%; padding:10px 14px; border-radius:12px; line-height:1.6; word-break:break-word; background:var(--card-bg); color:var(--text);">
            <div style="font-size:11px; opacity:0.7; margin-bottom:4px;">AI (完整回复)</div>
            <div style="white-space:pre-wrap;">${escapeHtml(conv.response_content)}</div>
          </div>
        </div>`;
      }
    }
    modal('对话详情', msgHtml, () => {}, { okText: '关闭', hideCancel: true });
  } catch (e) { toast(e.message || '加载失败', 'error'); }
};
  
  $('#c-go').onclick = () => { currentPage = 1; selectedIds.clear(); load(); };
  $('#c-export').onclick = () => {
    const params = new URLSearchParams();
    if ($('#c-class').value) params.set('class_id', $('#c-class').value);
    if ($('#c-student').value) params.set('student_name', $('#c-student').value);
    if ($('#c-ip').value) params.set('client_ip', $('#c-ip').value);
    if ($('#c-start').value) params.set('start', $('#c-start').value);
    if ($('#c-end').value) params.set('end', $('#c-end').value);
    downloadFile('/admin/usage/conversations/export?' + params.toString(), '对话记录.xlsx');
  };
  
  $('#c-delete').onclick = async () => {
    // 优先使用勾选的 ID 删除，否则使用筛选条件
    // V5.0（P1-1）：确认文案明确区分"勾选删除"与"筛选删除"，防止表头全选
    // 视觉残留（现已随翻页复位）与"当前筛选条件下"模糊文案叠加导致的整班误删。
    const checkedIds = Array.from(document.querySelectorAll('#c-body input[type="checkbox"]:checked')).map(cb => cb.dataset.id);
    let url, body, filterDesc = '';
    if (checkedIds.length > 0) {
      url = '/admin/usage/conversations';
      body = JSON.stringify({ ids: checkedIds });
      filterDesc = `已勾选的 ${checkedIds.length} 条记录`;
    } else {
      const params = new URLSearchParams();
      const parts = [];
      if ($('#c-class').value) { params.set('class_id', $('#c-class').value); parts.push(`班级「${$('#c-class').selectedOptions[0]?.text || $('#c-class').value}」`); }
      if ($('#c-student').value) { params.set('student_name', $('#c-student').value); parts.push(`姓名「${$('#c-student').value}」`); }
      if ($('#c-ip').value) { params.set('client_ip', $('#c-ip').value); parts.push(`IP「${$('#c-ip').value}」`); }
      if ($('#c-start').value) { params.set('start', $('#c-start').value); parts.push(`起始「${$('#c-start').value}」`); }
      if ($('#c-end').value) { params.set('end', $('#c-end').value); parts.push(`结束「${$('#c-end').value}」`); }
      if (params.toString() === '') return toast('请勾选记录或设置筛选条件', 'warn');
      url = '/admin/usage/conversations?' + params.toString();
      filterDesc = `当前筛选条件下（${parts.join('、')}）的全部记录`;
    }
    confirmDlg(`⚠️ 未勾选任何记录时将删除筛选范围内全部对话。\n\n确定要删除【${filterDesc}】吗？此操作不可恢复！`, async () => {
      try {
        const opts = body ? { method: 'DELETE', body } : { method: 'DELETE' };
        const r = await api(url, opts);
        toast(`已删除 ${r.deleted_count} 条记录`);
        selectedIds.clear();
        load();
      } catch (e) {
        toast(e.message || '删除失败', 'error');
      }
    });
  };
  
  load();
}

async function tabConfig(c) {
  const myGen = _adminTabGen;
  const cfg = await api('/admin/config');
  if (_adminTabGen !== myGen) return;
  c.innerHTML = `
    <div class="card" style="max-width:640px;">
      <h2>主 API Key 与聚合平台</h2>
      ${cfg.upstream_configured === false ? '<p class="att-help" style="color:#b45309;">主 API Key 尚未配置。登录、考勤及教学管理可用；请在下方填写上游密钥和地址后使用 AI 功能。</p>' : ''}
      <div class="form-group"><label>当前主 API Key（已脱敏）</label><input value="${escapeHtml(cfg.master_api_key_masked)}" disabled /></div>
      <div class="form-group"><label>新主 API Key（如需修改）</label><input id="c-key" placeholder="留空则不修改" /></div>
      <div class="form-group">
        <label>聚合平台默认 Base URL</label>
        <input id="c-base" value="${escapeHtml(cfg.aggregator_base_url)}" />
        <p style="font-size:11px;color:#6b7280;margin-top:4px;">所有模型类型的默认上游地址。若下方指定了某类型的专属地址，则该类型优先使用专属地址。</p>
      </div>

      <h2 style="margin-top:20px;">按模型类型区分 Base URL</h2>
      <p style="font-size:12px;color:#6b7280;margin-bottom:12px;">留空则使用上方默认地址。不同类型可指向不同上游服务。系统会根据 URL 格式自动拼接正确的端点路径。</p>
      <div class="form-group"><label>对话模型 Base URL</label><input id="c-chat-url" value="${escapeHtml(cfg.chat_base_url)}" placeholder="${escapeHtml(cfg.aggregator_base_url)}" /></div>
      <div class="form-group"><label>编程模型 Base URL</label><input id="c-code-url" value="${escapeHtml(cfg.code_base_url)}" placeholder="${escapeHtml(cfg.aggregator_base_url)}" /></div>
      <div class="form-group"><label>图片模型 Base URL</label><input id="c-img-url" value="${escapeHtml(cfg.image_base_url)}" placeholder="${escapeHtml(cfg.aggregator_base_url)}" /></div>
      <div class="form-group"><label>视频模型 Base URL</label><input id="c-vid-url" value="${escapeHtml(cfg.video_base_url)}" placeholder="${escapeHtml(cfg.aggregator_base_url)}" /></div>
      <div class="form-group"><label>音频模型 Base URL</label><input id="c-aud-url" value="${escapeHtml(cfg.audio_base_url)}" placeholder="${escapeHtml(cfg.aggregator_base_url)}" /></div>

      <details style="margin-bottom:16px;border:1px solid #e5e7eb;border-radius:6px;padding:0;">
        <summary style="padding:10px 12px;background:#f9fafb;cursor:pointer;font-size:13px;font-weight:600;border-radius:6px;">📖 各平台 Base URL 填写示例（点击展开）</summary>
        <div style="padding:12px;font-size:12px;line-height:1.8;">
          <table style="width:100%;border-collapse:collapse;font-size:11px;">
            <thead><tr style="background:#f3f4f6;"><th style="padding:6px 8px;text-align:left;border-bottom:1px solid #e5e7eb;">平台</th><th style="padding:6px 8px;text-align:left;border-bottom:1px solid #e5e7eb;">Base URL</th><th style="padding:6px 8px;text-align:left;border-bottom:1px solid #e5e7eb;">自动拼接端点</th></tr></thead>
            <tbody>
              <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">OpenAI</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;font-size:10px;">https://api.openai.com/v1</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:10px;">/v1/chat/completions</td></tr>
              <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">阿里云（通义千问）</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;font-size:10px;">https://dashscope.aliyuncs.com/compatible-mode/v1</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:10px;">/compatible-mode/v1/chat/completions</td></tr>
              <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">智谱 AI（GLM）</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;font-size:10px;">https://open.bigmodel.cn/api/paas/v4</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:10px;">/api/paas/v4/chat/completions</td></tr>
              <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">月之暗面（Kimi）</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;font-size:10px;">https://api.moonshot.cn/v1</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:10px;">/v1/chat/completions</td></tr>
              <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">深度求索（DeepSeek）</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;font-size:10px;">https://api.deepseek.com/v1</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:10px;">/v1/chat/completions（最新模型 deepseek-flash / deepseek-v4-pro，支持工具调用与 Responses）</td></tr>
              <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">DeepSeek（Anthropic 协议）</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;font-size:10px;">https://api.deepseek.com/anthropic</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:10px;">/anthropic/v1/messages（Claude Code 等客户端可用）</td></tr>
              <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">百度智能云（文心）</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;font-size:10px;">https://qianfan.baidubce.com/v2</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:10px;">/v2/chat/completions</td></tr>
              <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">腾讯混元</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;font-size:10px;">https://api.hunyuan.cloud.tencent.com/v1</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:10px;">/v1/chat/completions</td></tr>
              <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">火山引擎（豆包）</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;font-size:10px;">https://ark.cn-beijing.volces.com/api/v3</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:10px;">/api/v3/chat/completions</td></tr>
              <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">MiniMax（OpenAI 兼容）</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;font-size:10px;">https://api.minimax.cn/v1</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:10px;">/v1/chat/completions（新域名；国际站 https://api.minimax.io/v1）</td></tr>
              <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">MiniMax（Anthropic 兼容）</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;font-size:10px;">https://api.minimax.cn/anthropic</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:10px;">/anthropic/v1/messages</td></tr>
              <tr><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;">Agnes AI（国内站）</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-family:monospace;font-size:10px;">https://api.agnes-ai.cn/v1</td><td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:10px;">/v1/chat/completions（国际站 https://apihub.agnes-ai.com/v1）</td></tr>
              <tr><td style="padding:4px 8px;">Agnes AI（Anthropic 兼容）</td><td style="padding:4px 8px;font-family:monospace;font-size:10px;">https://api.agnes-ai.cn/v1</td><td style="padding:4px 8px;font-size:10px;">/v1/messages（同一 Base URL，协议选 Anthropic）</td></tr>
              <tr><td style="padding:4px 8px;border-top:1px solid #e5e7eb;">Google Gemini（OpenAI 兼容）</td><td style="padding:4px 8px;border-top:1px solid #e5e7eb;font-family:monospace;font-size:10px;">https://generativelanguage.googleapis.com/v1beta/openai</td><td style="padding:4px 8px;border-top:1px solid #e5e7eb;font-size:10px;">/chat/completions（只填根地址或 /v1beta 也会自动补全；模型如 gemini-3.5-flash / gemini-3.1-pro-preview）</td></tr>
              <tr><td style="padding:4px 8px;">Google Gemini（原生图像/视频）</td><td style="padding:4px 8px;font-family:monospace;font-size:10px;">https://generativelanguage.googleapis.com/v1beta</td><td style="padding:4px 8px;font-size:10px;">图像选 gemini_image：/v1beta/models/{模型}:generateContent；视频选 veo：:predictLongRunning（如 gemini-3.1-flash-image / gemini-3-pro-image / veo-3.1-generate-preview）</td></tr>
            </tbody>
          </table>
          <p style="margin-top:8px;color:#9ca3af;">💡 提示：只需填写到版本号路径（如 /v1、/v4），系统会自动拼接 /chat/completions 或 /messages 端点。若使用 Anthropic 兼容协议，请在模型管理中将对应模型的 API 格式设为 "anthropic"。</p>
        </div>
      </details>

      <h2 style="margin-top:20px;">🔐 登录与考勤</h2>
      <div class="form-group"><label>同一设备同时仅允许一个学生账号</label>
        <select id="c-one-device"><option value="1" ${cfg.one_student_per_device ? 'selected' : ''}>开启阻断（默认）</option><option value="0" ${!cfg.one_student_per_device ? 'selected' : ''}>关闭限制</option></select>
        <p class="att-help">按浏览器设备标识，不按IP阻断；共用出口IP不会误伤。退出/重置登录或会话超时后可换账号。缺少标识、换浏览器或清站点数据可绕过，不是硬件身份验证。保存后全部worker生效。</p>
      </div>
      <h2 style="margin-top:20px;">🔧 限流设置</h2>
      <p style="font-size:12px;color:#6b7280;margin-bottom:12px;">合理配置以下参数可防止平台过载，同时保障学生使用体验。修改后即时生效，所有工作进程同步更新。</p>

      <h3 style="font-size:14px;margin:12px 0 8px;">代码执行设置</h3>
      <div style="background:#f0fdf4;border:1px solid #86efac;border-radius:6px;padding:10px 12px;margin-bottom:12px;font-size:11px;color:#166534;line-height:1.7;">
        💡 <b>说明</b>：学生编程模块运行 Python 代码时的超时时间。<br>
        • 默认 10 秒，适用于简单教学代码<br>
        • 如需运行数据分析（pandas/numpy）或绘图（matplotlib），建议设为 30~60 秒<br>
        • 设值过大可能导致无限循环代码长时间占用资源
      </div>
      <div style="display:grid;grid-template-columns:1fr;gap:12px;">
        <div class="form-group"><label>代码执行超时（秒）</label><input id="c-code-timeout" type="number" min="1" max="30" value="${cfg.code_run_timeout||10}" /><span style="font-size:11px;color:#9ca3af;">当前：${cfg.code_run_timeout||10} 秒 | 建议 10~30（上限 30：容器沙箱 worker 侧硬上限，配置超过 30 实际按 30 执行）</span></div>
      </div>

      <h3 style="font-size:14px;margin:12px 0 8px;">学生端限流</h3>
      <div style="background:#fffbeb;border:1px solid #fde68a;border-radius:6px;padding:10px 12px;margin-bottom:12px;font-size:11px;color:#92400e;line-height:1.7;">
        💡 <b>建议计算方法</b>（以 65 名学生为基准）：<br>
        • <b>每分钟请求数</b> = 上游QPS × 上游并发数 × (60 ÷ 每个请求平均耗时) ÷学生数。例：QPS=1 并发总数=500 → 1×500×60÷10÷65 ≈ 46，建议设 40~45<br>
        • <b>单学生并发数</b> = 上游并发数 ÷ 学生数。例：并发=500 → 500÷65 ≈ 7.7，取整设 6~7；若学生少于 20 人可设 30<br>
        • <b>每生每小时总请求</b> = 每分钟请求数 × 60 × 活跃系数(0.5~0.8)。例：40×60×0.7≈ 1680，建议设 30~60 控制课堂节奏；设 0 则不限
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;">
        <div class="form-group"><label>单学生每分钟请求数</label><input id="c-rpm" type="number" min="1" max="1000" value="${cfg.max_rpm||6}" /><span style="font-size:11px;color:#9ca3af;">当前：${cfg.max_rpm||6} | 建议 40~45</span></div>
        <div class="form-group"><label>单学生并发数</label><input id="c-stu-concurrent" type="number" min="1" max="20" value="${cfg.max_student_concurrent||3}" /><span style="font-size:11px;color:#9ca3af;">当前：${cfg.max_student_concurrent||3} | 建议 6~7</span></div>
        <div class="form-group"><label>单学生每小时总请求</label><input id="c-stu-hourly" type="number" min="0" max="10000" value="${cfg.max_student_hourly||60}" /><span style="font-size:11px;color:#9ca3af;">当前：${cfg.max_student_hourly||60} | 0=不限</span></div>
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;margin-top:12px;">
        <div class="form-group"><label>上游允许并发数</label><input id="c-concurrent" type="number" min="1" max="200" value="${cfg.max_upstream_concurrent||20}" /><span style="font-size:11px;color:#9ca3af;">当前：${cfg.max_upstream_concurrent||20} | 超出后自动排队</span></div>
        <div class="form-group"><label>上游允许 QPS</label><input id="c-qps" type="number" min="1" max="100" value="${cfg.upstream_qps||10}" /><span style="font-size:11px;color:#9ca3af;">当前：${cfg.upstream_qps||10} | 令牌桶控制</span></div>
        <div class="form-group"><label>上游超时（秒）</label><input id="c-upstream-timeout" type="number" min="30" max="600" value="${cfg.upstream_timeout||300}" /><span style="font-size:11px;color:#9ca3af;">当前：${cfg.upstream_timeout||300}s | 建议 180~300</span></div>
      </div>

      <h2 style="margin-top:20px;">客户端使用说明</h2>
      <div class="form-group"><label>公开 Base URL（显示给学生，留空则自动检测）</label><input id="c-pub-url" value="${escapeHtml(cfg.public_base_url)}" placeholder="例如 http://192.168.1.100:8000" /></div>
      <div class="form-group" style="padding:8px 12px;background:#f0fdf4;border-radius:6px;border:1px solid #bbf7d0;font-size:13px;color:#166534;">文档预览已使用内置 JitViewer（支持 PDF/Office/OFD 等格式），无需额外部署预览服务</div>
      <div id="redis-config-section"></div>

      <button class="btn" id="save-cfg">保存配置</button>

      <h2 style="margin-top:20px;">数据维护</h2>
      <button class="btn btn-secondary" id="backfill-btn">修复历史数据（回填班级名称）</button>

      <h2 style="margin-top:24px;">🛡️ 屏蔽词字典</h2>
      <div style="font-size:12px;color:#6b7280;line-height:1.8;margin-bottom:8px;">
        平台默认<b>不拦截任何内容</b>（使用「无过滤规则」字典）。如需启用过滤，请先下载模板填写词表，
        再点「上传自定义字典」；随时可点「恢复默认字典」回到无过滤状态。
      </div>
      <div id="cf-status" style="font-size:13px;color:#374151;line-height:1.9;padding:10px 12px;background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;margin-bottom:10px;">加载中…</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
        <button class="btn btn-secondary" id="reload-filter-btn">🔄 重载当前字典</button>
        <button class="btn btn-primary" id="cf-upload-btn">📤 上传自定义字典</button>
        <button class="btn btn-secondary" id="cf-tpl-txt">📄 下载 TXT 模板</button>
        <button class="btn btn-secondary" id="cf-tpl-json">📄 下载 JSON 模板</button>
        <button class="btn btn-secondary" id="cf-reset-btn" style="display:none;">↩️ 恢复默认字典</button>
        <input type="file" id="cf-file" accept=".json,.txt" style="display:none;" />
        <span style="font-size:12px;color:#6b7280;">支持 .json（完整字典结构）或 .txt（每行一个词）；上传后立即生效，「恢复默认字典」可回退</span>
      </div>
    </div>`;
  const cfRender = (st) => {
    const el = $('#cf-status');
    if (!el) return;
    if (!st || !st.available) {
      el.innerHTML = '<span style="color:#dc2626;">⚠️ 字典未加载，内容过滤处于拦截保护状态——请点击「重载当前字典」或检查字典文件</span>';
      return;
    }
    const src = st.source === 'custom'
      ? '<span class="tag tag-warning">自定义字典</span>'
      : '<span class="tag tag-success">默认字典</span>';
    const sc = st.scenes || {};
    const line = (name, s) => `${name}：<b>${s.terms}</b> 词 / <b>${s.regex}</b> 正则 / ${s.categories} 分类`;
    el.innerHTML = `当前生效：${src}　${line('对话', sc.chat || {})}　${line('媒体', sc.media || {})}`;
    const resetBtn = $('#cf-reset-btn');
    if (resetBtn) resetBtn.style.display = st.source === 'custom' ? '' : 'none';
  };
  const cfLoad = async () => {
    try { cfRender(await api('/admin/content-filter')); }
    catch (e) { const el = $('#cf-status'); if (el) el.textContent = '状态加载失败：' + e.message; }
  };
  cfLoad();
  $('#backfill-btn').onclick = async () => {
    confirmDlg('将扫描用量日志和对话日志中缺失的班级名称，并通过学生-班级关系自动回填。继续？', async () => {
      try {
        const r = await api('/admin/usage/backfill', { method: 'POST' });
        toast(`修复完成：用量日志 ${r.updated_usage_logs} 条，对话日志 ${r.updated_conversation_logs} 条`);
      } catch (e) { toast(e.message || '修复失败', 'error'); }
    });
  };
  $('#reload-filter-btn').onclick = async () => {
    const btn = $('#reload-filter-btn');
    btn.disabled = true; btn.textContent = '重载中…';
    try {
      const r = await api('/admin/reload-content-filter', { method: 'POST' });
      toast(r.message || '屏蔽词字典已重新加载');
      cfRender(r.status);
    } catch (e) { toast(e.message || '重载失败', 'error'); }
    finally { btn.disabled = false; btn.textContent = '🔄 重载当前字典'; }
  };
  $('#cf-upload-btn').onclick = () => $('#cf-file').click();
  $('#cf-tpl-txt').onclick = () => downloadFile('/admin/content-filter/template?fmt=txt', '屏蔽词字典模板.txt');
  $('#cf-tpl-json').onclick = () => downloadFile('/admin/content-filter/template?fmt=json', '屏蔽词字典模板.json');
  $('#cf-file').onchange = async () => {
    const f = $('#cf-file').files[0];
    if (!f) return;
    const btn = $('#cf-upload-btn');
    btn.disabled = true; btn.textContent = '上传生效中…';
    try {
      const r = await uploadFile('/admin/content-filter/upload', f);
      toast(r.message || '自定义字典已生效');
      cfRender(r.status);
    } catch (e) {
      toast(e.message || '上传失败', 'error');
    } finally {
      btn.disabled = false; btn.textContent = '📤 上传自定义字典';
      $('#cf-file').value = '';
    }
  };
  $('#cf-reset-btn').onclick = () => {
    confirmDlg('确定删除自定义字典并恢复默认字典（docs/屏蔽词字典(无过滤规则).txt）吗？', async () => {
      try {
        const r = await api('/admin/content-filter/reset', { method: 'POST' });
        toast(r.message || '已恢复默认字典');
        cfRender(r.status);
      } catch (e) { toast(e.message || '恢复失败', 'error'); }
    });
  };
  // ── 加载 Redis 缓存配置（独立请求，失败不影响系统配置页其它功能）──
  (async () => {
    const section = $('#redis-config-section');
    if (!section) return;
    let redisSettings;
    try {
      redisSettings = await api('/admin/collab/redis-settings');
    } catch (e) {
      section.innerHTML = `<p style="color:#9ca3af;font-size:12px;">⚠️ 无法加载 Redis 配置：${escapeHtml(e.message)}</p>`;
      return;
    }
    if (_adminTabGen !== myGen) return;
    section.innerHTML = `
      <h2 style="margin-top:20px;">🗄️ Redis 缓存 <span style="font-size:11px;color:#6b7280;font-weight:400;">（多 worker 部署或开启协作时建议启用）</span></h2>
      <div style="display:flex;align-items:stretch;gap:12px;margin-bottom:14px;">
        <div id="cfg-redis-status-card" style="flex:1;border:1px solid ${redisSettings.enabled ? '#86efac' : '#e5e7eb'};background:${redisSettings.enabled ? '#f0fdf4' : '#f9fafb'};border-radius:8px;padding:12px 14px;">
          <div id="cfg-redis-status-title" style="font-size:14px;font-weight:700;color:${redisSettings.enabled ? '#166534' : '#6b7280'};">状态：${redisSettings.enabled ? '✅ 已启用 Redis' : '📦 本地内存缓存'}</div>
          <div id="cfg-redis-status-text" style="font-size:12px;color:#6b7280;margin-top:6px;line-height:1.6;">
            ${redisSettings.enabled
              ? `连接至 ${escapeHtml(redisSettings.host || '127.0.0.1')}:${redisSettings.port || 6379} DB${redisSettings.db || 0}。<br>✅ 业务缓存跨进程共享，<strong>支持多 worker + 协作同时开启</strong>。`
              : `使用进程内本地内存缓存。<br>⚠️ <strong>多 worker 未开 Redis</strong>：各 worker 缓存独立可能短暂不一致。<br>⚠️ <strong>开启协作未开 Redis</strong>：必须单 worker，协作状态无法跨进程。<br>💡 开启 Redis 可同时解决以上两个限制。`}
          </div>
        </div>
        <button class="btn ${redisSettings.enabled ? 'btn-danger' : ''}" id="cfg-redis-toggle" style="min-width:150px;">${redisSettings.enabled ? '关闭 Redis' : '开启 Redis'}</button>
      </div>
      <div id="cfg-redis-form" style="display:${redisSettings.enabled ? 'block' : 'none'};border:1px solid #e5e7eb;border-radius:8px;padding:14px;background:#fafafa;margin-bottom:12px;">
        <div style="display:flex;gap:12px;flex-wrap:wrap;align-items:flex-end;">
          <div class="form-group" style="flex:2;min-width:160px;">
            <label style="font-size:12px;color:#6b7280;">服务器地址</label>
            <input type="text" id="cfg-redis-host" value="${escapeHtml(redisSettings.host || '127.0.0.1')}" placeholder="127.0.0.1" style="width:100%;padding:6px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;" />
          </div>
          <div class="form-group" style="flex:1;min-width:80px;">
            <label style="font-size:12px;color:#6b7280;">端口</label>
            <input type="number" id="cfg-redis-port" value="${redisSettings.port || 6379}" min="1" max="65535" style="width:100%;padding:6px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;" />
          </div>
          <div class="form-group" style="flex:1;min-width:70px;">
            <label style="font-size:12px;color:#6b7280;">DB</label>
            <input type="number" id="cfg-redis-db" value="${redisSettings.db || 0}" min="0" max="15" style="width:100%;padding:6px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;" />
          </div>
          <div class="form-group" style="flex:2;min-width:140px;">
            <label style="font-size:12px;color:#6b7280;">密码（可选）</label>
            <!-- 修复：后端不返回明文（按契约回传掩码标记如 __set__），value 恒为
                 空不回显掩码；已设置密码时用 placeholder 提示，留空=不修改（省略 password 字段） -->
            <input type="password" id="cfg-redis-password" value="" placeholder="${redisSettings.password ? '已设置（留空表示不修改）' : '留空表示无密码'}" style="width:100%;padding:6px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;" />
          </div>
          <div style="display:flex;gap:8px;padding-bottom:2px;">
            <button class="btn btn-sm" id="cfg-redis-test" style="white-space:nowrap;">🔍 测试连接</button>
            <!-- 修复：补「保存配置」按钮（原表单只有测试连接，填写后无法持久化，
                 与协作管理页 PUT /admin/collab/redis-settings 同一接口/约定） -->
            <button class="btn btn-sm" id="cfg-redis-save-settings" style="white-space:nowrap;">💾 保存配置</button>
          </div>
        </div>
        <div id="cfg-redis-test-result" style="margin-top:10px;font-size:12px;display:none;"></div>
      </div>`;
    // 原地刷新 Redis 区域 UI（开关按钮/表单显隐/状态卡），开关与保存共用
    const refreshRedisUI = () => {
      const tglBtn = $('#cfg-redis-toggle');
      if (tglBtn) {
        tglBtn.textContent = redisSettings.enabled ? '关闭 Redis' : '开启 Redis';
        tglBtn.className = 'btn' + (redisSettings.enabled ? ' btn-danger' : '');
      }
      const form = $('#cfg-redis-form');
      if (form) form.style.display = redisSettings.enabled ? 'block' : 'none';
      const card = $('#cfg-redis-status-card');
      if (card) {
        card.style.borderColor = redisSettings.enabled ? '#86efac' : '#e5e7eb';
        card.style.background = redisSettings.enabled ? '#f0fdf4' : '#f9fafb';
      }
      const titleEl = $('#cfg-redis-status-title');
      if (titleEl) {
        titleEl.style.color = redisSettings.enabled ? '#166534' : '#6b7280';
        titleEl.textContent = '状态：' + (redisSettings.enabled ? '✅ 已启用 Redis' : '📦 本地内存缓存');
      }
      const textEl = $('#cfg-redis-status-text');
      if (textEl) {
        textEl.innerHTML = redisSettings.enabled
          ? `连接至 ${escapeHtml(redisSettings.host || '127.0.0.1')}:${redisSettings.port || 6379} DB${redisSettings.db || 0}。<br>✅ 业务缓存跨进程共享，<strong>支持多 worker + 协作同时开启</strong>。`
          : `使用进程内本地内存缓存。<br>⚠️ <strong>多 worker 未开 Redis</strong>：各 worker 缓存独立可能短暂不一致。<br>⚠️ <strong>开启协作未开 Redis</strong>：必须单 worker，协作状态无法跨进程。<br>💡 开启 Redis 可同时解决以上两个限制。`;
      }
    };
    // ── 开关 Redis
    $('#cfg-redis-toggle').onclick = async () => {
      const next = !redisSettings.enabled;
      try {
        const r = await api('/admin/collab/redis-settings', { method: 'PUT', body: JSON.stringify({ enabled: next }) });
        redisSettings = r.settings;
        toast(next ? 'Redis 已启用，缓存已切换到 Redis' : 'Redis 已关闭，缓存已切回本地内存');
        refreshRedisUI();
      } catch (e) { toast(e.message || '操作失败', 'error'); }
    };
    // ── 测试 Redis 连接
    $('#cfg-redis-test').onclick = async () => {
      const host = $('#cfg-redis-host')?.value?.trim() || '127.0.0.1';
      const port = parseInt($('#cfg-redis-port')?.value) || 6379;
      const db = parseInt($('#cfg-redis-db')?.value) || 0;
      const btn = $('#cfg-redis-test');
      const resultEl = $('#cfg-redis-test-result');
      btn.textContent = '⏳ 测试中…'; btn.disabled = true;
      if (resultEl) { resultEl.style.display = 'block'; resultEl.innerHTML = '<span style="color:#f59e0b;">⏳ 正在测试连接…</span>'; }
      try {
        // 修复：输入框留空时不携带 password 字段（原实现把空串当密码发送，
        // 且回显的后端掩码 __set__ 会被误当作真实密码提交）
        const body = { host, port, db };
        const password = $('#cfg-redis-password')?.value || '';
        if (password) body.password = password;
        const r = await api('/admin/collab/redis-test', { method: 'POST', body: JSON.stringify(body) });
        if (resultEl) resultEl.innerHTML = `<span style="color:#16a34a;">✅ 连接成功！Redis ${escapeHtml(r.redis_version)}，运行 ${r.uptime_days} 天，内存占用 ${escapeHtml(r.used_memory_human)}</span>`;
      } catch (e) {
        if (resultEl) resultEl.innerHTML = `<span style="color:#ef4444;">❌ 连接失败：${escapeHtml(e.message)}</span>`;
      } finally { btn.textContent = '🔍 测试连接'; btn.disabled = false; }
    };
    // ── 保存 Redis 配置
    // 修复（P2）：系统配置页原表单只有"测试连接"按钮，填写后无法持久化；
    // 补「保存配置」按钮，接口与约定与协作管理页 PUT /admin/collab/redis-settings 一致
    $('#cfg-redis-save-settings').onclick = async () => {
      const host = $('#cfg-redis-host')?.value?.trim() || '127.0.0.1';
      const port = parseInt($('#cfg-redis-port')?.value) || 6379;
      const db = parseInt($('#cfg-redis-db')?.value) || 0;
      if (!host) return toast('请输入 Redis 服务器地址', 'warn');
      const body = { host, port, db };
      // 密码输入框留空 = 沿用已保存密码（后端"空值=不修改"约定，不回显明文）
      const pwdInput = $('#cfg-redis-password')?.value || '';
      if (pwdInput) body.password = pwdInput;
      try {
        const r = await api('/admin/collab/redis-settings', { method: 'PUT', body: JSON.stringify(body) });
        redisSettings = r.settings;
        toast('Redis 配置已保存');
        refreshRedisUI();
        // 更新密码占位提示（保存后已设置/未设置状态可能变化）
        const pwEl = $('#cfg-redis-password');
        if (pwEl) pwEl.placeholder = redisSettings.password ? '已设置（留空表示不修改）' : '留空表示无密码';
      } catch (e) { toast(e.message || '保存失败', 'error'); }
    };
  })();
  $('#save-cfg').onclick = async () => {
    const newApiKey = $('#c-key').value;
    const newAggregatorUrl = $('#c-base').value;
    const newChatUrl = $('#c-chat-url').value;
    const newCodeUrl = $('#c-code-url').value;
    const newImageUrl = $('#c-img-url').value;
    const newVideoUrl = $('#c-vid-url').value;
    const newAudioUrl = $('#c-aud-url').value;
    
    // 检查是否修改了API Key或URL
    // V5.0（P1-3）：比较口径与输入框回填值一致——原实现把分项空串与"生效值"
    // （cfg.chat_base_url || cfg.aggregator_base_url，回填含默认兜底）比较，
    // 分项留空（常见形态）+ 聚合 URL 已配置时恒差 → 只改限流 RPM 保存也误弹
    // "请重启后端服务"提醒（内容与事实不符，误导用户无谓重启）。
    const hasApiKeyChange = newApiKey;
    const hasUrlChange = (newAggregatorUrl !== cfg.aggregator_base_url) ||
                         (newChatUrl !== (cfg.chat_base_url || '')) ||
                         (newCodeUrl !== (cfg.code_base_url || '')) ||
                         (newImageUrl !== (cfg.image_base_url || '')) ||
                         (newVideoUrl !== (cfg.video_base_url || '')) ||
                         (newAudioUrl !== (cfg.audio_base_url || ''));
    
    const body = {
      aggregator_base_url: newAggregatorUrl,
      chat_base_url: newChatUrl,
      code_base_url: newCodeUrl,
      image_base_url: newImageUrl,
      video_base_url: newVideoUrl,
      audio_base_url: newAudioUrl,
      public_base_url: $('#c-pub-url').value,
    };
    if (hasApiKeyChange) body.master_api_key = newApiKey;
    body.one_student_per_device = Number($('#c-one-device').value);
    body.max_rpm = parseInt($('#c-rpm').value) || 6;
    body.max_student_concurrent = parseInt($('#c-stu-concurrent').value) || 3;
    body.max_student_hourly = parseInt($('#c-stu-hourly').value) || 0;
    body.upstream_timeout = parseInt($('#c-upstream-timeout').value) || 300;
    body.max_upstream_concurrent = parseInt($('#c-concurrent').value) || 20;
    body.upstream_qps = parseInt($('#c-qps').value) || 10;
    body.code_run_timeout = parseInt($('#c-code-timeout').value) || 10;
    // 修复：保存接口此前无 try/catch——失败时无任何提示；
    // 参照 #backfill-btn / #reload-filter-btn / #cfg-redis-* 的既有模式包 try/catch/finally
    const btn = $('#save-cfg');
    btn.disabled = true; btn.textContent = '保存中…';
    try {
      const _cfgResp = await api('/admin/config', { method: 'PUT', body: JSON.stringify(body) });
      // 终审五批（P2）：后端对 upstream_timeout 变更返回重启提示（gunicorn
      // worker 超时是启动期固定值，热生效仅 httpx 侧）——有提示时优先展示
      if (_cfgResp && _cfgResp.message) { toast(_cfgResp.message); }
      else { toast('已保存'); }
    
    // 如果修改了API Key或URL，显示重启提醒
    if (hasApiKeyChange || hasUrlChange) {
      modal('⚠️ 重要提醒', `
        <div style="background:#fffbeb;border:2px solid #f59e0b;border-radius:8px;padding:16px;margin-bottom:16px;">
          <div style="font-size:16px;font-weight:700;color:#b45309;margin-bottom:12px;">🔄 请重启后端服务</div>
          <div style="font-size:13px;color:#92400e;line-height:1.8;">
            您修改了 <b>API Key</b> 或 <b>API URL</b> 配置，这些配置在多个独立进程中使用。<br><br>
            为确保所有进程都能正确使用新配置，请：<br>
            1. <b>退出当前程序或关闭后端服务</b><br>
            2. <b>重新启动后端服务</b><br><br>
            否则可能出现部分请求仍使用旧配置的情况。
          </div>
        </div>
        <div style="font-size:12px;color:#6b7280;">
          💡 限流设置（RPM、并发数等）修改后即时生效，无需重启。
        </div>
      `, null, { okText: '我知道了', hideCancel: true });
      }
      loadAdminTab('config');
    } catch (e) { toast(e.message || '保存失败', 'error'); }
    finally { btn.disabled = false; btn.textContent = '保存配置'; }
  };
}

// ============= 账号设置 =============
async function tabAccount(c) {
  const myGen = _adminTabGen;
  c.innerHTML = `
    <div class="card" style="max-width:560px;">
      <h2>🔐 账号设置</h2>
      <p style="font-size:12px;color:#6b7280;margin-bottom:16px;">
        修改管理员用户名或密码。修改成功后当前登录状态将立即失效，需使用新凭据重新登录。
      </p>
      <div class="form-group"><label>当前用户名</label><input value="${escapeHtml(State.profile?.username || '')}" disabled /></div>
      <div class="form-group">
        <label>新用户名（可留空）</label>
        <input id="acc-username" placeholder="3-32 个字符" />
      </div>
      <div class="form-group">
        <label>当前密码（必填）</label>
        <input id="acc-old-pass" type="password" placeholder="请输入当前密码" />
      </div>
      <div class="form-group">
        <label>新密码（可留空）</label>
        <input id="acc-new-pass" type="password" placeholder="至少 12 位，请勿使用常见弱口令" />
      </div>
      <div class="form-group">
        <label>确认新密码</label>
        <input id="acc-confirm-pass" type="password" placeholder="再次输入新密码" />
      </div>
      <button class="btn btn-primary" id="acc-save">保存修改</button>
    </div>`;
  if (_adminTabGen !== myGen) return;
  $('#acc-save').onclick = async () => {
    const username = $('#acc-username').value.trim();
    const oldPass = $('#acc-old-pass').value;
    const newPass = $('#acc-new-pass').value;
    const confirmPass = $('#acc-confirm-pass').value;
    if (!oldPass) return toast('请输入当前密码', 'error');
    if (newPass && newPass !== confirmPass) return toast('两次输入的新密码不一致', 'error');
    const btn = $('#acc-save');
    btn.disabled = true;
    try {
      const r = await api('/admin/change-credentials', {
        method: 'POST',
        body: JSON.stringify({ old_password: oldPass, new_username: username, new_password: newPass }),
      });
      toast(r.message || '修改成功');
      // 旧 token 已被吊销（token_version 递增），跳回登录页
      setTimeout(() => logout(), 1200);
    } catch (e) {
      btn.disabled = false;
      toast(e.message || '修改失败', 'error');
    }
  };
}

// ============= 学生标签切换 =============
var _stuTabGen = 0;
function showStudentTab(tab) {
  ++_stuTabGen;
  State.studentTab = tab;
  nsSet('studentTab', tab);
  // V5.3 审查修复（P2）：切标签时暂停并回收结果音频 blob URL
  _disposeAudioResult();
  // 终审修复（P2-2）：切离文件管理页时移除其 document 级 Ctrl+S 监听——
  // 监听注册在 document 上，标签切换/body 重建不会自动清理，残留会触发
  // 已失效的 saveCurrentFile 闭包；进入 files 页时 renderFileManager 会重新注册
  if (State._fmKeyHandler) { document.removeEventListener('keydown', State._fmKeyHandler); State._fmKeyHandler = null; }
  const sidebar = document.querySelector('.sidebar');
  const mainArea = document.getElementById('student-main');
  const modelGroups = sidebar?.querySelectorAll('.model-search,.group-title,.model-list,.notice-text');
  const modeTabs = document.querySelector('.mode-tabs');
  const navSep = sidebar?.querySelector('.nav-sep');

  // 离开视频模式：仅清空结果 DOM，不清除 pendingVideo 记录——与 switchMode
  // （783 行）"离开视频模式仅停止轮询、不清除 pendingVideo"的设计保持一致：
  // 恢复分支 renderVideoPane 依赖该记录在切回 video 模式时自动恢复轮询
  // （审查 P1：原实现先 setPendingVideo(null)，切标签后生成结果永久丢失但
  // 上游已计费；记录由 pollVideoTask 在完成/失败/超时分支清理）
  if (State.currentMode === 'video' && tab !== 'chat') {
    const vr = $('#vid-result'); if (vr) { _recycleVideoResultBlobs(vr); vr.innerHTML = ''; }
  }

  if (tab === 'chat') {
    modelGroups?.forEach(el => el.style.display = '');
    if (navSep) navSep.style.display = '';
    if (modeTabs) modeTabs.style.display = '';
    if (mainArea) mainArea.style.display = '';
    switchMode(State.currentMode || 'chat');
  } else if (tab === 'files') {
    modelGroups?.forEach(el => el.style.display = 'none');
    if (navSep) navSep.style.display = 'none';
    if (modeTabs) modeTabs.style.display = 'none';
    if (mainArea) mainArea.style.display = '';
    renderFileManager(mainArea);
  } else if (tab === 'assignments') {
    modelGroups?.forEach(el => el.style.display = 'none');
    if (navSep) navSep.style.display = 'none';
    if (modeTabs) modeTabs.style.display = 'none';
    if (mainArea) mainArea.style.display = '';
    renderStudentAssignments(mainArea);
  } else if (tab === 'python-bank') {
    modelGroups?.forEach(el => el.style.display = 'none');
    if (navSep) navSep.style.display = 'none';
    if (modeTabs) modeTabs.style.display = 'none';
    if (mainArea) mainArea.style.display = '';
    renderPythonBank(mainArea);
  }
}

// ============= 学生文件管理器 =============

// ── PPTist 集成：iframe + postMessage ─────────────────
const PPTIST_BASE = '/pptist/index.html';
// viewerId → path 映射，供全局 pptxImported listener 使用
const _pptistViewerPaths = {};

// 全局单例：监听 pptxImported 事件，自动保存 JSON。
// 修复：从 renderFileManager 内移出——每次进入「文件」tab 都会重新注册该监听器且永不移除；
// 改为模块级注册一次，回调按 _pptistViewerPaths 当前状态处理（预留在其中的映射由各弹窗自行清理）
window.addEventListener('message', (e) => {
  if (e.origin !== window.location.origin) return;
  if (e.data.source !== 'pptist-embed' || e.data.action !== 'pptxImported' || !e.data.data) return;
  // 查找对应的 viewerId（iframe 还在 DOM 中的）
  for (const [vid, p] of Object.entries(_pptistViewerPaths)) {
    if (document.getElementById(vid + '-iframe')) {
      api('/student/workspace/pptist-save', {
        method: 'POST',
        body: JSON.stringify({ path: p, data: e.data.data })
      }).catch(() => {});
      delete _pptistViewerPaths[vid]; // 只处理一次
      break;
    } else {
      delete _pptistViewerPaths[vid]; // 清理已关闭的
    }
  }
});

async function renderFileManager(c) {
  const myStuGen = _stuTabGen;
  // 状态：当前浏览目录（相对路径）
  State._fmCwd = State._fmCwd || '';

  const iconFor = (name, isDir) => {
    if (isDir) return '📁';
    const ext = (name || '').split('.').pop().toLowerCase();
    const map = { py: '🐍', pyw: '🐍', js: '🟨', mjs: '🟨', cjs: '🟨', ts: '🔷', tsx: '🔷', java: '☕', cpp: '⚙️', c: '⚙️', cc: '⚙️', cxx: '⚙️', h: '⚙️', hpp: '⚙️', go: '🔵', rs: '🦀', rb: '💎', php: '🐘', swift: '🍎', kt: '🅱️', scala: '🔴', lua: '🌙', r: '📊', sql: '🗄️', json: '📋', md: '📝', markdown: '📝', txt: '📄', ipynb: '📓', csv: '📊', tsv: '📊', xml: '📰', yml: '⚙️', yaml: '⚙️', toml: '⚙️', cfg: '⚙️', ini: '⚙️', conf: '⚙️', env: '⚙️', properties: '⚙️', html: '🌐', htm: '🌐', css: '🎨', scss: '🎨', sass: '🎨', less: '🎨', vue: '💚', jsx: '⚛️', svelte: '🧡', sh: '💻', bash: '💻', zsh: '💻', bat: '💻', cmd: '💻', ps1: '💻', png: '🖼️', jpg: '🖼️', jpeg: '🖼️', gif: '🖼️', svg: '🖼️', bmp: '🖼️', webp: '🖼️', ico: '🖼️', pdf: '📕', xlsx: '📊', xls: '📊', doc: '📄', docx: '📄', ppt: '📽️', pptx: '📽️', ofd: '📕', zip: '📦', tar: '📦', gz: '📦', rar: '📦', '7z': '📦', mp3: '🎵', wav: '🎵', ogg: '🎵', flac: '🎵', aac: '🎵', m4a: '🎵', wma: '🎵', mp4: '🎬', avi: '🎬', mov: '🎬', mkv: '🎬', flv: '🎬', webm: '🎬', wmv: '🎬', exe: '⚙️', dll: '⚙️', so: '⚙️', dylib: '⚙️', apk: '📱', ipa: '📱', iso: '💿', dmg: '💿', img: '💿', db: '🗄️', sqlite: '🗄️', mdb: '🗄️', accdb: '🗄️', dockerfile: '🐳', make: '🔧', mk: '🔧', cmake: '🔧', gradle: '🔧', log: '📋', bin: '📄', dat: '📄' };
    return map[ext] || '📄';
  };
  const fmtSize = (bytes) => {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
  };

  const buildBreadcrumb = (cwd) => {
    if (!cwd) return '<span style="color:#6b7280;">📁 根目录</span>';
    const parts = cwd.split('/');
    let html = '<span style="cursor:pointer;color:#3b82f6;" data-nav="">📁 根目录</span>';
    let accum = '';
    parts.forEach((p, i) => {
      accum += (accum ? '/' : '') + p;
      html += ` <span style="color:#9ca3af;">/</span> <span style="cursor:pointer;color:#3b82f6;" data-nav="${escapeHtml(accum)}">${escapeHtml(p)}</span>`;
    });
    return html;
  };

  const renderList = (items) => {
    if (!items || items.length === 0) return '<div style="color:#9ca3af;padding:40px 20px;text-align:center;"><div style="font-size:32px;margin-bottom:8px;">📂</div><div style="font-size:13px;">空目录</div><div style="font-size:11px;margin-top:4px;">点击上方按钮创建文件或上传</div></div>';
    const mkPath = (name) => escapeHtml(State._fmCwd ? State._fmCwd + '/' + name : name);
    let h = '<div style="font-size:11px;color:#9ca3af;padding:6px 8px;border-bottom:1px solid #e5e7eb;display:flex;align-items:center;"><span style="width:28px;"></span><span style="flex:1;">名称</span><span style="width:70px;text-align:right;">大小</span><span style="flex:0 0 190px;text-align:center;">操作</span></div>';
    items.forEach(item => {
      const isDir = item.type === 'dir';
      const icon = iconFor(item.name, isDir);
      const fp = mkPath(item.name);
      h += `<div style="display:flex;align-items:center;padding:6px 8px;border-bottom:1px solid #f3f4f6;cursor:pointer;font-size:13px;transition:background .15s;border-radius:4px;" data-path="${fp}" data-type="${item.type}" onmouseover="this.style.background='#f0f4ff'" onmouseout="this.style.background=''">
        <span style="width:28px;font-size:16px;">${icon}</span>
        <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;${isDir?'font-weight:600;color:#1e40af;':''}">${escapeHtml(item.name)}</span>
        <span style="width:70px;text-align:right;font-size:11px;color:#9ca3af;">${isDir ? '文件夹' : fmtSize(item.size)}</span>
        <span class="fm-actions" style="flex:0 0 190px;text-align:center;display:flex;gap:3px;justify-content:center;" onclick="event.stopPropagation();">
          ${!isDir ? `<button class="btn btn-sm" style="font-size:10px;padding:2px 6px;background:#eff6ff;border:1px solid #bfdbfe;color:#2563eb;border-radius:4px;" data-pv="${fp}" title="预览">👁 预览</button>` : ''}
          ${!isDir ? `<button class="btn btn-sm" style="font-size:10px;padding:2px 6px;background:#f0fdf4;border:1px solid #86efac;color:#166534;border-radius:4px;" data-dl="${fp}" title="下载">⬇</button>` : ''}
          ${!isDir && [...['mp3','wav','flac','ogg','aac','m4a','wma','aiff'], ...['png','jpg','jpeg','webp','gif','bmp']].includes(item.name.split('.').pop().toLowerCase()) ? `<button class="btn btn-sm ws-copy-link-btn" style="font-size:10px;padding:2px 6px;background:#fdf4ff;border:1px solid #e879f9;color:#86198f;border-radius:4px;" data-fp="${fp}" title="复制公开链接（用于翻唱参考音频 / 图生图参考图片等）">🔗</button>` : ''}
          ${!isDir ? `<button class="btn btn-sm" style="font-size:10px;padding:2px 6px;background:#f3e8ff;border:1px solid #d8b4fe;color:#6b21a8;border-radius:4px;" data-mv="${fp}" title="移动到其他目录（生成文件移出 generated_ 目录即可永久保留）">📁</button>` : ''}
          <button class="btn btn-sm" style="font-size:10px;padding:2px 6px;background:#fefce8;border:1px solid #fde68a;color:#92400e;border-radius:4px;" data-rn="${fp}" title="重命名">✏️</button>
          <button class="btn btn-sm" style="font-size:10px;padding:2px 6px;background:#fef2f2;border:1px solid #fecaca;color:#dc2626;border-radius:4px;" data-del="${fp}" title="删除">✕</button>
        </span>
      </div>`;
    });
    return h;
  };

  let cachedTree = null;
  let cachedCap = null;
  let cachedUploadEnabled = true;
  let cachedWsEnabled = true;

  const loadDir = async (forceRefresh = false) => {
    try {
      if (forceRefresh || !cachedTree) {
        const [treeRes, cap] = await Promise.all([
          _getWsTree(forceRefresh),
          api('/student/workspace/capacity').catch(() => ({ used_mb: 0, quota_mb: 50, usage_pct: 0 })),
        ]);
        cachedTree = treeRes.files || treeRes;
        cachedUploadEnabled = treeRes.upload_enabled !== undefined ? treeRes.upload_enabled : true;
        cachedWsEnabled = treeRes.ws_enabled !== undefined ? treeRes.ws_enabled : true;
        cachedCap = cap;
      }
      if (_stuTabGen !== myStuGen) return;
      const tree = cachedTree;
      const cap = cachedCap;
      const uploadEnabled = cachedUploadEnabled;
      const wsEnabled = cachedWsEnabled;
      const canModify = wsEnabled && uploadEnabled;

      const uploadBtn = $('#fm-upload');
      const newFileBtn = $('#fm-new-file');
      const newDirBtn = $('#fm-new-dir');
      if (uploadBtn) {
        uploadBtn.disabled = !canModify;
        uploadBtn.style.opacity = canModify ? '1' : '0.5';
        uploadBtn.title = wsEnabled ? (uploadEnabled ? '' : '上传功能已被禁用') : '网盘功能已被禁用';
      }
      if (newFileBtn) {
        newFileBtn.disabled = !canModify;
        newFileBtn.style.opacity = canModify ? '1' : '0.5';
        newFileBtn.title = wsEnabled ? (uploadEnabled ? '' : '上传功能已被禁用') : '网盘功能已被禁用';
      }
      if (newDirBtn) {
        newDirBtn.disabled = !canModify;
        newDirBtn.style.opacity = canModify ? '1' : '0.5';
        newDirBtn.title = wsEnabled ? (uploadEnabled ? '' : '上传功能已被禁用') : '网盘功能已被禁用';
      }

      $('#fm-cap-bar').style.width = Math.min(cap.usage_pct, 100) + '%';
      $('#fm-cap-text').textContent = `${cap.used_mb} MB / ${cap.quota_mb} MB`;
      if (cap.usage_pct > 80) $('#fm-cap-bar').style.background = '#ef4444';
      else if (cap.usage_pct > 60) $('#fm-cap-bar').style.background = '#f59e0b';
      else $('#fm-cap-bar').style.background = '#10b981';

      if (!wsEnabled) {
        State._fmCwd = '';
        closeEditor();
        $('#fm-goback').style.display = 'none';
        $('#fm-breadcrumb').innerHTML = '';
        $('#fm-list').innerHTML = '<div style="text-align:center;padding:40px 16px;color:#6b7280;font-size:14px;">网盘功能已被教师关闭</div>';
        return;
      }

      let items = tree;
      if (State._fmCwd) {
        const parts = State._fmCwd.split('/');
        for (const p of parts) {
          const found = items.find(x => x.name === p && x.type === 'dir');
          items = found ? (found.children || []) : [];
          if (!items.length) break;
        }
      }
      $('#fm-goback').style.display = State._fmCwd ? '' : 'none';
      $('#fm-breadcrumb').innerHTML = buildBreadcrumb(State._fmCwd);
      $('#fm-list').innerHTML = renderList(items);

      $('#fm-breadcrumb').querySelectorAll('[data-nav]').forEach(el => {
        el.onclick = () => { State._fmCwd = el.dataset.nav; closeEditor(); loadDir(); };
      });
      $('#fm-list').querySelectorAll('[data-path]').forEach(row => {
        row.onclick = () => {
          const p = row.dataset.path, t = row.dataset.type;
          if (t === 'dir') { State._fmCwd = p; closeEditor(); loadDir(); }
          else openFile(p);
        };
      });
      $('#fm-list').querySelectorAll('[data-pv]').forEach(b => {
        b.onclick = async () => {
          const p = b.dataset.pv;
          const ext = (p || '').split('.').pop().toLowerCase();
          // 仅支持下载的格式（OLE2/压缩/可执行文件等无法在线预览）
          const downloadOnlyExts = ['doc', 'xls', 'ppt', 'zip', 'rar', '7z', 'tar', 'gz', 'exe', 'msi', 'dll', 'apk', 'ipa', 'bin', 'dat'];
          // 原生浏览器可直接预览的格式
          const nativeExts = ['mp3','mp4','webm','ogg','wav','avi','mov','mkv','flv','html','htm','png','jpg','jpeg','gif','svg','webp','bmp'];
          // JitViewer 支持的文档格式
          const jitExts = ['pdf','docx','xlsx','ofd','txt','md','markdown','csv'];
          // PPTist 支持的格式
          const pptistExts = ['pptx'];
          // 旧版格式 → 仅下载
          if (downloadOnlyExts.includes(ext)) {
            modal('此格式无法在线预览', `
              <div style="text-align:center;padding:20px;">
                <div style="font-size:48px;margin-bottom:16px;">⬇️</div>
                <div style="font-size:15px;color:#374151;margin-bottom:8px;">此文件无法在线预览（.${ext}）</div>
                <div style="font-size:13px;color:#6b7280;margin-bottom:20px;">该文件类型不支持在浏览器中直接预览。<br>请下载后使用本地软件打开。</div>
                <button class="btn btn-primary" id="dl-legacy" style="padding:8px 20px;">⬇ 下载文件</button>
              </div>`, null, { width: '420px', hideCancel: true, okText: '关闭' });
            $('#dl-legacy') && ($('#dl-legacy').onclick = () => { downloadFile(p); _closeModalRoot(); });
            return;
          }
          if (nativeExts.includes(ext)) {
            try {
              const r = await api(`/student/workspace/read?path=${encodeURIComponent(p)}`);
              const rawUrl = r.raw_url || '';
              if (['mp3','wav'].includes(ext)) {
                // 修复：rawUrl 统一转义（属性转义不会破坏 URL 内容，防注入）
                modal('预览: ' + p, `<div style="display:flex;align-items:center;justify-content:center;height:100%;"><audio controls autoplay style="width:80%;"><source src="${escapeHtml(String(rawUrl))}" type="audio/${ext}"></audio></div>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
              } else if (['mp4','webm','ogg','avi','mov','mkv','flv'].includes(ext)) {
                modal('预览: ' + p, `<div style="display:flex;align-items:center;justify-content:center;height:100%;"><video controls autoplay style="max-width:100%;max-height:100%;"><source src="${escapeHtml(String(rawUrl))}" type="video/${ext}"></video></div>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
              } else if (['html','htm'].includes(ext)) {
                // 修复：与管理端预览一致，加 sandbox（空属性=全限制），防学生 HTML 页内脚本越权
                modal('预览: ' + p, `<iframe src="${escapeHtml(String(rawUrl))}" sandbox="" style="width:100%;height:100%;border:none;border-radius:6px;"></iframe>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
              } else {
                modal('预览: ' + p, `<div style="text-align:center;display:flex;align-items:center;justify-content:center;height:100%;"><img src="${escapeHtml(String(rawUrl))}" style="max-width:100%;max-height:100%;object-fit:contain;" /></div>`, ()=>{}, {okText:'关闭',width:'75vw',height:'75vh'});
              }
              return;
            } catch (e) { }
          }
          // 使用 JitViewer 预览文档格式（SDK 按需加载，不阻塞首屏）
          if (jitExts.includes(ext)) {
            await loadJitViewer();
            if (!window.JitViewer) {
              modal('预览组件加载失败', `
                <div style="text-align:center;padding:20px;">
                  <div style="font-size:48px;margin-bottom:16px;">⚠️</div>
                  <div style="font-size:15px;color:#374151;margin-bottom:16px;">文档预览组件加载失败，可下载后本地查看</div>
                  <button class="btn btn-primary" id="dl-jit-fallback" style="padding:8px 20px;">⬇ 下载文件</button>
                </div>`, null, { width: '420px', hideCancel: true, okText: '关闭' });
              $('#dl-jit-fallback') && ($('#dl-jit-fallback').onclick = () => { downloadFile(p); _closeModalRoot(); });
              return;
            }
            try {
              const pv = await api(`/student/workspace/preview-url?path=${encodeURIComponent(p)}`);
              if (pv.url && pv.mode === 'jit-viewer') {
                const viewerId = 'jit-viewer-' + Date.now();
                modal('预览: ' + p, `<div id="${viewerId}" style="width:100%;height:100%;"></div>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
                // 延迟初始化 JitViewer（等待 modal DOM 渲染）
                setTimeout(async () => {
                  const container = document.getElementById(viewerId);
                  if (!container) return;
                  try {
                    // 对于 OLE2 格式（.xls），JitViewer 通过 URL 加载会因 fetchWithProxy
                    // 无法正确解析复合文档结构。先 fetch 为 File 对象再传入即可解决。
                    let fileSrc = pv.url;
                    if (ext === 'xls') {
                      try {
                        const r = await fetch(pv.url);
                        const blob = await r.blob();
                        fileSrc = new File([blob], pv.filename || 'file.xls', { type: 'application/vnd.ms-excel' });
                      } catch (e) { /* fallback to URL */ }
                    }
                    const viewer = JitViewer.createViewer({
                      target: container,
                      file: fileSrc,
                      filename: pv.filename || p.split('/').pop(),
                      toolbar: true,
                      theme: 'light',
                      width: '100%',
                      height: '100%',
                      onError: (err) => _jitViewerOnError(err),
                    });
                    viewer.mount();
                  } catch (e) { toast('预览加载失败: ' + e.message, 'error'); }
                }, 100);
                return;
              }
            } catch (e) { }
          }
          // PPTist preview for newly uploaded PPTX files.
          if (pptistExts.includes(ext)) {
            openPPTistPreview(p, p.split('/').pop());
            return;
          }
          // 降级：文本/代码文件直接读取显示。
          // 修复：删除图片 base64 降级分支——read 接口对二进制文件返回空串，
          // btoa(r.content) 生成空 data URI 必破图；图片已由上方 nativeExts 分支用 raw_url 预览，此处不再重复处理
          try {
            const r = await api(`/student/workspace/read?path=${encodeURIComponent(p)}`);
            modal('预览: ' + p, `<pre style="height:100%;overflow:auto;background:#1e1e1e;color:#d4d4d4;padding:12px;border-radius:6px;font-size:13px;white-space:pre-wrap;font-family:Consolas,monospace;tab-size:4;">${escapeHtml(r.content)}</pre>`, ()=>{}, {okText:'关闭',width:'75vw',height:'75vh'});
          } catch (e) { toast(e.message, 'error'); }
        };
      });
      // 终审修复（P1-2）：移动到其他目录——生成文件（generated_images/
      // generated_audio/）移出后即可永久保留，不被 2 小时自动清理
      $('#fm-list').querySelectorAll('[data-mv]').forEach(b => {
        b.onclick = () => {
          const p = b.dataset.mv;
          const dirs = [];
          const collectDirs = (items, prefix) => {
            for (const it of items || []) {
              if (it.type !== 'dir') continue;
              const dp = prefix ? prefix + '/' + it.name : it.name;
              dirs.push(dp);
              collectDirs(it.children, dp);
            }
          };
          collectDirs(cachedTree, '');
          modal('移动到…', `
            <div class="form-group"><label>选择目标目录</label>
            <select id="fm-mv-dest" style="width:100%;padding:6px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;max-height:200px;">
              <option value="">/（网盘根目录）</option>
              ${dirs.map(d => `<option value="${escapeHtml(d)}">/${escapeHtml(d)}</option>`).join('')}
            </select></div>
            <div style="font-size:12px;color:#6b7280;margin-top:6px;line-height:1.6;">💡 从 <code>generated_images/</code>、<code>generated_audio/</code> 移出即可<strong>永久保留</strong>（该目录文件 2 小时后自动清理，每类最多保留 5 个）</div>
          `, async () => {
            // V5.1 审查修复（P2）：dest 为空串是合法值（网盘根目录，后端明确支持
            // dest_dir=""），原 `if (!dest)` 把"移动到根目录"误判为未选择而永远失败
            const dest = document.getElementById('fm-mv-dest')?.value ?? '';
            try {
              await api('/student/workspace/move', { method: 'POST', body: JSON.stringify({ path: p, dest_dir: dest }) });
              if (currentFile === p) { currentFile = null; closeEditor(); }
              toast('已移动'); cachedTree = null; loadDir(true);
            } catch (e) { toast(e.message, 'error'); }
            return false;
          });
        };
      });
      $('#fm-list').querySelectorAll('[data-rn]').forEach(b => {
        b.onclick = () => {
          const p = b.dataset.rn;
          const oldName = p.split('/').pop();
          modal('重命名', `<div class="form-group"><label>新名称</label><input id="rn-name" value="${escapeHtml(oldName)}" /></div>`, async () => {
            const nn = $('#rn-name').value.trim();
            if (!nn || nn === oldName) return;
            try {
              await api('/student/workspace/rename', { method:'POST', body: JSON.stringify({ path: p, new_name: nn }) });
              if (currentFile === p) { currentFile = null; closeEditor(); }
              toast('已重命名'); cachedTree = null; loadDir(true);
            } catch (e) { toast(e.message, 'error'); }
          });
        };
      });
      $('#fm-list').querySelectorAll('[data-dl]').forEach(b => {
        b.onclick = async () => downloadWsFile(b.dataset.dl);
      });
      $('#fm-list').querySelectorAll('[data-del]').forEach(b => {
        b.onclick = () => {
          const p = b.dataset.del;
          confirmDlg(`确定删除 "${p}"？此操作不可恢复。`, async () => {
            try {
              await api('/student/workspace/delete', { method: 'DELETE', body: JSON.stringify({ path: p }) });
              if (currentFile === p) closeEditor();
              toast('已删除'); cachedTree = null; loadDir(true);
            } catch (e) { toast(e.message, 'error'); }
          });
        };
      });
      bindCopyLinkButtons();
    } catch (e) { toast(e.message, 'error'); }
  };

  // V5.0（P3-8）：局部函数改名 downloadWsFile——原局部定义 downloadFile(path)
  // 与全局 downloadFile(url, filename) 同名不同签名（易被后续维护误用）；
  // 本函数仅接受网盘相对路径，内部自行拼接 /student/workspace/read。
  const downloadWsFile = async (path) => {
    try {
      const ext = (path || '').split('.').pop().toLowerCase();
      const binaryExts = ['xlsx','xls','doc','docx','ppt','pptx','pdf','zip','tar','gz','rar','7z','exe','dll','so','dylib','bin','dat','db','sqlite','mdb','accdb','apk','ipa','dmg','iso','img','mp3','mp4','webm','ogg','wav','avi','mov','mkv','flv','png','jpg','jpeg','gif','svg','webp','bmp','ico'];
      if (binaryExts.includes(ext)) {
        const r = await api(`/student/workspace/read?path=${encodeURIComponent(path)}`);
        const rawUrl = r.raw_url || '';
        if (rawUrl) {
          // 终审修复：a 未挂载到 DOM 直接 click，Firefox 下下载无反应——
          // 与库内 downloadWsFile 模式对齐：appendChild → click → 延时移除
          const a = document.createElement('a');
          a.href = rawUrl;
          a.download = path.split('/').pop();
          a.style.display = 'none';
          document.body.appendChild(a);
          a.click();
          setTimeout(() => { a.remove(); }, 1000);
          toast('下载已开始');
        } else {
          toast('无法获取下载链接', 'error');
        }
      } else {
        const r = await api(`/student/workspace/read?path=${encodeURIComponent(path)}`);
        const blob = new Blob([r.content], { type: 'text/plain;charset=utf-8' });
        const blobUrl = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = blobUrl; a.download = path.split('/').pop();
        a.style.display = 'none';
        document.body.appendChild(a);
        a.click();
        // 终审修复：click 后立即 revokeObjectURL 在 Firefox 下会中止下载——
        // 延时到 1s 后再释放（与库内 downloadWsFile 一致）
        setTimeout(() => { a.remove(); URL.revokeObjectURL(blobUrl); }, 1000);
        toast('下载完成');
      }
    } catch (e) { toast(e.message, 'error'); }
  };

  let currentFile = null;
  const getLangFromPath = (path) => {
    const ext = (path || '').split('.').pop().toLowerCase();
    const langMap = {
      py: 'python', pyw: 'python',
      js: 'javascript', mjs: 'javascript', cjs: 'javascript',
      ts: 'typescript', tsx: 'typescript',
      java: 'java',
      c: 'c', h: 'c',
      cpp: 'cpp', cc: 'cpp', cxx: 'cpp', hpp: 'cpp', hh: 'cpp',
      cs: 'csharp',
      go: 'go',
      rs: 'rust',
      rb: 'ruby',
      php: 'php',
      swift: 'swift',
      kt: 'kotlin', kts: 'kotlin',
      scala: 'scala',
      lua: 'lua',
      r: 'r',
      sql: 'sql',
      html: 'html', htm: 'html',
      css: 'css',
      scss: 'scss', sass: 'sass',
      less: 'less',
      xml: 'xml', xaml: 'xml',
      json: 'json',
      yaml: 'yaml', yml: 'yaml',
      md: 'markdown', markdown: 'markdown',
      sh: 'bash', bash: 'bash', zsh: 'bash',
      ps1: 'powershell',
      bat: 'batch', cmd: 'batch',
      dockerfile: 'dockerfile',
      make: 'makefile', mk: 'makefile',
      cmake: 'cmake',
      ini: 'ini', cfg: 'ini', conf: 'ini',
      toml: 'toml',
      vue: 'vue',
      jsx: 'jsx',
      svelte: 'svelte',
    };
    return langMap[ext] || 'plaintext';
  };
  const isEditableFile = (path) => {
    const ext = (path || '').split('.').pop().toLowerCase();
    const editableExts = [
      'py', 'pyw', 'js', 'mjs', 'cjs', 'ts', 'tsx', 'java', 'c', 'h', 'cpp', 'cc', 'cxx', 'hpp', 'hh',
      'cs', 'go', 'rs', 'rb', 'php', 'swift', 'kt', 'kts', 'scala', 'lua', 'r',
      'sql', 'html', 'htm', 'css', 'scss', 'sass', 'less', 'xml', 'xaml',
      'json', 'yaml', 'yml', 'md', 'markdown', 'txt', 'log', 'sh', 'bash', 'zsh', 'ps1', 'bat', 'cmd',
      'dockerfile', 'make', 'mk', 'cmake', 'ini', 'cfg', 'conf', 'toml', 'vue', 'jsx', 'svelte',
      'ipynb', 'env', 'gitignore', 'dockerignore', 'editorconfig', 'eslintrc', 'prettierrc',
      'properties', 'gradle', 'm', 'mm', 'pl', 'pm', 'tcl', 'awk', 'sed',
      'csv', 'tsv', 'asm', 's', 'wasm', 'wat', 'lisp', 'el', 'clj', 'cljs', 'hs', 'erl', 'ex', 'exs',
      'jl', 'nim', 'cr', 'd', 'f90', 'f95', 'f03', 'cob', 'cbl', 'pas', 'pp', 'inc', 'bas',
      'asp', 'aspx', 'jsp', 'jspx', 'php3', 'php4', 'php5', 'phtml', 'cfm', 'cfc', 'plsql',
      'abap', 'scp', 'sas', 'st', 'do', 'ado', 'rmd', 'org', 'rst', 'tex', 'bib', 'cls', 'sty',
      'dtx', 'ins', 'lhs', 'agda', 'idr', 'lagda', 'lidr', 'v', 'sv', 'vh', 'vhd', 'vhdl',
      'verilog', 'systemverilog', 'ucf', 'qsf', 'sdc', 'xdc', 'tcl', 'do', 'ucf',
    ];
    return editableExts.includes(ext);
  };

  /**
   * 向 PPTist iframe 加载数据。
   * 优先使用已有的 JSON；若无则传入原始 PPTX URL，让 PPTist 用 pptxtojson 高保真解析。
   */
  const loadPPTistData = async (iframe, path) => {
    // 1) 先尝试已有的 JSON 数据
    try {
      const r = await api(`/student/workspace/pptist-data?path=${encodeURIComponent(path)}`);
      if (r.ok && r.data && r.data._v) {
        // 已有高质量版本 JSON
        try {
          iframe.contentWindow.postMessage({ source: 'pptist-host', action: 'load', slidesData: r.data }, window.location.origin);
        } catch (e) {
          console.error('PPTist postMessage (JSON data) failed:', e.message);
        }
        return;
      }
    } catch (e) {}

    // 2) 无 JSON → 传入原始 PPTX URL，浏览器内解析
    try {
      const info = await api(`/student/workspace/pptist-info?path=${encodeURIComponent(path)}`);
      if (info.original_url) {
        // 只发送可序列化的基本数据，避免 DataCloneError
        const msg = {
          source: 'pptist-host',
          action: 'loadPPTX',
          url: String(info.original_url),
          filename: String(info.filename || path.split('/').pop()),
        };
        try {
          iframe.contentWindow.postMessage(msg, window.location.origin);
        } catch (e) {
          console.error('PPTist postMessage (PPTX URL) failed:', e.message);
        }
        return;
      }
    } catch (e) {
      console.error('PPTist loadPPTX error:', e);
    }
  };

  // 监听 pptxImported 事件，将解析结果保存到后端
  const handlePPTistImport = (e, path) => {
    if (e.data.source === 'pptist-embed' && e.data.action === 'pptxImported' && e.data.data) {
      api('/student/workspace/pptist-save', {
        method: 'POST',
        body: JSON.stringify({ path: path, data: e.data.data })
      }).catch(() => {});
    }
  };

  const openPPTistPreview = async (path, filename) => {
    const viewerId = 'pptist-preview-' + Date.now();
    _pptistViewerPaths[viewerId] = path;
    // 模态窗关闭时清理可能残留的 listener
    let _cleaned = false;
    const _cleanup = () => {
      if (_cleaned) return; _cleaned = true;
      window.removeEventListener('message', onMsg);
      delete _pptistViewerPaths[viewerId];
    };
    modal('预览: ' + (filename || path), `
      <div id="${viewerId}" style="width:100%;height:100%;display:flex;flex-direction:column;">
        <iframe id="${viewerId}-iframe" src="${PPTIST_BASE}?mode=embed&submode=preview" style="width:100%;height:100%;border:none;border-radius:4px;"></iframe>
      </div>`, _cleanup, {okText:'关闭',hideCancel:true,width:'85vw',height:'85vh', onClose: _cleanup});

    const onMsg = (e) => {
      if (e.origin !== window.location.origin) return;
      if (e.data.source === 'pptist-embed' && e.data.action === 'ready') {
        _cleanup();
        const iframe = document.getElementById(`${viewerId}-iframe`);
        if (iframe) loadPPTistData(iframe, path).catch(err => console.error('PPTist preview load error:', err));
      }
    };
    window.addEventListener('message', onMsg);
  };

  let _pptistImportListener = null;  // 单例，避免重复添加
  let _pptistSaveListener = null;    // 保存数据监听（关闭时统一移除，防残留）
  const openPPTistEditor = async (path, filename) => {
    // 先移除旧 listener（每次只保留当前编辑器实例的）
    if (_pptistImportListener) { window.removeEventListener('message', _pptistImportListener); _pptistImportListener = null; }
    const viewerId = 'pptist-editor-' + Date.now();
    _pptistViewerPaths[viewerId] = path;
    let _cleaned = false;
    const _cleanup = () => {
      if (_cleaned) return; _cleaned = true;
      window.removeEventListener('message', onMsg);
      if (_pptistImportListener) { window.removeEventListener('message', _pptistImportListener); _pptistImportListener = null; }
      if (_pptistSaveListener) { window.removeEventListener('message', _pptistSaveListener); _pptistSaveListener = null; }
      delete _pptistViewerPaths[viewerId];
    };
    modal('编辑: ' + (filename || path), `
      <div id="${viewerId}" style="width:100%;height:100%;display:flex;flex-direction:column;">
        <div style="display:flex;align-items:center;gap:8px;padding:6px 12px;background:#f8f9fa;border-bottom:1px solid #e0e0e0;">
          <span style="font-size:13px;font-weight:600;">📝 ${escapeHtml(filename || path)}</span>
          <span style="flex:1;"></span>
          <button class="btn btn-sm" id="${viewerId}-save" style="background:#2563eb;color:#fff;border:none;border-radius:4px;padding:4px 12px;">💾 保存</button>
          <button class="btn btn-sm" id="${viewerId}-play" style="background:#059669;color:#fff;border:none;border-radius:4px;padding:4px 12px;">▶ 播放</button>
        </div>
        <iframe id="${viewerId}-iframe" src="${PPTIST_BASE}?mode=embed&submode=editor" style="flex:1;width:100%;border:none;border-radius:0 0 4px 4px;"></iframe>
      </div>`, null, {okText:'关闭编辑器',hideCancel:true,width:'90vw',height:'90vh',
      // 终审十八批（P1）：清理挂 opts.onClose——第 3 参 onConfirm 仅按钮触发，
      // Esc/遮罩关闭不执行（编辑器此处还泄漏 import/save 两个监听器）
      onClose: _cleanup});

    const onMsg = (e) => {
      if (e.origin !== window.location.origin) return;
      if (e.data.source === 'pptist-embed' && e.data.action === 'ready') {
        window.removeEventListener('message', onMsg);
        const iframe = document.getElementById(`${viewerId}-iframe`);
        if (iframe) loadPPTistData(iframe, path).catch(err => console.error('PPTist editor load error:', err));
      }
    };
    window.addEventListener('message', onMsg);
    _pptistImportListener = (e) => {
      if (e.origin !== window.location.origin) return;
      handlePPTistImport(e, path);
    };
    window.addEventListener('message', _pptistImportListener);

    // 保存按钮
    setTimeout(() => {
      const saveBtn = document.getElementById(`${viewerId}-save`);
      const playBtn = document.getElementById(`${viewerId}-play`);
      const iframe = document.getElementById(`${viewerId}-iframe`);
      if (saveBtn && iframe) {
        saveBtn.onclick = () => {
          iframe.contentWindow.postMessage({ source: 'pptist-host', action: 'getData' }, window.location.origin);
          const listener = (e) => {
            if (e.origin !== window.location.origin) return;
            if (e.data.source === 'pptist-embed' && e.data.action === 'data') {
              window.removeEventListener('message', listener);
              _pptistSaveListener = null;
              api('/student/workspace/pptist-save', {
                method: 'POST',
                body: JSON.stringify({ path: path, data: e.data.data })
              }).then(() => toast('已保存')).catch(e => toast('保存失败: ' + e.message, 'error'));
            }
          };
          _pptistSaveListener = listener;  // 供 _cleanup 统一移除（防弹窗提前关闭残留）
          window.addEventListener('message', listener);
        };
      }
      if (playBtn && iframe) {
        playBtn.onclick = () => {
          iframe.contentWindow.postMessage({ source: 'pptist-host', action: 'play' }, window.location.origin);
        };
      }
    }, 600);
  };

  const openPPTistPlayer = async (path, filename) => {
    const viewerId = 'pptist-player-' + Date.now();
    _pptistViewerPaths[viewerId] = path;
    // 修复：弹窗在 iframe ready 前关闭时监听器永久残留——关闭回调统一清理
    let _cleaned = false;
    const _cleanup = () => {
      if (_cleaned) return; _cleaned = true;
      window.removeEventListener('message', onMsg);
      delete _pptistViewerPaths[viewerId];
    };
    modal('播放: ' + (filename || path), `
      <div id="${viewerId}" style="width:100%;height:100%;display:flex;flex-direction:column;">
        <iframe id="${viewerId}-iframe" src="${PPTIST_BASE}?mode=embed&submode=player" style="width:100%;height:100%;border:none;border-radius:4px;"></iframe>
      </div>`, null, {okText:'关闭',hideCancel:true,width:'90vw',height:'90vh',
      // 终审十八批（P1）：同编辑器——清理挂 onClose，Esc/遮罩关闭也能回收监听器
      onClose: _cleanup});

    const onMsg = (e) => {
      if (e.origin !== window.location.origin) return;
      if (e.data.source === 'pptist-embed' && e.data.action === 'ready') {
        window.removeEventListener('message', onMsg);
        const iframe = document.getElementById(`${viewerId}-iframe`);
        if (iframe) loadPPTistData(iframe, path).catch(err => console.error('PPTist player load error:', err));
      }
    };
    window.addEventListener('message', onMsg);
  };

  // 文件列表中的 PPTist 预览按钮处理（预览/编辑/播放）
  const handlePPTistFile = async (path, mode) => {
    const filename = path.split('/').pop();
    // 不检查 has_pptist — 若 JSON 不存在，loadPPTistData 会自动用 loadPPTX 浏览器解析
    if (mode === 'preview') openPPTistPreview(path, filename);
    else if (mode === 'editor') openPPTistEditor(path, filename);
    else if (mode === 'player') openPPTistPlayer(path, filename);
  };

  const openFile = async (path) => {
    const myStuGenForOpen = _stuTabGen;
    // V6.1：作业里的 题目.md 改为打开“查看题目”面板（Markdown + 题图），
    // 不再走 JitViewer——旧版相对图片路径在 JitViewer 里解析不到。
    const _qbM = /^作业\/.*_([0-9a-fA-F]{24})\/题目\.(?:md|txt)$/.exec(String(path || ''));
    if (_qbM) { viewAssignmentQuestion(_qbM[1]); return; }
    if (!isEditableFile(path)) {
      const ext = (path || '').split('.').pop().toLowerCase();
      const fileName = (path || '').split('/').pop();
      const extNames = {
        xlsx: 'Excel表格', xls: 'Excel表格', docx: 'Word文档', doc: 'Word文档',
        pptx: 'PowerPoint演示文稿', ppt: 'PowerPoint演示文稿',
        pdf: 'PDF文档', zip: '压缩文件', tar: '压缩文件', gz: '压缩文件', rar: '压缩文件', '7z': '压缩文件',
        exe: '可执行程序', msi: '安装程序', dll: '动态链接库', so: '共享库', dylib: '动态库',
        png: '图片', jpg: '图片', jpeg: '图片', gif: '图片', bmp: '图片', webp: '图片', svg: '图片', ico: '图标',
        mp3: '音频', wav: '音频', ogg: '音频', flac: '音频', aac: '音频', m4a: '音频',
        mp4: '视频', avi: '视频', mov: '视频', mkv: '视频', flv: '视频', webm: '视频', wmv: '视频',
        db: '数据库', sqlite: '数据库', mdb: '数据库', accdb: '数据库',
        iso: '光盘镜像', dmg: '磁盘镜像', img: '磁盘镜像',
        jar: 'Java包', war: 'Java包', ear: 'Java包',
        apk: 'Android应用', ipa: 'iOS应用',
        bin: '二进制文件', dat: '数据文件',
      };
      const typeName = extNames[ext] || '二进制文件';
      const downloadOnlyExts2 = ['doc', 'xls', 'ppt'];
      const nativeExts = ['mp3','mp4','webm','ogg','wav','avi','mov','mkv','flv','html','htm','png','jpg','jpeg','gif','svg','webp','bmp'];
      const jitExts = ['pdf','docx','xlsx','ofd','txt','md','markdown','csv'];
      const pptistExtsDialog = ['pptx'];
      const canPreviewNative = nativeExts.includes(ext);
      if (jitExts.includes(ext)) await loadJitViewer();  // JitViewer SDK 按需加载（不阻塞首屏）
      const canJitPreview = jitExts.includes(ext) && window.JitViewer;
      const canPPTist = pptistExtsDialog.includes(ext);
      const canPreview = canPreviewNative || canJitPreview || canPPTist;

      let actionBtnsHtml = '';
      if (canPreviewNative) {
        actionBtnsHtml += '<button class="btn btn-sm" id="pv-unsupported" style="padding:8px 14px;background:#3b82f6;color:#fff;border:none;border-radius:6px;">👁 预览</button>';
      } else if (canJitPreview) {
        actionBtnsHtml += '<button class="btn btn-sm" id="pv-unsupported" style="padding:8px 14px;background:#3b82f6;color:#fff;border:none;border-radius:6px;">👁 预览</button>';
      }
      if (canPPTist) {
        actionBtnsHtml += '<button class="btn btn-sm" id="pptist-preview-btn" style="padding:8px 14px;background:#3b82f6;color:#fff;border:none;border-radius:6px;">👁 预览</button>';
        actionBtnsHtml += '<button class="btn btn-sm" id="pptist-edit-btn" style="padding:8px 14px;background:#7c3aed;color:#fff;border:none;border-radius:6px;">✏️ 编辑</button>';
        actionBtnsHtml += '<button class="btn btn-sm" id="pptist-play-btn" style="padding:8px 14px;background:#059669;color:#fff;border:none;border-radius:6px;">▶ 播放</button>';
      }

      modal('此文件不可在线编辑', `
        <div style="text-align:center;padding:20px;">
          <div style="font-size:48px;margin-bottom:16px;">${canPreview ? '📄' : '⚠️'}</div>
          <div style="font-size:15px;color:#374151;margin-bottom:12px;">此文件类型不支持在线编辑</div>
          <div style="font-size:13px;color:#6b7280;margin-bottom:20px;">
            <strong>${escapeHtml(fileName)}</strong><br>
            <span style="color:#9ca3af;">(${typeName} - .${ext})</span>
          </div>
          <div style="font-size:12px;color:#9ca3af;margin-bottom:16px;">${canPPTist ? '支持预览 / 在线编辑 / 幻灯片播放' : canPreview ? '可预览或下载后使用本地软件打开' : '请下载后使用本地软件打开查看'}</div>
          <div style="display:flex;justify-content:center;gap:8px;flex-wrap:wrap;">
            ${actionBtnsHtml}
            <button class="btn btn-primary" id="dl-unsupported" style="padding:8px 14px;">⬇ 下载文件</button>
          </div>
        </div>
      `, null, { width: '480px', hideCancel: true, okText: '关闭' });
      $('#dl-unsupported') && ($('#dl-unsupported').onclick = () => {
        downloadFile(path);
        _closeModalRoot();
      });
      if (canPreviewNative) {
        $('#pv-unsupported') && ($('#pv-unsupported').onclick = async () => {
          try {
            const r = await api(`/student/workspace/read?path=${encodeURIComponent(path)}`);
            const rawUrl = r.raw_url || '';
            // 修复（V4.4.4）：与 4398-4404 加固对齐——src 统一 escapeHtml 转义，
            // html iframe 补 sandbox=""（全限制），防网盘 HTML 文件页内脚本越权
            if (['mp3','wav'].includes(ext)) {
              modal('预览: ' + fileName, `<div style="display:flex;align-items:center;justify-content:center;height:100%;"><audio controls autoplay style="width:80%;"><source src="${escapeHtml(String(rawUrl))}" type="audio/${ext}"></audio></div>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
            } else if (['mp4','webm','ogg','avi','mov','mkv','flv'].includes(ext)) {
              modal('预览: ' + fileName, `<div style="display:flex;align-items:center;justify-content:center;height:100%;"><video controls autoplay style="max-width:100%;max-height:100%;"><source src="${escapeHtml(String(rawUrl))}" type="video/${ext}"></video></div>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
            } else if (['html','htm'].includes(ext)) {
              modal('预览: ' + fileName, `<iframe src="${escapeHtml(String(rawUrl))}" sandbox="" style="width:100%;height:100%;border:none;border-radius:6px;"></iframe>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
            } else {
              modal('预览: ' + fileName, `<div style="text-align:center;display:flex;align-items:center;justify-content:center;height:100%;"><img src="${escapeHtml(String(rawUrl))}" style="max-width:100%;max-height:100%;object-fit:contain;" /></div>`, ()=>{}, {okText:'关闭',width:'75vw',height:'75vh'});
            }
          } catch (e) { toast('预览失败: ' + e.message, 'error'); }
        });
      }
      if (canJitPreview) {
        $('#pv-unsupported') && ($('#pv-unsupported').onclick = async () => {
          try {
            const pv = await api(`/student/workspace/preview-url?path=${encodeURIComponent(path)}`);
            if (pv.url && pv.mode === 'jit-viewer') {
              const viewerId = 'jit-viewer-file-' + Date.now();
              modal('预览: ' + fileName, `<div id="${viewerId}" style="width:100%;height:100%;"></div>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
              setTimeout(async () => {
                const container = document.getElementById(viewerId);
                if (!container) return;
                try {
                  let fileSrc = pv.url;
                  if (ext === 'xls') {
                    try {
                      const r = await fetch(pv.url);
                      const blob = await r.blob();
                      fileSrc = new File([blob], pv.filename || fileName, { type: 'application/vnd.ms-excel' });
                    } catch (e) { /* fallback to URL */ }
                  }
                  const viewer = JitViewer.createViewer({
                    target: container,
                    file: fileSrc,
                    filename: pv.filename || fileName,
                    toolbar: true,
                    theme: 'light',
                    width: '100%',
                    height: '100%',
                    onError: (err) => _jitViewerOnError(err),
                  });
                  viewer.mount();
                } catch (e) { toast('预览加载失败: ' + e.message, 'error'); }
              }, 100);
            }
          } catch (e) { toast('预览失败: ' + e.message, 'error'); }
        });
      }
      if (canPPTist) {
        $('#pptist-preview-btn') && ($('#pptist-preview-btn').onclick = () => {
          _closeModalRoot();
          handlePPTistFile(path, 'preview');
        });
        $('#pptist-edit-btn') && ($('#pptist-edit-btn').onclick = () => {
          _closeModalRoot();
          handlePPTistFile(path, 'editor');
        });
        $('#pptist-play-btn') && ($('#pptist-play-btn').onclick = () => {
          // 终审修复（F2）：原直接清空 innerHTML，绕过 keydown/遮罩监听器移除
          // 与 onClose 清理（PPTist message 监听器/blob URL 不回收）
          _closeModalRoot();
          handlePPTistFile(path, 'player');
        });
      }
      return;
    }
    currentFile = path;
    $('#fm-editor-toolbar').style.display = 'flex';
    $('#fm-editor-path').textContent = path;
    $('#fm-preview').style.display = 'none';
    try {
      const r = await api(`/student/workspace/read?path=${encodeURIComponent(path)}`);
      if (_stuTabGen !== myStuGenForOpen) return;
      const lang = getLangFromPath(path);
      if (useCM()) {
        // CodeMirror 路径：光标/选区由 CM 精确管理，彻底消除 overlay 错位。
        $('#fm-highlight-container').style.display = 'none';
        const cmEl = $('#fm-cm');
        if (!cmEl) return;
        cmEl.style.display = '';
        cmEl.innerHTML = '';
        await window.CodeMirrorFile.create(cmEl, r.content || '', lang, null, null);
      } else {
        // 降级：CodeMirror 未加载时仍用 textarea 叠高亮层。
        $('#fm-cm').style.display = 'none';
        $('#fm-highlight-container').style.display = '';
        if (!$('#fm-editor')) return;
        $('#fm-editor').value = r.content;
        updateHighlight();
      }
    } catch (e) { toast(e.message, 'error'); }
  };
  // 编辑器是否使用 CodeMirror（加载成功则用，否则降级 textarea）。
  const useCM = () => !!(window.CodeMirrorFile && window.CodeMirrorFile.available);
  // 读取当前编辑内容（CM 或降级 textarea）。
  const editorGetValue = () => useCM() ? window.CodeMirrorFile.getValue() : ($('#fm-editor') ? $('#fm-editor').value : '');
  // 统一保存入口（保存按钮 / Ctrl+S / CM 内 Mod-s 均走这里）。
  const saveCurrentFile = async () => {
    if (!currentFile) return;
    try {
      await api('/student/workspace/write', { method: 'POST', body: JSON.stringify({ path: currentFile, content: editorGetValue() }) });
      toast('已保存');
      cachedTree = null; loadDir(true);
    } catch (e) { toast(e.message, 'error'); }
  };
  const updateHighlight = () => {
    const code = $('#fm-editor') ? $('#fm-editor').value : '';
    const lang = getLangFromPath(currentFile);
    const highlightEl = $('#fm-highlight');
    if (!highlightEl) return;
    highlightEl.className = 'hljs language-' + lang;
    if (window.hljs) {
      try {
        const highlighted = hljs.highlight(code, { language: lang, ignoreIllegals: true });
        highlightEl.innerHTML = highlighted.value;
      } catch (e) {
        highlightEl.textContent = code;
      }
    } else {
      highlightEl.textContent = code;
    }
  };
  const closeEditor = () => {
    currentFile = null;
    if (useCM()) { try { window.CodeMirrorFile.destroy(); } catch {} }
    const cmEl = $('#fm-cm'); if (cmEl) { cmEl.style.display = 'none'; cmEl.innerHTML = ''; }
    if ($('#fm-editor')) $('#fm-editor').value = '';
    if ($('#fm-highlight')) $('#fm-highlight').textContent = '';
    $('#fm-highlight-container').style.display = 'none';
    $('#fm-preview').style.display = '';
    $('#fm-editor-toolbar').style.display = 'none';
    $('#fm-editor-path').textContent = '';
  };

  c.innerHTML = `<div style="display:flex;height:100%;gap:0;">
    <div style="width:400px;border-right:1px solid #e5e7eb;display:flex;flex-direction:column;min-width:0;">
      <div style="padding:10px 12px;border-bottom:1px solid #e5e7eb;background:linear-gradient(135deg,#f8fafc,#f0f4ff);">
        <div style="display:flex;gap:6px;margin-bottom:8px;flex-wrap:wrap;">
          <button class="btn btn-sm" id="fm-new-file" style="background:#f0fdf4;border:1px solid #86efac;color:#166534;border-radius:6px;font-size:12px;padding:4px 10px;">📄 新建文件</button>
          <button class="btn btn-sm" id="fm-new-dir" style="background:#fef9e7;border:1px solid #e5c07b;color:#8b6914;border-radius:6px;font-size:12px;padding:4px 10px;">📁 新建目录</button>
          <button class="btn btn-sm" id="fm-upload" style="background:#eff6ff;border:1px solid #93c5fd;color:#2563eb;border-radius:6px;font-size:12px;padding:4px 10px;">📤 上传</button>
          <input type="file" id="fm-upload-input" style="display:none;" multiple />
          <button class="btn btn-sm" id="fm-goback" style="margin-left:auto;display:none;background:#3b82f6;border:1px solid #2563eb;border-radius:6px;font-size:12px;padding:4px 10px;color:#fff;">⬆ 上级</button>
        </div>
        <div id="fm-breadcrumb" style="font-size:12px;padding:4px 0;"></div>
        <div style="margin-top:8px;background:#e5e7eb;border-radius:10px;height:8px;overflow:hidden;">
          <div id="fm-cap-bar" style="height:100%;background:linear-gradient(90deg,#10b981,#34d399);border-radius:10px;transition:width .3s;width:0;"></div>
        </div>
        <div id="fm-cap-text" style="font-size:11px;color:#6b7280;margin-top:3px;">加载中…</div>
      </div>
      <div id="fm-list" style="flex:1;overflow:auto;padding:4px 8px;"></div>
    </div>
    <div style="flex:1;display:flex;flex-direction:column;min-width:0;">
      <div id="fm-editor-toolbar" style="display:none;padding:8px 14px;border-bottom:1px solid #e5e7eb;align-items:center;gap:8px;background:#fafbfc;">
        <span id="fm-editor-path" style="font-size:13px;color:#374151;font-weight:600;flex:1;"></span>
        <button class="btn btn-sm" id="fm-dl" style="border-radius:6px;">⬇ 下载</button>
        <button class="btn btn-sm btn-primary" id="fm-save" style="border-radius:6px;">💾 保存</button>
        <button class="btn btn-sm btn-danger" id="fm-close" style="border-radius:6px;">✕ 关闭</button>
      </div>
      <div id="fm-cm" style="flex:1;display:none;min-height:0;overflow:hidden;background:#282c34;"></div>
      <div id="fm-highlight-container" style="flex:1;display:none;position:relative;overflow:hidden;background:#282c34;">
        <pre id="fm-highlight-pre" style="margin:0;padding:14px;overflow:auto;height:100%;box-sizing:border-box;pointer-events:none;"><code id="fm-highlight" class="hljs" style="display:block;font-family:Consolas,'Courier New',monospace;font-size:13px;line-height:1.6;tab-size:4;white-space:pre;word-wrap:normal;overflow-wrap:normal;"></code></pre>
        <textarea id="fm-editor" wrap="off" style="position:absolute;top:0;left:0;width:100%;height:100%;font-family:Consolas,'Courier New',monospace;font-size:13px;border:none;padding:14px;resize:none;outline:none;tab-size:4;line-height:1.6;white-space:pre;overflow:auto;background:transparent;color:transparent;caret-color:#fff;z-index:2;box-sizing:border-box;" placeholder="" spellcheck="false"></textarea>
      </div>
      <div id="fm-preview" style="flex:1;color:#9ca3af;text-align:center;padding-top:80px;background:#fafbfc;">
        <div style="font-size:48px;margin-bottom:12px;">📄</div>
        <div style="font-size:14px;color:#6b7280;">选择左侧文件查看或编辑</div>
        <div style="font-size:12px;color:#9ca3af;margin-top:6px;">支持语法高亮，Ctrl+S 快速保存</div>
      </div>
    </div>
  </div>`;

  await loadDir();
  if (_stuTabGen !== myStuGen) return;

  // 工具栏事件（含空值防护，防止切换标签后 DOM 已被替换）
  $('#fm-goback') && ($('#fm-goback').onclick = () => {
    const parts = State._fmCwd.split('/');
    parts.pop();
    State._fmCwd = parts.join('/');
    closeEditor();
    loadDir();
  });
  $('#fm-close') && ($('#fm-close').onclick = closeEditor);
  $('#fm-save') && ($('#fm-save').onclick = saveCurrentFile);
  $('#fm-dl') && ($('#fm-dl').onclick = () => currentFile && downloadFile(currentFile));
  const editorEl = $('#fm-editor');
  const highlightPreEl = $('#fm-highlight-pre');
  if (editorEl && highlightPreEl) {
    // 修复：降级编辑器每次按键全量高亮大文件会卡顿 → 200ms 防抖
    let highlightTimer = null;
    editorEl.oninput = () => {
      clearTimeout(highlightTimer);
      highlightTimer = setTimeout(updateHighlight, 200);
    };
    // 高亮层与 textarea 共用相同盒模型（padding 14、不折行），
    // 滚动时让高亮 pre 跟随 textarea 的横/纵向滚动，保证字符与光标逐像素对齐。
    editorEl.onscroll = () => {
      highlightPreEl.scrollTop = editorEl.scrollTop;
      highlightPreEl.scrollLeft = editorEl.scrollLeft;
    };
  }
  $('#fm-new-file') && ($('#fm-new-file').onclick = () => {
    modal('新建文件', `<div class="form-group"><label>文件名</label><input id="nf-name" placeholder="例如 hello.py" /></div>`, async () => {
      // V5.1 审查修复（P2）：校验失败 toast 后 return false 保持弹窗（原 return toast 会被关闭）
      const name = $('#nf-name').value.trim(); if (!name) { toast('请输入文件名', 'warn'); return false; }
      const p = State._fmCwd ? State._fmCwd + '/' + name : name;
      await api('/student/workspace/write', { method: 'POST', body: JSON.stringify({ path: p, content: '' }) });
      toast('已创建'); cachedTree = null; loadDir(true);
    });
  });
  $('#fm-new-dir') && ($('#fm-new-dir').onclick = () => {
    modal('新建目录' + (State._fmCwd ? `（在 ${State._fmCwd}/ 下）` : ''), `<div class="form-group"><label>目录名</label><input id="nd-name" placeholder="例如 我的笔记 或 作业/练习1" /></div>`, async () => {
      // V5.1 审查修复（P2）：校验失败 toast 后 return false 保持弹窗（原 return toast 会被关闭）
      const name = $('#nd-name').value.trim(); if (!name) { toast('请输入目录名', 'warn'); return false; }
      const p = State._fmCwd ? State._fmCwd + '/' + name : name;
      await api('/student/workspace/mkdir', { method: 'POST', body: JSON.stringify({ path: p }) });
      toast('已创建'); cachedTree = null; loadDir(true);
    });
  });
  $('#fm-upload') && ($('#fm-upload').onclick = () => $('#fm-upload-input').click());
  $('#fm-upload-input').onchange = async () => {
    const files = $('#fm-upload-input').files;
    if (!files.length) return;
    let uploaded = 0, failed = 0, failNames = [], failReasons = [], legacyNames = [];
    const legacyExts = ['doc', 'xls', 'ppt', 'zip', 'rar', '7z', 'tar', 'gz', 'exe', 'msi', 'dll', 'apk', 'ipa', 'bin', 'dat'];
    for (const file of files) {
      try {
        await uploadFile('/student/workspace/upload?path=' + encodeURIComponent(State._fmCwd), file);
        uploaded++;
        const ext = (file.name || '').split('.').pop().toLowerCase();
        if (legacyExts.includes(ext)) legacyNames.push(file.name);
      } catch (e) {
        failed++;
        failNames.push(file.name);
        failReasons.push(e.message || `HTTP ${e.status || '错误'}`);
      }
    }
    $('#fm-upload-input').value = '';
    if (uploaded > 0) toast(`成功上传 ${uploaded} 个文件` + (failed ? `，${failed} 个失败` : ''));
    if (legacyNames.length > 0) {
      const names = legacyNames.length <= 2 ? legacyNames.join('、') : legacyNames.slice(0,2).join('、') + ` 等${legacyNames.length}个`;
      toast(`⚠️ ${names} 无法在线预览（压缩包/可执行文件/旧版 Office），请下载后查看`, 'warn');
    }
    if (failed > 0) {
      const detail = failNames.length <= 2 ? failNames.join('、') : failNames.slice(0,2).join('、') + ` 等${failNames.length}个`;
      const reason = failReasons[0] || '';
      toast(`上传失败: ${detail} — ${reason}`, 'error');
    }
    cachedTree = null; loadDir(true);
  };

  // Ctrl+S 快捷键（CM 与降级 textarea 均通过统一保存入口）
  // 终审修复（P2-2）：进入文件管理页时先移除旧的 document 级监听再注册
  //（避免重复绑定）；离开本页（showStudentTab 切走/登出）由调用方移除，
  // 防止残留监听触发已失效的 saveCurrentFile 闭包
  if (State._fmKeyHandler) document.removeEventListener('keydown', State._fmKeyHandler);
  const onKey = (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === 's') {
      e.preventDefault();
      if (currentFile) saveCurrentFile();
    }
  };
  document.addEventListener('keydown', onKey);
  State._fmKeyHandler = onKey;
}

// ============= 学生 Python 练习题库 =============
let _pbQuestions = [];
let _pbCurrent = null;
let _pbLastFlow = null;
let _pbDashboard = null;
let _pbView = 'list';
let _pbFilters = { diff: '', kp: '', status: '' };
let _pbRunSeq = 0;
let _pbDashSeq = 0;
let _pbDashErr = '';
let _pbDrafts = {};

function _pbSaveDraft() {
  if (!_pbCurrent || !$('#pb-code')) return;
  _pbDrafts[_pbCurrent] = {
    code: $('#pb-code').value,
    stdin: $('#pb-stdin')?.value || '',
    check: $('#pb-check-result')?.innerHTML || '',
    out: $('#pb-out')?.textContent || '',
  };
}

function _pbDiffBadge(it) {
  const color = (it && it.difficulty_color) || '#16a34a';
  const stars = (it && it.difficulty_stars) || '★☆☆';
  const label = (it && it.difficulty_label) || '基础';
  return `<span style="font-size:11px;color:${escapeHtml(color)};font-weight:600;white-space:nowrap;">${escapeHtml(stars)} ${escapeHtml(label)}</span>`;
}

function _pbProgress(qid) {
  return (_pbDashboard && _pbDashboard.progress && _pbDashboard.progress[qid]) || null;
}

function _pbStatusBadge(p) {
  if (!p) return '<span style="font-size:10px;color:#9ca3af;background:#f3f4f6;border-radius:999px;padding:1px 7px;white-space:nowrap;">未练习</span>';
  if (p.mastered || p.status === 'mastered') return `<span style="font-size:10px;color:#15803d;background:#dcfce7;border-radius:999px;padding:1px 7px;white-space:nowrap;" title="${p.passed_after_view ? '查看过参考答案后通过自测' : '已通过自测掌握'}">✓ 已掌握${p.passed_after_view ? '（看答案后）' : ''}</span>`;
  if (p.status === 'wrong') return `<span style="font-size:10px;color:#b91c1c;background:#fee2e2;border-radius:999px;padding:1px 7px;white-space:nowrap;">⚠ 错题${p.wrong_count > 1 ? ' ×' + p.wrong_count : ''}</span>`;
  if (p.status === 'viewed') return '<span style="font-size:10px;color:#b45309;background:#fef3c7;border-radius:999px;padding:1px 7px;white-space:nowrap;">👀 看过答案</span>';
  return '<span style="font-size:10px;color:#1d4ed8;background:#dbeafe;border-radius:999px;padding:1px 7px;white-space:nowrap;">练习中</span>';
}

function _pbKpText(it) {
  return (it.knowledge_names && it.knowledge_names.length ? it.knowledge_names.join('、') : (it.knowledge || ''));
}

function _pbUpdateTabs() {
  const lb = $('#pb-tab-list'), bb = $('#pb-tab-board');
  if (lb) {
    lb.style.background = _pbView !== 'dashboard' ? '#2563eb' : '#fff';
    lb.style.color = _pbView !== 'dashboard' ? '#fff' : '#374151';
    lb.style.borderColor = _pbView !== 'dashboard' ? '#2563eb' : '#d1d5db';
  }
  if (bb) {
    bb.style.background = _pbView === 'dashboard' ? '#2563eb' : '#fff';
    bb.style.color = _pbView === 'dashboard' ? '#fff' : '#374151';
    bb.style.borderColor = _pbView === 'dashboard' ? '#2563eb' : '#d1d5db';
  }
}

function _pbUpdateMiniSummary() {
  const el = $('#pb-summary-mini');
  if (!el || !_pbDashboard) return;
  const s = _pbDashboard.summary || {};
  el.innerHTML = `<span>已掌握 <b style="color:#15803d;">${s.mastered || 0}</b>/${s.total_questions || 0}</span>
    <span style="color:#b91c1c;">错题 ${s.wrong || 0}</span>
    <span style="color:#475569;">练习 ${s.total_attempts || 0} 次</span>`;
}

async function renderPythonBank(c) {
  const myGen = _stuTabGen;
  _pbView = 'list'; _pbCurrent = null; _pbLastFlow = null; _pbDashboard = null;
  _pbFilters = { diff: '', kp: '', status: '' };
  _pbRunSeq++; _pbDashSeq++; _pbDashErr = ''; _pbDrafts = {};
  c.innerHTML = `
    <div id="pb-layout" style="display:flex;gap:16px;padding:16px;height:100%;box-sizing:border-box;min-height:560px;">
      <aside id="pb-side" style="width:350px;flex:none;display:flex;flex-direction:column;min-height:0;border-right:1px solid #e5e7eb;padding-right:14px;">
        <div style="display:flex;align-items:center;gap:8px;margin-bottom:4px;">
          <h2 style="margin:0;font-size:20px;">🧪 Python 题库</h2>
          <span style="flex:1"></span>
          <button class="btn btn-sm" id="pb-tab-list" type="button">📚 题目</button>
          <button class="btn btn-sm" id="pb-tab-board" type="button">📊 学习看板</button>
        </div>
        <div id="pb-meta" style="font-size:12px;color:#6b7280;line-height:1.6;margin-bottom:6px;">加载中…</div>
        <div id="pb-summary-mini" style="display:flex;gap:10px;flex-wrap:wrap;font-size:11px;margin-bottom:8px;padding:6px 8px;background:#f8fafc;border:1px solid #e5e7eb;border-radius:8px;color:#64748b;"></div>
        <input id="pb-search" placeholder="🔍 搜索题号 / 文件名 / 知识点" style="width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid #d1d5db;border-radius:8px;margin-bottom:6px;" />
        <div style="display:flex;gap:6px;margin-bottom:6px;">
          <select id="pb-diff" style="flex:1;padding:6px;border:1px solid #d1d5db;border-radius:6px;font-size:12px;">
            <option value="">全部难度</option>
            <option value="1">★☆☆ 基础</option>
            <option value="2">★★☆ 进阶</option>
            <option value="3">★★★ 挑战</option>
          </select>
          <select id="pb-kp" style="flex:1.4;padding:6px;border:1px solid #d1d5db;border-radius:6px;font-size:12px;">
            <option value="">全部知识点</option>
          </select>
        </div>
        <div id="pb-filter-count" style="font-size:11px;color:#9ca3af;margin-bottom:4px;"></div>
        <div id="pb-list" style="flex:1;min-height:0;overflow:auto;"></div>
      </aside>
      <section id="pb-detail" style="flex:1;min-width:0;overflow:auto;">
        <div style="text-align:center;color:#9ca3af;padding:60px 20px;">← 从左侧选择一道题开始练习，或点「学习看板」查看知识图谱、错题本与练习记录</div>
      </section>
    </div>`;
  $('#pb-tab-list').onclick = () => {
    _pbView = _pbCurrent ? 'question' : 'list';
    _pbUpdateTabs();
    renderPbRight();
    renderPbList();
  };
  $('#pb-tab-board').onclick = () => {
    _pbView = 'dashboard';
    _pbUpdateTabs();
    renderPbRight();
  };
  _pbUpdateTabs();
  try {
    const [data, dash] = await Promise.all([
      api('/student/python-bank'),
      api('/student/python-bank/dashboard').catch(() => null),
    ]);
    if (_stuTabGen !== myGen) return;
    _pbQuestions = data.items || [];
    _pbDashboard = dash || null;
    const meta = data.meta || {};
    $('#pb-meta').innerHTML = `共 <b>${data.count || 0}</b> 题 · 点击题目练习<br>${escapeHtml(meta.source || '')}`;
    const kpSel = $('#pb-kp');
    if (kpSel && _pbDashboard && _pbDashboard.knowledge_nodes) {
      kpSel.innerHTML = '<option value="">全部知识点</option>' + _pbDashboard.knowledge_nodes.map(n =>
        `<option value="${escapeHtml(n.id)}">${escapeHtml(n.name)}</option>`).join('');
    }
    _pbUpdateMiniSummary();
    renderPbList();
  } catch (e) {
    const m = $('#pb-meta'); if (m) m.textContent = '题库加载失败：' + (e.message || e);
  }
  $('#pb-search').oninput = () => { clearTimeout($('#pb-search')._t); $('#pb-search')._t = setTimeout(renderPbList, 150); };
  $('#pb-diff').onchange = (e) => { _pbFilters.diff = e.target.value; renderPbList(); };
  $('#pb-kp').onchange = (e) => { _pbFilters.kp = e.target.value; renderPbList(); };
}

function renderPbList() {
  const root = $('#pb-list');
  if (!root) return;
  const q = ($('#pb-search')?.value || '').trim().toLowerCase();
  const kp = _pbFilters.kp;
  const list = _pbQuestions.filter(it => {
    if (q) {
      const hay = [it.folder, it.file_name, it.title, it.knowledge, it.id].concat(it.knowledge_names || [], it.knowledge_points || []).join(' ').toLowerCase();
      if (!hay.includes(q)) return false;
    }
    if (_pbFilters.diff && String(it.difficulty || 1) !== String(_pbFilters.diff)) return false;
    if (kp && !(it.knowledge_points || []).includes(kp) && !(it.knowledge_names || []).includes(kp)) return false;
    return true;
  });
  const fc = $('#pb-filter-count');
  if (fc) fc.textContent = `当前显示 ${list.length} / ${_pbQuestions.length} 题`;
  if (!list.length) {
    root.innerHTML = '<div style="color:#9ca3af;font-size:13px;padding:16px;">没有匹配的题目</div>';
    return;
  }
  root.innerHTML = list.map(it => {
    const p = _pbProgress(it.id);
    return `
    <div data-pb-id="${escapeHtml(it.id)}" class="pb-item" role="button" tabindex="0" style="padding:9px 10px;border:1px solid #e5e7eb;border-radius:8px;margin-bottom:6px;cursor:pointer;transition:background .15s;">
      <div style="display:flex;align-items:flex-start;gap:6px;">
        <div style="flex:1;min-width:0;font-size:13px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(it.title || it.id)}</div>
        ${_pbStatusBadge(p)}
      </div>
      <div style="font-size:11px;color:#64748b;margin-top:3px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
        ${_pbDiffBadge(it)}
        <span>${it.blank_count || 0} 空</span>
        ${it.has_images ? '<span>🖼 含图</span>' : ''}
        ${it.has_tables ? '<span>表</span>' : ''}
      </div>
      <div style="font-size:11px;color:#64748b;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(_pbKpText(it))}</div>
    </div>`;
  }).join('');
  root.querySelectorAll('[data-pb-id]').forEach(el => {
    el.onmouseenter = () => { if (el.dataset.pbId !== _pbCurrent) el.style.background = '#f9fafb'; };
    el.onmouseleave = () => { if (el.dataset.pbId !== _pbCurrent) el.style.background = ''; };
    el.onclick = () => openPythonQuestion(el.dataset.pbId);
    el.onkeydown = (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openPythonQuestion(el.dataset.pbId); }
    };
  });
  if (_pbCurrent) {
    const cur = root.querySelector(`[data-pb-id="${_pbCurrent}"]`);
    if (cur) { cur.style.background = '#eff6ff'; cur.style.borderColor = '#93c5fd'; }
  }
}

function renderPbRight() {
  if (_pbView === 'dashboard') { _pbSaveDraft(); renderPbDashboard(); return; }
  if (_pbView === 'question' && _pbCurrent) { openPythonQuestion(_pbCurrent); return; }
  const box = $('#pb-detail');
  if (box) box.innerHTML = '<div style="text-align:center;color:#9ca3af;padding:60px 20px;">← 从左侧选择一道题开始练习，或点「学习看板」查看知识图谱、错题本与练习记录</div>';
}

function _pbQuestionProgressChip(qid) {
  const p = _pbProgress(qid);
  if (!p) return '<span style="font-size:11px;color:#6b7280;background:#f3f4f6;border-radius:999px;padding:2px 9px;">尚未练习</span>';
  return _pbStatusBadge(p) + `<span style="font-size:11px;color:#6b7280;margin-left:6px;">最近：${escapeHtml(fmtTime(p.last_attempt_at))} · 练习 ${p.run_count + p.check_count + p.view_answer_count} 次</span>`;
}

async function openPythonQuestion(qid) {
  const box = $('#pb-detail');
  if (!box) return;
  _pbSaveDraft();
  _pbView = 'question';
  _pbCurrent = qid;
  _pbLastFlow = null;
  _pbRunSeq++;
  _pbUpdateTabs();
  renderPbList();
  box.innerHTML = '<div style="padding:30px;text-align:center;color:#6b7280;">题目加载中…</div>';
  try {
    const d = await api(`/student/python-bank/${encodeURIComponent(qid)}`);
    if (_pbCurrent !== qid || !$('#pb-detail')) return;
    const imgs = (d.images || []).map((u, i) =>
      `<img src="${escapeHtml(u)}" alt="题目插图 ${i + 1}" style="max-width:100%;max-height:260px;border:1px solid #e5e7eb;border-radius:8px;background:#fff;margin:6px 8px 0 0;" />`).join('');
    const kpChips = (d.knowledge_names || []).map(n =>
      `<span style="font-size:11px;background:#eef2ff;color:#4338ca;border-radius:999px;padding:2px 9px;">${escapeHtml(n)}</span>`).join('');
    let prereqNames = [];
    let unmasteredPrereqs = [];
    if (_pbDashboard && _pbDashboard.graph && _pbDashboard.graph.nodes && (d.knowledge_points || []).length) {
      const byId = {}; (_pbDashboard.graph.nodes || []).forEach(n => byId[n.id] = n);
      const nodeStatus = {}; (_pbDashboard.knowledge_nodes || []).forEach(n => nodeStatus[n.id] = n.status);
      const seen = new Set();
      (d.knowledge_points || []).forEach(k => ((byId[k] || {}).prerequisites || []).forEach(p => {
        if (byId[p] && !seen.has(p)) {
          seen.add(p); prereqNames.push(byId[p].name);
          if (nodeStatus[p] && nodeStatus[p] !== 'mastered') unmasteredPrereqs.push(byId[p].name);
        }
      }));
    }
    box.innerHTML = `
      <div style="max-width:920px;">
        <div style="display:flex;align-items:flex-start;gap:10px;flex-wrap:wrap;">
          <h2 style="margin:0;font-size:20px;">${escapeHtml(d.title || d.id)}</h2>
          <span style="font-size:11px;background:#eef2ff;color:#4338ca;border-radius:999px;padding:2px 9px;align-self:center;">${d.blank_count || 0} 空</span>
          ${_pbDiffBadge(d)}
        </div>
        <div id="pb-progress-chip" style="font-size:12px;margin-top:6px;display:flex;align-items:center;gap:6px;flex-wrap:wrap;">${_pbQuestionProgressChip(qid)}</div>
        <div style="font-size:12px;color:#6b7280;margin-top:6px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
          <span>知识点：</span>${kpChips || `<span>${escapeHtml(d.knowledge || '未标注')}</span>`}
          ${prereqNames.length ? `<span style="color:#64748b;">先修：${escapeHtml(prereqNames.join('、'))}</span>` : ''}
          ${unmasteredPrereqs.length ? `<span style="color:#b45309;">建议先复习：${escapeHtml(unmasteredPrereqs.join('、'))}</span>` : ''}
          <span>模板文件：<code>${escapeHtml(d.file_name || '')}</code></span>
        </div>
        <div style="margin-top:12px;padding:12px 14px;background:#f9fafb;border:1px solid #e5e7eb;border-radius:10px;line-height:1.85;font-size:14px;">${renderMarkdown(d.description || '')}</div>
        ${imgs ? `<div style="margin-top:10px;">${imgs}</div>` : ''}
        <div style="margin-top:14px;display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <b style="font-size:14px;">代码模板（把 ①②③ 替换成正确代码）</b>
          <span style="flex:1"></span>
          <button class="btn btn-sm btn-secondary" id="pb-reset">↩ 重置模板</button>
          <button class="btn btn-sm btn-secondary" id="pb-answer">👀 查看答案</button>
          <button class="btn btn-sm btn-secondary" id="pb-flow" style="display:none;" title="重新查看上次运行的流程图">🧩 运行流程图</button>
        </div>
        <textarea id="pb-code" spellcheck="false" style="width:100%;box-sizing:border-box;height:260px;margin-top:8px;padding:12px;border:1px solid #d1d5db;border-radius:8px;font-family:Consolas,monospace;font-size:13px;line-height:1.6;background:#0d1117;color:#d4d4d4;" >${escapeHtml(d.template || '')}</textarea>
        <div style="margin-top:10px;display:flex;gap:10px;align-items:flex-start;flex-wrap:wrap;">
          <div style="flex:1;min-width:220px;">
            <div style="font-size:12px;color:#6b7280;margin-bottom:4px;">程序输入 stdin（可选，一行一次输入）</div>
            <textarea id="pb-stdin" rows="3" spellcheck="false" style="width:100%;box-sizing:border-box;padding:8px;border:1px solid #d1d5db;border-radius:8px;font-family:Consolas,monospace;font-size:12px;"></textarea>
          </div>
          <div style="display:flex;flex-direction:column;gap:6px;margin-top:22px;">
            <button class="btn btn-primary" id="pb-run" style="white-space:nowrap;">▶ 运行代码</button>
            <button class="btn btn-secondary" id="pb-check" style="white-space:nowrap;" title="按标准答案逐空批改并记录到错题本">✅ 提交自测</button>
          </div>
        </div>
        <div id="pb-check-result" style="margin-top:10px;"></div>
        <div style="font-size:12px;color:#6b7280;margin:12px 0 4px;">运行结果</div>
        <pre id="pb-out" style="min-height:90px;background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;padding:10px;font-size:13px;white-space:pre-wrap;">（尚未运行）</pre>
      </div>`;
    const draft = _pbDrafts[qid];
    if (draft) {
      if (draft.code != null) { const ta = $('#pb-code'); if (ta) ta.value = draft.code; }
      if (draft.stdin) { const si = $('#pb-stdin'); if (si) si.value = draft.stdin; }
      if (draft.check) { const cr = $('#pb-check-result'); if (cr) cr.innerHTML = draft.check; }
      if (draft.out) { const po = $('#pb-out'); if (po) po.textContent = draft.out; }
    }
    $('#pb-reset').onclick = () => {
      const ta = $('#pb-code'); if (ta) ta.value = d.template || '';
      const cr = $('#pb-check-result'); if (cr) cr.innerHTML = '';
      const po = $('#pb-out'); if (po) po.textContent = '（尚未运行）';
      delete _pbDrafts[qid];
    };
    $('#pb-run').onclick = () => runPythonBankCode();
    $('#pb-check').onclick = () => checkPythonBankCode();
    $('#pb-answer').onclick = () => showPythonBankAnswer(d.id);
    $('#pb-flow').onclick = () => openPythonBankFlow();
  } catch (e) {
    if (_pbCurrent !== qid || !$('#pb-detail')) return;
    box.innerHTML = `<div style="padding:20px;color:#ef4444;">题目加载失败：${escapeHtml(e.message || String(e))}</div>`;
  }
}

function openFlowchartModalData(data, title) {
  let ctrl = null;
  const isAi = !!(data && data.flowchart && data.flowchart.ai_generated);
  const prefix = isAi ? '🤖 AI 辅助流程图' : '🧩 运行流程图';
  modal(`${prefix}${title ? ' · ' + title : ''}`,
    `<div id="fc-modal-root" style="height:72vh;min-height:430px;"></div>`,
    () => {}, {
      okText: '关闭', hideCancel: true, width: '92vw',
      onClose: () => { if (ctrl) { try { ctrl.destroy(); } catch (e) {} ctrl = null; } }
    });
  const root = document.getElementById('fc-modal-root');
  if (!root) return;
  if (window.FlowchartModal) {
    ctrl = window.FlowchartModal.mount(root, data);
  } else {
    root.innerHTML = '<div style="padding:20px;color:#b91c1c;font-size:13px;">流程图组件未加载，请刷新页面后重试。</div>';
  }
}

function openPythonBankFlow() {
  if (!_pbLastFlow) return toast('请先点击「运行代码」生成流程图', 'info');
  const title = $('#pb-detail h2')?.textContent || '';
  openFlowchartModalData(_pbLastFlow, title);
}

function _aiFlowBlockReason(code, error, stderr) {
  const c = String(code || '');
  if (/[①②③④⑤⑥⑦⑧⑨⑩]/.test(c)) return '模板中仍有 ①②③ 等占位符，请先补全后再运行（不会调用 AI 辅助绘制）';
  if (/(^|[^A-Za-z0-9_])_{3,}([^A-Za-z0-9_]|$)/.test(c)) return '模板中仍有 ____ 等下划线占位符，请先补全后再运行（不会调用 AI 辅助绘制）';
  const effective = c.split(/\r?\n/).map(line => line.replace(/#.*$/, '').trim()).filter(Boolean);
  if (!effective.length) return '代码为空或只有注释，不完整，请先补全后再运行（不会调用 AI 辅助绘制）';
  const detail = String(error || '') + ' ' + String(stderr || '');
  if (/语法错误|SyntaxError|IndentationError|invalid character|unexpected EOF|was never closed|invalid syntax/i.test(detail)) {
    return '代码不完整或存在语法错误，请先修正后再运行（不会调用 AI 辅助绘制）';
  }
  return '';
}

async function aiAssistFlowchart({ code, error, title, qid = null, seq = null, stdout = '', stderr = '', returncode = 0 }) {
  if (!code || !code.trim()) return;
  const blocked = _aiFlowBlockReason(code, error, stderr);
  if (blocked) { toast(blocked, 'warn'); return; }
  try {
    const r = await api('/student/python-bank/ai-flowchart', {
      method: 'POST',
      body: JSON.stringify({ code, error: error || '', qid: qid || '' }),
      timeoutMs: 65000,
    });
    if (!r || !r.flowchart || !r.flowchart.ok) throw new Error((r && (r.error || r.detail)) || 'AI 未返回可用流程图');
    const flowData = {
      code,
      flowchart: r.flowchart,
      trace: [],
      trace_truncated: false,
      stdout: stdout || '',
      stderr: stderr || '',
      returncode: returncode || 0,
    };
    if (qid) {
      if (_pbCurrent !== qid || _pbView !== 'question' || (seq != null && seq !== _pbRunSeq)) return;
      _pbLastFlow = Object.assign({ qid }, flowData);
      const fb = $('#pb-flow'); if (fb) fb.style.display = '';
      openFlowchartModalData(_pbLastFlow, title || '');
    } else {
      openFlowchartModalData(flowData, title || '');
    }
  } catch (e) {
    toast('AI 辅助绘制未成功：' + (e.message || '请稍后重试'), 'warn');
  }
}

async function runPythonBankCode() {
  const code = ($('#pb-code')?.value || '').trim();
  const stdin = $('#pb-stdin')?.value || '';
  const out = $('#pb-out');
  const qid = _pbCurrent;
  if (!code) return toast('代码不能为空', 'warn');
  const btn = $('#pb-run');
  if (btn) { btn.disabled = true; btn.textContent = '运行中…'; }
  if (out) out.textContent = '运行中…';
  _pbLastFlow = null;
  const oldFlowBtn = $('#pb-flow');
  if (oldFlowBtn) oldFlowBtn.style.display = 'none';
  const seq = ++_pbRunSeq;
  try {
    const r = await api('/student/run-code', {
      method: 'POST',
      body: JSON.stringify({ code, stdin, flowchart: true, practice_qid: qid }),
      timeoutMs: 36000,
    });
    if (_pbCurrent !== qid || _pbView !== 'question' || seq !== _pbRunSeq || !$('#pb-detail')) {
      refreshPbDashboard();
      return;
    }
    if (!out || !out.isConnected) return;
    let text = r.stdout || '';
    if (r.stderr) text += (text ? '\n' : '') + '[stderr]\n' + r.stderr;
    if (!text) text = '（程序没有输出）';
    out.textContent = text + (r.returncode ? `\n\n[退出码 ${r.returncode}]` : '');
    if (r.flowchart && r.flowchart.ok) {
      _pbLastFlow = {
        qid, code,
        flowchart: r.flowchart,
        trace: r.trace || [],
        trace_truncated: !!r.trace_truncated,
        stdout: r.stdout || '',
        stderr: r.stderr || '',
        returncode: r.returncode,
      };
      const fbtn = $('#pb-flow');
      if (fbtn) fbtn.style.display = '';
      const title = $('#pb-detail h2')?.textContent || '';
      openFlowchartModalData(_pbLastFlow, title);
    } else if (r.flowchart && !r.flowchart.ok) {
      const blocked = _aiFlowBlockReason(code, r.flowchart.error || '', r.stderr || '');
      if (blocked) {
        toast(blocked, 'warn');
      } else {
        toast('自动流程图未生成，正在尝试 AI 辅助绘制…', 'info');
        aiAssistFlowchart({
          code, error: r.flowchart.error || '', qid, seq,
          title: $('#pb-detail h2')?.textContent || '',
          stdout: r.stdout || '', stderr: r.stderr || '', returncode: r.returncode,
        });
      }
    }
    refreshPbDashboard();
  } catch (e) {
    if (out && out.isConnected) out.textContent = '运行失败：' + (e.message || e);
  } finally {
    if (btn && btn.isConnected) { btn.disabled = false; btn.textContent = '▶ 运行代码'; }
  }
}

async function checkPythonBankCode() {
  const qid = _pbCurrent;
  const code = $('#pb-code')?.value || '';
  const box = $('#pb-check-result');
  if (!qid) return;
  if (!code.trim()) return toast('代码不能为空', 'warn');
  const btn = $('#pb-check');
  if (btn) { btn.disabled = true; btn.textContent = '批改中…'; }
  if (box) box.innerHTML = '<div style="padding:8px 12px;background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;color:#6b7280;font-size:12px;">正在核对每个空…</div>';
  try {
    const r = await api(`/student/python-bank/${encodeURIComponent(qid)}/check`, {
      method: 'POST', body: JSON.stringify({ code }), timeoutMs: 20000,
    });
    if (_pbCurrent !== qid || _pbView !== 'question' || !$('#pb-check-result')) return;
    const rows = (r.blanks || []).map(b => {
      const ok = b.is_correct;
      const col = ok ? '#15803d' : (b.status === 'empty' ? '#6b7280' : '#b91c1c');
      const tag = ok ? '✓ 正确' : (b.status === 'empty' ? '未作答' : '✗ 错误');
      const ans = b.student_answer ? `你的答案：<code>${escapeHtml(b.student_answer)}</code>` : '未提取到答案（请检查是否仍保留 ①②③ 或改动了模板结构）';
      return `<div style="display:flex;gap:8px;padding:5px 0;border-bottom:1px dashed #e5e7eb;font-size:12px;">
        <span style="font-weight:600;color:#4338ca;min-width:32px;">${escapeHtml(b.label)}</span>
        <span style="color:${col};font-weight:600;min-width:52px;">${tag}</span>
        <span style="color:#6b7280;flex:1;word-break:break-all;">${ans}</span>
      </div>`;
    }).join('');
    const bg = r.passed ? '#f0fdf4' : '#fef2f2';
    const bd = r.passed ? '#86efac' : '#fecaca';
    const headCol = r.passed ? '#15803d' : '#b91c1c';
    box.innerHTML = `<div style="padding:10px 12px;background:${bg};border:1px solid ${bd};border-radius:8px;">
      <div style="font-size:13px;font-weight:600;color:${headCol};margin-bottom:6px;">
        ${r.passed ? '🎉 全部正确，已掌握！' : '仍有空需要订正'} · 得分 ${escapeHtml(String(r.score))} 分（${r.correct_blanks}/${r.total_blanks} 空）
      </div>
      ${rows}
      <div style="font-size:11px;color:#6b7280;margin-top:6px;">自测只显示对错，不直接显示参考答案；需要对照可点「👀 查看答案」，答对全部空后自动从错题本移除。</div>
    </div>`;
    toast(r.passed ? '全部正确，已标记为掌握！' : '已记录到错题本，请订正后重新提交自测', r.passed ? 'success' : 'warn');
    refreshPbDashboard();
  } catch (e) {
    if (box && box.isConnected) box.innerHTML = `<div style="padding:8px 12px;background:#fef2f2;border:1px solid #fecaca;border-radius:8px;color:#b91c1c;font-size:12px;">自测失败：${escapeHtml(e.message || String(e))}</div>`;
  } finally {
    if (btn && btn.isConnected) { btn.disabled = false; btn.textContent = '✅ 提交自测'; }
  }
}

async function refreshPbDashboard() {
  const seq = ++_pbDashSeq;
  try {
    const d = await api('/student/python-bank/dashboard');
    if (!d || seq !== _pbDashSeq || !$('#pb-detail')) return;
    _pbDashboard = d;
    _pbDashErr = '';
    _pbUpdateMiniSummary();
    if ($('#pb-progress-chip') && _pbCurrent) {
      $('#pb-progress-chip').innerHTML = _pbQuestionProgressChip(_pbCurrent);
    }
    const listRoot = $('#pb-list');
    const scrollTop = listRoot ? listRoot.scrollTop : 0;
    renderPbList();
    if (listRoot) listRoot.scrollTop = scrollTop;
    if (_pbView === 'dashboard' && $('#pb-detail')) renderPbDashboard();
  } catch (e) {
    if (seq !== _pbDashSeq) return;
    _pbDashErr = String(e.message || e || '加载失败');
    if (_pbView === 'dashboard' && $('#pb-detail')) renderPbDashboard();
  }
}

async function showPythonBankAnswer(qid) {
  if (_pbCurrent !== qid || _pbView !== 'question') return;
  const btn = $('#pb-answer');
  if (btn) { if (btn.disabled) return; btn.disabled = true; }
  try {
    const a = await api(`/student/python-bank/${encodeURIComponent(qid)}/answer-view`, { method: 'POST' });
    if (_pbCurrent !== qid || _pbView !== 'question' || !$('#pb-detail')) return;
    const blanks = (a.blanks || []).map(b =>
      `<div style="padding:4px 0;border-bottom:1px dashed #e5e7eb;">${escapeHtml(b.label || '')} → <code>${escapeHtml((b.answers || []).map(x => String(x)).join(' / ') || '（未配置）')}</code></div>`).join('');
    modal(`参考答案 · ${a.title || ''}`, `
      <div style="font-size:13px;line-height:1.9;max-height:60vh;overflow:auto;">
        ${blanks}
        <div style="margin-top:12px;font-size:12px;color:#6b7280;">完整代码</div>
        <pre style="background:#0d1117;color:#d4d4d4;border-radius:8px;padding:12px;font-size:12px;white-space:pre-wrap;overflow:auto;">${escapeHtml(a.answer_code || '')}</pre>
      </div>`, () => {}, { okText: '关闭', hideCancel: true });
    refreshPbDashboard();
  } catch (e) {
    toast('答案加载失败：' + (e.message || e), 'error');
  } finally {
    const b = $('#pb-answer'); if (b) b.disabled = false;
  }
}

function renderPbGraphSvg(d) {
  const nodes = d.knowledge_nodes || [];
  const edges = d.knowledge_edges || [];
  if (!nodes.length) return '<div style="color:#9ca3af;font-size:12px;padding:16px;">暂无知识点图谱</div>';
  const byId = {};
  nodes.forEach(n => { byId[n.id] = n; });
  const level = {};
  const visiting = {};
  function lv(id) {
    if (level[id] != null) return level[id];
    if (visiting[id]) return 0;
    visiting[id] = 1;
    const n = byId[id];
    let best = 0;
    for (const p of (n && n.prerequisites) || []) {
      if (byId[p]) best = Math.max(best, lv(p) + 1);
    }
    visiting[id] = 0;
    level[id] = best;
    return best;
  }
  nodes.forEach(n => lv(n.id));
  const cols = {};
  nodes.forEach(n => { const l = level[n.id] || 0; (cols[l] = cols[l] || []).push(n); });
  const levels = Object.keys(cols).map(Number).sort((a, b) => a - b);
  const margin = 18, colW = 185, nodeW = 158, nodeH = 54, rowH = 68;
  const maxRows = Math.max(...levels.map(l => cols[l].length), 1);
  const totalH = margin * 2 + maxRows * rowH;
  const maxLevel = levels.length ? levels[levels.length - 1] : 0;
  const totalW = margin * 2 + maxLevel * colW + nodeW;
  const pos = {};
  levels.forEach(l => {
    const arr = cols[l];
    const y0 = margin + (maxRows * rowH - arr.length * rowH) / 2;
    arr.forEach((n, i) => {
      pos[n.id] = { x: margin + l * colW, y: y0 + i * rowH, w: nodeW, h: nodeH };
    });
  });
  let edgeSvg = '';
  for (const e of edges) {
    const a = pos[e.from], b = pos[e.to];
    if (!a || !b) continue;
    const back = (level[e.to] || 0) <= (level[e.from] || 0);
    let dAttr;
    if (!back) {
      const x1 = a.x + a.w, y1 = a.y + a.h / 2, x2 = b.x, y2 = b.y + b.h / 2;
      const dx = Math.max(20, (x2 - x1) / 2);
      dAttr = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
    } else {
      const x1 = a.x + a.w / 2, y1 = a.y + a.h, x2 = b.x + b.w / 2, y2 = b.y;
      const dy = Math.max(18, (y1 - y2) / 2);
      dAttr = `M ${x1} ${y1} C ${x1} ${y1 + dy}, ${x2} ${y2 - dy}, ${x2} ${y2}`;
    }
    edgeSvg += `<path d="${dAttr}" fill="none" stroke="${back ? '#60a5fa' : '#94a3b8'}" stroke-width="${back ? 1.5 : 1.6}" ${back ? 'stroke-dasharray="5 4"' : ''} marker-end="url(#pb-g-arrow)" />`;
  }
  let nodeSvg = '';
  nodes.forEach(n => {
    const p = pos[n.id];
    const st = n.status || 'not_started';
    let fill = '#f1f5f9', stroke = '#cbd5e1', ink = '#64748b';
    if (st === 'mastered') { fill = '#dcfce7'; stroke = '#16a34a'; ink = '#166534'; }
    else if (st === 'learning') { fill = n.wrong > 0 ? '#fee2e2' : '#fef3c7'; stroke = n.wrong > 0 ? '#dc2626' : '#d97706'; ink = '#92400e'; }
    const name = String(n.name || n.id || '');
    const tip = `${name}：${n.description || ''}（已掌握 ${n.mastered || 0}/${n.total || 0} 题）`;
    nodeSvg += `<g data-kp-node="${escapeHtml(n.id)}" role="button" tabindex="0" style="cursor:pointer;">
      <title>${escapeHtml(tip)}</title>
      <rect x="${p.x}" y="${p.y}" width="${p.w}" height="${p.h}" rx="10" fill="${fill}" stroke="${stroke}" stroke-width="1.6"/>
      <text x="${p.x + 10}" y="${p.y + 21}" font-size="12.5" font-weight="600" fill="${ink}" font-family="Microsoft YaHei,Arial,sans-serif">${escapeHtml(name.slice(0, 12))}</text>
      <text x="${p.x + 10}" y="${p.y + 41}" font-size="10.5" fill="${st === 'not_started' ? '#94a3b8' : '#475569'}" font-family="Microsoft YaHei,Arial,sans-serif">掌握 ${Math.round(n.mastery_percent || 0)}% · ${n.mastered || 0}/${n.total || 0}</text>
    </g>`;
  });
  return `<svg viewBox="0 0 ${totalW} ${totalH}" width="${totalW}" height="${totalH}" style="display:block;">
    <defs><marker id="pb-g-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b"/></marker></defs>
    ${edgeSvg}${nodeSvg}
  </svg>`;
}

function renderPbDashboard() {
  const box = $('#pb-detail');
  if (!box) return;
  if (!_pbDashboard) {
    if (_pbDashErr) {
      box.innerHTML = `<div style="padding:30px;text-align:center;color:#b91c1c;">学习看板加载失败：${escapeHtml(_pbDashErr)}<br><button class="btn btn-sm btn-secondary" id="pb-board-retry" type="button" style="margin-top:10px;">🔄 重试</button></div>`;
      const rb = $('#pb-board-retry');
      if (rb) rb.onclick = () => { _pbDashErr = ''; renderPbDashboard(); };
      return;
    }
    box.innerHTML = '<div style="padding:30px;text-align:center;color:#6b7280;">学习看板加载中…</div>';
    refreshPbDashboard();
    return;
  }
  const d = _pbDashboard;
  const s = d.summary || {};
  const cards = [
    ['总题数', s.total_questions || 0, '#1d4ed8'],
    ['已掌握', `${s.mastered || 0}（${s.mastery_percent || 0}%）`, '#15803d'],
    ['错题待订正', s.wrong || 0, '#b91c1c'],
    ['已练习', `${s.attempted || 0} 题`, '#7c3aed'],
    ['累计练习', `${s.total_attempts || 0} 次`, '#0f766e'],
  ].map(([label, val, color]) => `<div style="flex:1;min-width:120px;padding:10px 12px;border:1px solid #e5e7eb;border-radius:10px;background:#fff;">
      <div style="font-size:11px;color:#6b7280;">${label}</div>
      <div style="font-size:19px;font-weight:700;color:${color};margin-top:2px;">${escapeHtml(String(val))}</div>
    </div>`).join('');
  const diffRows = (d.difficulty || []).map(x => `<div style="margin-bottom:10px;">
      <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:3px;">
        <span style="color:${escapeHtml(x.color || '#334155')};font-weight:600;">${escapeHtml(x.stars || '')} ${escapeHtml(x.label || '')}</span>
        <span style="color:#6b7280;">掌握 ${x.mastered || 0}/${x.total || 0}（${x.mastery_percent || 0}%）</span>
      </div>
      <div style="height:8px;background:#e5e7eb;border-radius:999px;overflow:hidden;">
        <div style="height:100%;width:${Math.min(100, Number(x.mastery_percent) || 0)}%;background:${escapeHtml(x.color || '#2563eb')};border-radius:999px;"></div>
      </div>
    </div>`).join('');
  const kpRows = (d.knowledge_nodes || []).map(n => {
    const stLabel = n.status === 'mastered' ? '已掌握' : (n.status === 'learning' ? '学习中' : '未开始');
    const stColor = n.status === 'mastered' ? '#15803d' : (n.status === 'learning' ? '#b45309' : '#94a3b8');
    return `<div data-kp-row="${escapeHtml(n.id)}" role="button" tabindex="0" style="display:flex;align-items:center;gap:8px;padding:6px 4px;border-bottom:1px solid #f1f5f9;cursor:pointer;" title="点击筛选该知识点的题目">
      <span style="min-width:120px;font-size:12px;font-weight:600;color:#334155;">${escapeHtml(n.name)}</span>
      <span style="font-size:11px;color:#94a3b8;min-width:56px;">${escapeHtml(n.category || '')}</span>
      <div style="flex:1;height:7px;background:#f1f5f9;border-radius:999px;overflow:hidden;"><div style="height:100%;width:${Math.min(100, Number(n.mastery_percent) || 0)}%;background:${n.status === 'mastered' ? '#16a34a' : (n.wrong > 0 ? '#ef4444' : '#f59e0b')};"></div></div>
      <span style="font-size:11px;color:#64748b;min-width:78px;text-align:right;">${n.mastered || 0}/${n.total || 0} 题 · ${Math.round(n.mastery_percent || 0)}%</span>
      <span style="font-size:11px;color:${stColor};min-width:44px;text-align:right;">${stLabel}</span>
    </div>`;
  }).join('');
  const wrongItems = (d.wrong_book || []).slice(0, 60).map(it => `<div data-pb-open="${escapeHtml(it.id)}" role="button" tabindex="0" style="display:flex;align-items:center;gap:8px;padding:7px 4px;border-bottom:1px solid #f1f5f9;cursor:pointer;">
      <div style="flex:1;min-width:0;">
        <div style="font-size:12px;font-weight:600;color:#1f2937;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(it.title || it.id)}</div>
        <div style="font-size:11px;color:#94a3b8;">${_pbDiffBadge(it)} · 错 ${it.wrong_count || 0} 次${it.last_score != null ? ' · 最近 ' + escapeHtml(String(it.last_score)) + ' 分' : ''}</div>
      </div>
      ${_pbStatusBadge(it)}
    </div>`).join('') || '<div style="color:#16a34a;font-size:12px;padding:12px 4px;">🎉 暂无错题，继续保持！</div>';
  const recent = (d.recent_attempts || []).map(a => {
    let res = '';
    if (a.action === 'check') res = a.passed ? '✅ 全部正确' : `❌ ${a.score || 0} 分`;
    else if (a.action === 'run') res = a.returncode ? `退出码 ${a.returncode}` : '运行成功';
    else res = '已查看';
    return `<div style="font-size:11px;padding:5px 0;border-bottom:1px dashed #f1f5f9;color:#475569;">
      <div style="display:flex;justify-content:space-between;gap:6px;"><span style="font-weight:600;color:#334155;">${escapeHtml(a.action_label || a.action)}</span><span style="color:#94a3b8;">${escapeHtml(fmtTime(a.created_at))}</span></div>
      <div style="color:#64748b;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(a.title || a.question_id)} · ${escapeHtml(res)}</div>
    </div>`;
  }).join('') || '<div style="color:#9ca3af;font-size:12px;padding:8px 0;">还没有练习记录，选一道题开始吧。</div>';
  box.innerHTML = `
    <div style="max-width:1120px;">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px;">
        <h2 style="margin:0;font-size:20px;">📊 我的学习看板</h2>
        <span style="font-size:12px;color:#6b7280;">知识点图谱 · 难度分层 · 错题本 · 练习留痕</span>
        <span style="flex:1"></span>
        <button class="btn btn-sm btn-secondary" id="pb-board-refresh" type="button">🔄 刷新</button>
      </div>
      <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:12px;">${cards}</div>
      <div style="display:flex;gap:12px;flex-wrap:wrap;margin-bottom:12px;">
        <div style="flex:1;min-width:300px;border:1px solid #e5e7eb;border-radius:10px;padding:12px;background:#fff;">
          <div style="font-size:13px;font-weight:600;margin-bottom:4px;">🕸 知识点图谱（点击节点筛题）</div>
          <div style="font-size:11px;color:#64748b;margin-bottom:8px;">灰=未开始，黄=学习中，红=有错题，绿=已掌握；实线为先修关系（虚线为回边）</div>
          <div style="overflow:auto;border:1px solid #f1f5f9;border-radius:8px;background:#fafbfc;">${renderPbGraphSvg(d)}</div>
        </div>
        <div style="width:300px;flex:none;border:1px solid #e5e7eb;border-radius:10px;padding:12px;background:#fff;">
          <div style="font-size:13px;font-weight:600;margin-bottom:10px;">🎯 难度分层进度</div>
          ${diffRows}
        </div>
      </div>
      <div style="border:1px solid #e5e7eb;border-radius:10px;padding:12px;background:#fff;margin-bottom:12px;">
        <div style="font-size:13px;font-weight:600;margin-bottom:6px;">📚 知识点掌握度</div>
        ${kpRows || '<div style="color:#9ca3af;font-size:12px;">暂无知识点数据</div>'}
      </div>
      <div style="display:flex;gap:12px;flex-wrap:wrap;">
        <div style="flex:1;min-width:300px;border:1px solid #e5e7eb;border-radius:10px;padding:12px;background:#fff;">
          <div style="font-size:13px;font-weight:600;margin-bottom:6px;">📕 错题本 / 待订正 <span style="font-size:11px;font-weight:400;color:#64748b;">（答错或看过答案尚未掌握，点击进入题目）</span></div>
          <div style="max-height:300px;overflow:auto;">${wrongItems}</div>
        </div>
        <div style="width:320px;flex:none;border:1px solid #e5e7eb;border-radius:10px;padding:12px;background:#fff;">
          <div style="font-size:13px;font-weight:600;margin-bottom:6px;">🕘 最近练习记录</div>
          <div style="max-height:300px;overflow:auto;">${recent}</div>
        </div>
      </div>
    </div>`;
  const byId = {};
  (_pbDashboard.graph?.nodes || []).forEach(n => byId[n.id] = n);
  const goKp = (el) => {
    _pbSaveDraft();
    const kp = el.dataset.kpNode || el.dataset.kpRow;
    _pbFilters.kp = kp;
    const sel = $('#pb-kp'); if (sel) sel.value = kp;
    _pbView = 'list';
    _pbUpdateTabs();
    renderPbRight();
    renderPbList();
  };
  box.querySelectorAll('[data-kp-node],[data-kp-row]').forEach(el => {
    el.onclick = () => goKp(el);
    el.onkeydown = (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); goKp(el); }
    };
  });
  box.querySelectorAll('[data-pb-open]').forEach(el => {
    el.onclick = () => openPythonQuestion(el.dataset.pbOpen);
    el.onkeydown = (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openPythonQuestion(el.dataset.pbOpen); }
    };
  });
  const rb = $('#pb-board-refresh');
  if (rb) rb.onclick = () => { _pbDashboard = null; _pbDashErr = ''; renderPbDashboard(); };
}

// ============= 学生作业 =============
async function renderStudentAssignments(c) {
  const myStuGen = _stuTabGen;
  c.innerHTML = `<div style="padding:20px;">
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:16px;">
      <h2 style="margin:0;">📋 我的作业</h2>
    </div>
    <div id="stu-assign-list"></div>
  </div>`;
  try {
    const items = await api('/student/assignments');
    if (_stuTabGen !== myStuGen) return;
    const root = $('#stu-assign-list');
    if (!root) return;
    if (items.length === 0) {
      root.innerHTML = '<div style="text-align:center;padding:60px 20px;color:#9ca3af;"><div style="font-size:48px;margin-bottom:12px;">📋</div><div style="font-size:14px;color:#6b7280;">暂无作业</div><div style="font-size:12px;margin-top:4px;">老师发布作业后将在这里显示</div></div>';
      return;
    }
    root.innerHTML = `<div style="display:grid;gap:12px;">${items.map(a => {
      const statusMap = {pending:'待提交',submitted:'已提交',graded:'已批改'};
      const statusBgMap = {pending:'#fef3c7',submitted:'#dbeafe',graded:'#d1fae5'};
      const statusColorMap = {pending:'#92400e',submitted:'#1e40af',graded:'#065f46'};
      const statusIconMap = {pending:'⏳',submitted:'📤',graded:'✅'};
      // 修复 M1：重交后旧批改标记 superseded——不再展示旧成绩，提示"已重交，待重新批改"
      const isSuperseded = a.grading && a.grading.superseded;
      const scoreHtml = a.grading && !isSuperseded ? `<div style="display:flex;align-items:center;gap:4px;"><span style="font-weight:800;color:#059669;font-size:20px;">${a.grading.score}</span><span style="font-size:12px;color:#9ca3af;">分</span>${a.grading.is_excellent?'<span style="color:#f59e0b;font-size:16px;">⭐</span>':''}</div>` : '';
      const supersededHtml = isSuperseded ? `<div style="font-size:12px;color:#b45309;margin-top:4px;padding:6px 8px;background:#fffbeb;border-radius:4px;border-left:3px solid #f59e0b;">⚠️ 已重交，待老师重新批改</div>` : '';
      const commentHtml = a.grading && a.grading.comment && !isSuperseded ? `<div style="font-size:12px;color:#6b7280;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:100%;margin-top:4px;padding:6px 8px;background:#f9fafb;border-radius:4px;border-left:3px solid #d1d5db;" title="${escapeHtml(a.grading.comment)}">💬 ${escapeHtml(a.grading.comment)}</div>` : '';
      const aiTag = a.grading && a.grading.is_ai_assisted
        ? (a.grading.graded_by === 'auto'
          ? '<span style="font-size:10px;background:#d1fae5;color:#047857;padding:1px 6px;border-radius:4px;">⚙ 自动批改</span>'
          : '<span style="font-size:10px;background:#f3e8ff;color:#7c3aed;padding:1px 6px;border-radius:4px;">🤖 AI 辅助</span>')
        : '';
      const actionLabel = a.status==='pending' ? '📤 提交作业' : '🔄 重新提交';
      const actionBg = a.status==='pending' ? 'background:#4f46e5;color:#fff;' : 'background:#f3f4f6;border:1px solid #d1d5db;color:#374151;';
      const clickAction = a.status === 'graded' ? `data-view-grade="${a.id}"` : `data-submit="${a.id}"`;
      return `<div style="border:1px solid #e5e7eb;border-radius:10px;padding:16px;transition:box-shadow .2s,transform .15s;cursor:pointer;" ${clickAction} onmouseenter="this.style.boxShadow='0 4px 12px rgba(0,0,0,0.08)';this.style.transform='translateY(-1px)'" onmouseleave="this.style.boxShadow='';this.style.transform=''">
        <div style="display:flex;align-items:flex-start;gap:12px;">
          <div style="flex:1;min-width:0;">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <strong style="font-size:15px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(a.title)}</strong>
              <span style="font-size:11px;padding:2px 8px;border-radius:6px;background:${statusBgMap[a.status]||'#f3f4f6'};color:${statusColorMap[a.status]||'#6b7280'};font-weight:600;">${statusIconMap[a.status]||''} ${statusMap[a.status]||a.status}</span>
              ${aiTag}
            </div>
            <div style="font-size:12px;color:#9ca3af;margin-top:6px;">📅 截止日期：${escapeHtml(a.due_date || '无限制')}</div>
            ${supersededHtml}
            ${commentHtml}
          </div>
          <div style="text-align:right;flex-shrink:0;display:flex;flex-direction:column;align-items:flex-end;gap:8px;">
            ${scoreHtml}
            <div style="display:flex;gap:6px;">
              <button class="btn btn-sm" style="background:#f5f3ff;border:1px solid #ddd6fe;color:#6d28d9;border-radius:8px;font-size:12px;padding:6px 10px;flex-shrink:0;" onclick="event.stopPropagation()" data-view-question="${a.id}">📖 查看题目</button>
              <button class="btn btn-sm" style="background:#eff6ff;border:1px solid #bfdbfe;color:#2563eb;border-radius:8px;font-size:12px;padding:6px 12px;flex-shrink:0;" onclick="event.stopPropagation()" data-goto-folder="${escapeHtml(a.path)}">📁 去完成</button>
              <button class="btn btn-sm" style="${actionBg}border-radius:8px;font-size:12px;padding:6px 14px;flex-shrink:0;" onclick="event.stopPropagation()" data-submit-btn="${a.id}">${actionLabel}</button>
            </div>
          </div>
        </div>
      </div>`;
    }).join('')}</div>`;
    root.querySelectorAll('[data-submit-btn]').forEach(b => b.onclick = (e) => {
      e.stopPropagation();
      const item = items.find(a => a.id === b.dataset.submitBtn);
      submitAssignmentModal(b.dataset.submitBtn, item?.path || '');
    });
    root.querySelectorAll('[data-goto-folder]').forEach(b => b.onclick = (e) => {
      e.stopPropagation();
      const folderPath = b.dataset.gotoFolder;
      // 切换到网盘标签页并定位到作业文件夹
      State._fmCwd = folderPath || '';
      const navItem = document.querySelector('[data-tab="files"]');
      if (navItem) navItem.click();
    });
    root.querySelectorAll('[data-view-question]').forEach(b => b.onclick = (e) => {
      e.stopPropagation();
      viewAssignmentQuestion(b.dataset.viewQuestion);
    });
    root.querySelectorAll('[data-submit]').forEach(row => {
      row.onclick = () => {
        const item = items.find(a => a.id === row.dataset.submit);
        submitAssignmentModal(row.dataset.submit, item?.path || '');
      };
    });
    root.querySelectorAll('[data-view-grade]').forEach(row => {
      row.onclick = () => viewGradingResult(row.dataset.viewGrade);
    });
  } catch (e) { c.innerHTML = `<p style="color:#ef4444;">${escapeHtml(e.message)}</p>`; }
}

async function viewGradingResult(aid) {
  try {
    const result = await api(`/student/assignments/${aid}/result`);
    if (!result) { toast('作业不存在', 'error'); return; }
    if (!result.grading) { toast('暂无批改结果', 'warn'); return; }
    
    const g = result.grading;
    const sub = result.submission;
    const files = sub.files || [];
    // 修复 M1：重交后旧批改标记 superseded——不再展示旧成绩，提示"已重交，待重新批改"
    const superseded = !!g.superseded;

    let filesHtml = '';
    if (files.length > 0) {
      filesHtml = `<div style="margin-top:12px;">
        <div style="font-size:13px;font-weight:600;color:#374151;margin-bottom:8px;">📎 提交的文件</div>
        <div style="display:flex;flex-wrap:wrap;gap:8px;">
          ${files.map((f, i) => `<button class="btn btn-sm" data-view-file="${i}" style="font-size:11px;">📄 ${escapeHtml(f.name)}</button>`).join('')}
        </div>
        <pre id="view-file-content" style="margin-top:8px;background:#1e1e1e;color:#d4d4d4;padding:10px;border-radius:6px;font-size:12px;overflow:auto;max-height:300px;white-space:pre-wrap;font-family:Consolas,monospace;display:none;"></pre>
      </div>`;
    }
    
    let aiHtml = '';
    if (g.ai_score != null) {
      const isAuto = g.graded_by === 'auto';
      const blankKeys = Object.keys(g.ai_rubric || {}).filter(k => /^blank_\d+$/.test(k)).sort((x, y) => parseInt(x.split('_')[1]) - parseInt(y.split('_')[1]));
      const blankHtml = blankKeys.length ? `<div style="margin:8px 0;">${blankKeys.map(k => {
        const v = g.ai_rubric[k] || {};
        return `<div style="display:flex;align-items:center;gap:6px;padding:5px 8px;margin:3px 0;background:${v.is_correct ? '#f0fdf4' : '#fef2f2'};border-radius:6px;font-size:12px;">
          <span style="font-weight:600;min-width:36px;">${escapeHtml(v.label || k)}</span>
          <span style="color:${v.is_correct ? '#059669' : '#dc2626'};">${v.is_correct ? '✓ 正确' : '✗ 错误'}</span>
          <!-- 终审十七批（P2）：score/max_score 补 escapeHtml——历史库中 LLM 注入的字符串数值直插可执行存储型 XSS -->
          <span style="margin-left:auto;font-weight:600;">${escapeHtml(String(v.score ?? 0))}/${escapeHtml(String(v.max_score ?? 0))}</span>
        </div>
        <div style="font-size:12px;color:#6b7280;padding:0 8px 5px;">学生答案：${escapeHtml(v.student_answer || '（未作答）')}</div>`;
      }).join('')}</div>` : '';
      aiHtml = `<div style="background:${isAuto ? '#f0fdf4' : '#eff6ff'};border-radius:8px;padding:12px;margin-top:12px;">
        <div style="font-weight:600;color:${isAuto ? '#059669' : '#2563eb'};margin-bottom:8px;">${isAuto ? '⚙ 自动批改详情' : '🤖 AI 评分详情'}</div>
        <div style="display:flex;align-items:center;gap:16px;margin-bottom:8px;">
          <span>得分：<b style="font-size:18px;">${g.ai_score}</b> 分</span>
        </div>
        ${blankHtml}
        ${g.ai_comment ? `<div style="color:#374151;font-size:13px;">${escapeHtml(g.ai_comment)}</div>` : ''}
        ${(Array.isArray(g.ai_suggestions) ? g.ai_suggestions : []).length ? `<ul style="margin:8px 0 0;padding-left:16px;color:#6b7280;font-size:12px;">${(Array.isArray(g.ai_suggestions) ? g.ai_suggestions : []).map(s=>`<li>${escapeHtml(s)}</li>`).join('')}</ul>` : ''}
      </div>`;
    }
    
    modal('📋 批改结果', `
      <div style="display:flex;gap:16px;">
        <div style="flex:1;">
          <div style="background:#f9fafb;border-radius:8px;padding:16px;margin-bottom:12px;">
            <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;">
              <div style="font-size:14px;font-weight:600;">${superseded ? '批改状态' : '最终得分'}</div>
              ${(!superseded && g.is_excellent) ? '<span style="color:#f59e0b;font-size:16px;">⭐ 优秀作业</span>' : ''}
            </div>
            ${superseded
              ? `<div style="font-size:13px;color:#b45309;padding:8px 10px;background:#fffbeb;border-radius:6px;border:1px solid #fde68a;">⚠️ 您已重新提交，此前的成绩已失效，等待老师重新批改。</div>`
              : `<div style="font-size:36px;font-weight:800;color:#059669;">${g.score}<span style="font-size:16px;color:#9ca3af;"> 分</span></div>`}
          </div>
          ${superseded ? '' : `<div style="background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:12px;">
            <div style="font-size:13px;font-weight:600;color:#374151;margin-bottom:8px;">💬 教师评语</div>
            <div style="font-size:13px;color:#374151;white-space:pre-wrap;">${escapeHtml(g.comment || '暂无评语')}</div>
          </div>`}
          ${aiHtml}
          ${filesHtml}
        </div>
      </div>
    `, null, { okText: '关闭', hideCancel: true });
    
    document.querySelectorAll('[data-view-file]').forEach(btn => {
      btn.onclick = () => {
        const idx = parseInt(btn.dataset.viewFile);
        const content = files[idx]?.content || '';
        const pre = document.getElementById('view-file-content');
        if (pre) {
          pre.textContent = content;
          pre.style.display = content ? 'block' : 'none';
        }
      };
    });
  } catch (e) {
    toast(e.message, 'error');
  }
}

async function viewAssignmentQuestion(aid) {
  try {
    const q = await api(`/student/assignments/${encodeURIComponent(aid)}/question`);
    let desc = q.description || '';
    const imgMap = q.image_urls || {};
    const refFids = new Set();
    for (const mm of desc.matchAll(/attachment:(?:\/\/)?([A-Za-z0-9%._~-]+)/g)) {
      try { refFids.add(decodeURIComponent(mm[1])); } catch { refFids.add(mm[1]); }
    }
    if (desc.includes('attachment:')) {
      desc = desc.replace(/attachment:(?:\/\/)?([A-Za-z0-9%._~-]+)/g,
        (mm, enc) => { try { return imgMap[decodeURIComponent(enc)] || mm; } catch { return imgMap[enc] || mm; } });
    }
    // 描述里已经引用过的图片不再在下方重复展示
    const imgs = (q.attachments || []).filter(a => a.is_image && !refFids.has(a.id)).map((a, i) =>
      `<img src="${escapeHtml(a.url)}" alt="${escapeHtml(a.name || ('题图 ' + (i + 1)))}" style="max-width:100%;max-height:320px;border:1px solid #e5e7eb;border-radius:8px;background:#fff;margin:6px 8px 0 0;" />`).join('');
    const files = (q.attachments || []).filter(a => !a.is_image).map(a =>
      `<a href="${escapeHtml(a.url)}" target="_blank" rel="noopener noreferrer" style="display:inline-block;margin:4px 10px 0 0;font-size:13px;">📎 ${escapeHtml(a.name || '附件')}</a>`).join('');
    const tpls = (q.template_files || []).map(t =>
      `<code style="font-size:12px;margin-right:10px;">${escapeHtml(t.name || '')}</code>`).join('');
    const typeLabel = q.assignment_type === 'fill_blank' ? '填空题（自动批改）' : '主观题';
    modal(`📖 ${q.title || '作业题目'}`, `
      <div style="max-height:65vh;overflow:auto;font-size:14px;line-height:1.85;">
        <div style="font-size:12px;color:#6b7280;margin-bottom:8px;">${typeLabel}${q.due_date ? ' · 截止 ' + escapeHtml(q.due_date) : ''}</div>
        <div style="padding:12px 14px;background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;">${renderMarkdown(desc) || '<span style="color:#9ca3af;">（无题目描述）</span>'}</div>
        ${imgs ? `<div style="margin-top:10px;">${imgs}</div>` : ''}
        ${files ? `<div style="margin-top:10px;padding-top:8px;border-top:1px dashed #e5e7eb;">${files}</div>` : ''}
        ${tpls ? `<div style="margin-top:10px;font-size:12px;color:#6b7280;">模板文件：${tpls}</div>` : ''}
        <div style="margin-top:12px;font-size:12px;color:#9ca3af;">关闭本窗口后，点作业卡片上的「📁 去完成」进入网盘作答，完成后点「提交作业」。</div>
      </div>`, () => {}, { okText: '关闭', hideCancel: true });
  } catch (e) {
    toast('题目加载失败：' + (e.message || e), 'error');
  }
}

async function submitAssignmentModal(aid, folderPath = '') {
  let selectedFiles = [];
  let workspaceTree = [];

  const renderFileTree = (items, prefix = '', highlightPath = '') => {
    let html = '';
    for (const item of items) {
      const fp = prefix ? prefix + '/' + item.name : item.name;
      if (item.type === 'dir') {
        const isHighlight = highlightPath && (fp === highlightPath || highlightPath.startsWith(fp + '/'));
        const isExactMatch = fp === highlightPath;
        const highlightStyle = isExactMatch ? 'background:#eff6ff;border:1px solid #bfdbfe;border-radius:4px;padding:2px 6px;' : '';
        const startOpen = isHighlight;
        html += `<div class="ws-dir-item" style="padding:4px 0;">
          <span style="cursor:pointer;font-weight:500;${highlightStyle}" data-toggle-dir="${escapeHtml(fp)}">${isExactMatch ? '📂' : '📁'} ${escapeHtml(item.name)}</span>
          <div id="ws-dir-children-${escapeHtml(fp).replace(/\//g, '__')}" style="display:${startOpen ? 'block' : 'none'};padding-left:20px;">${startOpen && item.children ? renderFileTree(item.children, fp, highlightPath) : ''}</div>
        </div>`;
      } else {
        const checked = selectedFiles.includes(fp);
        const isHighlight = highlightPath && fp.startsWith(highlightPath + '/');
        const highlightStyle = isHighlight ? 'background:#f0fdf4;border-radius:4px;padding:2px 4px;' : '';
        const ext = item.name.split('.').pop().toLowerCase();
        const isAudio = ['mp3','wav','flac','ogg','aac','m4a','wma','aiff'].includes(ext);
        html += `<div class="ws-file-item" style="padding:4px 0;display:flex;align-items:center;gap:8px;${highlightStyle}">
          <input type="checkbox" class="ws-file-cb" value="${escapeHtml(fp)}" ${checked ? 'checked' : ''} style="width:16px;height:16px;accent-color:#4f46e5;cursor:pointer;" />
          <span style="font-size:13px;">📄 ${escapeHtml(item.name)}</span>
          ${isAudio ? `<button class="ws-copy-link-btn" data-fp="${escapeHtml(fp)}" title="复制公开链接（用于翻唱参考音频等）" style="font-size:11px;padding:0 6px;height:22px;line-height:22px;background:#f3f4f6;border:1px solid #d1d5db;border-radius:4px;cursor:pointer;color:#6b7280;white-space:nowrap;">🔗 复制链接</button>` : ''}
        </div>`;
      }
    }
    return html;
  };

  try {
    const treeRes = await _getWsTree();
    workspaceTree = treeRes.files || treeRes;
  } catch (e) {
    workspaceTree = [];
  }

  const openDir = (dirPath, children) => {
    const el = document.getElementById('ws-dir-children-' + dirPath.replace(/\//g, '__'));
    if (el) {
      if (el.style.display === 'none') {
        el.innerHTML = renderFileTree(children, dirPath);
        el.style.display = 'block';
        bindFileCheckboxes();
        bindDirToggles();
        bindCopyLinkButtons();
      } else {
        el.style.display = 'none';
      }
    }
  };

  const bindFileCheckboxes = () => {
    document.querySelectorAll('.ws-file-cb').forEach(cb => {
      cb.onchange = () => {
        if (cb.checked) {
          if (!selectedFiles.includes(cb.value)) selectedFiles.push(cb.value);
        } else {
          selectedFiles = selectedFiles.filter(f => f !== cb.value);
        }
        updateSelectedList();
      };
    });
  };

  const bindDirToggles = () => {
    document.querySelectorAll('[data-toggle-dir]').forEach(el => {
      el.onclick = () => {
        const dirPath = el.dataset.toggleDir;
        const dirItem = findDirByPath(workspaceTree, dirPath);
        if (dirItem && dirItem.children) {
          openDir(dirPath, dirItem.children);
        }
      };
    });
  };

  // 终审修复（P2-4）：重构——原实现前半段遍历仅返回 null（死逻辑，且目标目录
  // 无 children 键时误判为 null），后半段逐段查找未校验 type==='dir'，同名文件
  // 可能被误当目录返回。统一为逐段按 type==='dir' 匹配的干净实现
  const findDirByPath = (items, path) => {
    const parts = path.split('/');
    let node = items.find(x => x.name === parts[0] && x.type === 'dir');
    for (let i = 1; node && i < parts.length; i++) {
      node = (node.children || []).find(x => x.name === parts[i] && x.type === 'dir');
    }
    return node || null;
  };

  const updateSelectedList = () => {
    const listEl = document.getElementById('selected-files-list');
    if (listEl) {
      if (selectedFiles.length === 0) {
        listEl.innerHTML = '<span style="color:#9ca3af;font-size:12px;">未选择文件</span>';
      } else {
        listEl.innerHTML = selectedFiles.map(f => `<span style="display:inline-flex;align-items:center;gap:4px;background:#f3f4f6;padding:2px 8px;border-radius:4px;font-size:12px;">📄 ${escapeHtml(f)} <span style="cursor:pointer;color:#ef4444;" data-remove-file="${escapeHtml(f)}">✕</span></span>`).join(' ');
      }
      document.querySelectorAll('[data-remove-file]').forEach(btn => {
        btn.onclick = () => {
          selectedFiles = selectedFiles.filter(f => f !== btn.dataset.removeFile);
          // 终审修复（P2-3）：value 属性写入时经 escapeHtml 实体化，原始路径含
          // & " 时按值拼选择器匹配不到勾选框——改按 value 属性遍历匹配
          const cb = Array.from(document.querySelectorAll('.ws-file-cb')).find(x => x.value === btn.dataset.removeFile);
          if (cb) cb.checked = false;
          updateSelectedList();
        };
      });
    }
  };

  const treeHtml = workspaceTree.length > 0 ? renderFileTree(workspaceTree, '', folderPath) : '<p style="color:#9ca3af;font-size:13px;">网盘为空，请先在网盘中上传文件</p>';

  modal('📤 提交作业 - 选择文件', `
    <div style="display:flex;gap:16px;">
      <div style="flex:1;max-height:300px;overflow:auto;border:1px solid #e5e7eb;border-radius:8px;padding:10px;background:#fafafa;">
        <div style="font-size:13px;font-weight:600;color:#374151;margin-bottom:8px;">📂 我的网盘${folderPath ? ` <span style="color:#2563eb;font-weight:400;font-size:12px;">（已定位到作业文件夹）</span>` : ''}</div>
        <div id="ws-file-picker">${treeHtml}</div>
      </div>
      <div style="flex:1;max-height:300px;overflow-auto;border:1px solid #e5e7eb;border-radius:8px;padding:10px;background:#f9fafb;">
        <div style="font-size:13px;font-weight:600;color:#374151;margin-bottom:8px;">✅ 已选择 (${selectedFiles.length})</div>
        <div id="selected-files-list">${selectedFiles.length === 0 ? '<span style="color:#9ca3af;font-size:12px;">点击左侧文件进行选择</span>' : selectedFiles.map(f => `<span style="display:inline-flex;align-items:center;gap:4px;background:#eff6ff;padding:3px 8px;border-radius:6px;font-size:12px;margin:2px;border:1px solid #bfdbfe;">📄 ${escapeHtml(f)} <span style="cursor:pointer;color:#ef4444;font-weight:bold;" data-remove-file="${escapeHtml(f)}">✕</span></span>`).join(' ')}</div>
      </div>
    </div>
    <div class="form-group" style="margin-top:12px;"><label>备注（可选）</label><textarea id="sub-note" rows="2" placeholder="可选的提交说明" style="border-radius:6px;"></textarea></div>`, async () => {
      const files = selectedFiles.map(p => ({ path: p }));
      const note = $('#sub-note').value.trim();
      if (files.length === 0) {
        toast('请至少选择一个文件', 'warn');
        return false;
      }
      try {
        await api(`/student/assignments/${aid}/submit`, { method: 'POST', body: JSON.stringify({ files, note }) });
        toast('提交成功');
        const mainArea = document.getElementById('student-main');
        if (mainArea) renderStudentAssignments(mainArea);
      } catch (e) {
        toast(e.message, 'error');
        return false; // 提交失败保留弹窗与已选文件
      }
    }, { width: '700px' });

  bindFileCheckboxes();
  bindDirToggles();
  // 修复 M3：初始渲染的"复制链接"按钮未绑定（原仅目录展开/文件列表加载时绑定），
  // 首次打开弹窗时对可见文件点复制链接无反应
  if (window.bindCopyLinkButtons) bindCopyLinkButtons();

  // 自动滚动到作业文件夹位置
  // 终审修复（P2-3）：写入用 escapeHtml(fp)（& " ' 被实体化），原实现用原始
  // folderPath 拼 CSS 选择器，含 & " 的文件夹名匹配失败（高亮静默失效甚至
  // 抛 SyntaxError）——改按 dataset 值遍历匹配
  if (folderPath) {
    setTimeout(() => {
      const picker = document.getElementById('ws-file-picker');
      const highlight = picker ? Array.from(picker.querySelectorAll('[data-toggle-dir]')).find(el => el.dataset.toggleDir === folderPath) : null;
      if (highlight) highlight.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }, 100);
  }
}

// ============= 教师作业管理 =============
async function assignmentFromBank(classes) {
  let data;
  try { data = await api('/admin/python-bank'); }
  catch (e) { return toast('题库加载失败：' + (e.message || e), 'error'); }
  const items = data.items || [];
  const selected = new Set();
  const scoreOverrides = {};
  // V6.4.1：默认分值方案（与后端 default_scores 一致）
  const defaultScores = (n) => {
    if (n <= 0) return [];
    if (n === 1) return [10];
    if (n === 2) return [5, 5];
    if (n === 3) return [3, 3, 4];
    if (n === 4) return [2.5, 2.5, 2.5, 2.5];
    const base = Math.round((10 / n) * 100) / 100;
    const out = Array(n).fill(base);
    out[n - 1] = Math.round((10 - base * (n - 1)) * 100) / 100;
    return out;
  };
  const classOpts = (classes || []).filter(c => c.is_active !== false).map(c =>
    `<label style="display:flex;align-items:center;gap:6px;font-size:13px;padding:3px 6px;cursor:pointer;">
      <input type="checkbox" class="afb-class-cb" value="${escapeHtml(c.id)}" style="accent-color:#4f46e5;" />
      ${escapeHtml(c.class_name)}
    </label>`).join('');
  const renderRows = (kw = '', diff = '') => {
    const q = String(kw || '').trim().toLowerCase();
    const list = items.filter(it => {
      if (diff && String(it.difficulty || 1) !== String(diff)) return false;
      if (!q) return true;
      const hay = [it.folder, it.title, it.knowledge].concat(it.knowledge_names || [], it.knowledge_points || []).join(' ').toLowerCase();
      return hay.includes(q);
    });
    return list.map(it => `
      <label style="display:flex;align-items:flex-start;gap:8px;padding:5px 8px;border-bottom:1px solid #f3f4f6;cursor:pointer;">
        <input type="checkbox" class="afb-q-cb" value="${escapeHtml(it.folder)}" ${selected.has(it.folder) ? 'checked' : ''} data-kw="${escapeHtml((it.title + ' ' + (it.knowledge || '')).toLowerCase())}" style="margin-top:3px;accent-color:#4f46e5;" />
        <span style="flex:1;min-width:0;">
          <span style="font-size:13px;font-weight:500;">${escapeHtml(it.title)}</span>
          <span style="font-size:11px;margin-left:6px;color:${escapeHtml(it.difficulty_color || '#16a34a')};font-weight:600;">${escapeHtml(it.difficulty_stars || '')} ${escapeHtml(it.difficulty_label || '')}</span>
          <span style="font-size:11px;color:#9ca3af;margin-left:6px;">${it.blank_count} 空${it.has_images ? ' · 🖼' : ''}${it.has_tables ? ' · 表' : ''}</span>
          <br><span style="font-size:11px;color:#9ca3af;">${escapeHtml(it.knowledge_names && it.knowledge_names.length ? it.knowledge_names.join('、') : (it.knowledge || ''))}</span>
        </span>
      </label>`).join('') || '<div style="padding:16px;color:#9ca3af;text-align:center;">没有匹配的题目</div>';
  };
  modal('📚 从题库布置作业', `
    <div style="display:flex;gap:16px;min-height:420px;">
      <div style="width:220px;flex:none;border-right:1px solid #e5e7eb;padding-right:12px;display:flex;flex-direction:column;gap:8px;">
        <div style="font-size:13px;font-weight:600;">接收班级</div>
        <div style="max-height:160px;overflow:auto;border:1px solid #e5e7eb;border-radius:6px;padding:4px;">${classOpts || '<div style="padding:8px;color:#9ca3af;font-size:12px;">暂无班级</div>'}</div>
        <label style="font-size:12px;color:#6b7280;">截止日期<input type="date" id="afb-due" style="width:100%;margin-top:3px;padding:5px;border:1px solid #d1d5db;border-radius:5px;" /></label>
        <label style="font-size:12px;color:#6b7280;">分值方案
          <select id="afb-mode" style="width:100%;margin-top:3px;padding:5px;border:1px solid #d1d5db;border-radius:5px;font-size:12px;">
            <option value="auto">自动（2空5/5，3空3/3/4，4空2.5×4，其它均分10）</option>
            <option value="uniform">统一每空</option>
          </select>
        </label>
        <label id="afb-uniform-wrap" style="font-size:12px;color:#6b7280;display:none;">每空分值<input type="number" id="afb-uniform" value="2" min="0.5" max="50" step="0.5" style="width:100%;margin-top:3px;padding:5px;border:1px solid #d1d5db;border-radius:5px;" /></label>
        <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer;"><input type="checkbox" id="afb-publish" /> 生成后立即发布</label>
        <div style="font-size:11px;color:#9ca3af;line-height:1.6;">题目会快照成正式作业；公式图/表格自动带入，不随题库后续修改。</div>
      </div>
      <div style="flex:1;min-width:0;display:flex;flex-direction:column;">
        <div style="display:flex;gap:8px;align-items:center;margin-bottom:6px;">
          <input id="afb-search" placeholder="🔍 搜索题号 / 文件名 / 知识点" style="flex:1;padding:6px 9px;border:1px solid #d1d5db;border-radius:6px;font-size:13px;" />
          <select id="afb-diff" style="padding:6px;border:1px solid #d1d5db;border-radius:6px;font-size:12px;" title="按难度筛选">
            <option value="">全部难度</option><option value="1">★☆☆ 基础</option><option value="2">★★☆ 进阶</option><option value="3">★★★ 挑战</option>
          </select>
          <button class="btn btn-sm" id="afb-all" type="button">全选当前</button>
          <button class="btn btn-sm" id="afb-none" type="button">全不选</button>
        </div>
        <div style="font-size:12px;color:#6b7280;margin-bottom:4px;">共 ${items.length} 题，已选 <b id="afb-count">0</b> 题</div>
        <div id="afb-list" style="flex:1;min-height:0;max-height:38vh;overflow:auto;border:1px solid #e5e7eb;border-radius:6px;">${renderRows()}</div>
        <div style="margin-top:8px;font-size:12px;color:#6b7280;">已选题分值（可逐空修改）</div>
        <div id="afb-scores" style="max-height:22vh;overflow:auto;border:1px solid #e5e7eb;border-radius:6px;padding:6px;background:#fafafa;"></div>
      </div>
    </div>`, async () => {
    const folders = [...selected];
    const cids = [...document.querySelectorAll('.afb-class-cb:checked')].map(cb => cb.value);
    if (!folders.length) { toast('请至少选择一道题', 'warn'); return false; }
    if (document.getElementById('afb-publish').checked && !cids.length) {
      toast('立即发布需要先选择接收班级', 'warn'); return false;
    }
    try {
      const r = await api('/admin/python-bank/create-assignments', {
        method: 'POST',
        body: JSON.stringify({
          folders, class_ids: cids,
          due_date: document.getElementById('afb-due').value || '',
          score_mode: document.getElementById('afb-mode').value,
          uniform_score: parseFloat(document.getElementById('afb-uniform').value) || 2,
          per_question_scores: Object.fromEntries(folders.map(f => [f, scoreOverrides[f] || []])),
          publish: document.getElementById('afb-publish').checked,
        }),
      });
      if (r.failures && r.failures.length) {
        toast(`已生成 ${r.total} 份，${r.failures.length} 份发布失败：${r.failures[0].error}`, 'error');
        return false;
      }
      toast(`已生成 ${r.total} 份作业${r.published ? `，已发布 ${r.published} 份` : '（草稿）'}`);
      setTimeout(() => loadAdminTab('assignments'), 300);
      return true;
    } catch (e) { toast(e.message || '生成失败', 'error'); return false; }
  }, { okText: '生成作业', width: '860px' });
  const listEl = document.getElementById('afb-list');
  const updateCount = () => {
    const el = document.getElementById('afb-count'); if (el) el.textContent = String(selected.size);
  };
  const defaultFor = (n) => (document.getElementById('afb-mode')?.value === 'uniform'
    ? Array(n).fill(parseFloat(document.getElementById('afb-uniform')?.value) || 2)
    : defaultScores(n));
  const scoreFor = (folder) => {
    const it = items.find(x => String(x.folder) === String(folder));
    const n = it ? it.blank_count : 0;
    const cur = scoreOverrides[folder];
    if (!Array.isArray(cur) || cur.length !== n) scoreOverrides[folder] = defaultFor(n);
    return scoreOverrides[folder];
  };
  const renderScores = () => {
    const el = document.getElementById('afb-scores');
    if (!el) return;
    const list = [...selected].map(f => items.find(x => String(x.folder) === String(f))).filter(Boolean);
    if (!list.length) {
      el.innerHTML = '<div style="color:#9ca3af;font-size:12px;padding:4px;">尚未选择题目</div>';
      return;
    }
    el.innerHTML = list.map(it => {
      const sc = scoreFor(it.folder);
      const total = sc.reduce((a, b) => a + (Number(b) || 0), 0);
      const inputs = sc.map((v, i) =>
        `<input type="number" min="0.5" max="50" step="0.5" data-sf="${escapeHtml(it.folder)}" data-si="${i}" value="${v}" title="第 ${i + 1} 空分值" style="width:62px;padding:3px 4px;border:1px solid #d1d5db;border-radius:4px;font-size:12px;text-align:center;" />`).join('');
      return `<div data-srow="${escapeHtml(it.folder)}" style="padding:5px 2px;border-bottom:1px dashed #e5e7eb;">
        <div style="font-size:12px;display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
          <b style="font-weight:600;">${escapeHtml(it.title)}</b>
          <span style="color:#9ca3af;">${it.blank_count} 空</span>
          <span data-stotal style="color:#2563eb;">总分 ${total.toFixed(2)}</span>
        </div>
        <div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:4px;">${inputs}</div>
      </div>`;
    }).join('');
    el.querySelectorAll('[data-sf]').forEach(inp => inp.oninput = () => {
      const f = inp.dataset.sf, i = +inp.dataset.si;
      const arr = scoreOverrides[f] || [];
      arr[i] = parseFloat(inp.value) || 0;
      scoreOverrides[f] = arr;
      const row = inp.closest('[data-srow]');
      const totalEl = row && row.querySelector('[data-stotal]');
      if (totalEl) totalEl.textContent = `总分 ${arr.reduce((a, b) => a + (Number(b) || 0), 0).toFixed(2)}`;
    });
  };
  const bind = () => {
    document.querySelectorAll('.afb-q-cb').forEach(cb => cb.onchange = () => {
      if (cb.checked) { selected.add(cb.value); scoreFor(cb.value); }
      else { selected.delete(cb.value); delete scoreOverrides[cb.value]; }
      updateCount(); renderScores();
    });
    updateCount(); renderScores();
  };
  bind();
  const searchEl = document.getElementById('afb-search');
  const diffEl = document.getElementById('afb-diff');
  const rerenderBankRows = () => { listEl.innerHTML = renderRows(searchEl?.value || '', diffEl?.value || ''); bind(); };
  if (searchEl) searchEl.oninput = () => {
    clearTimeout(searchEl._t);
    searchEl._t = setTimeout(rerenderBankRows, 120);
  };
  if (diffEl) diffEl.onchange = rerenderBankRows;
  document.getElementById('afb-all').onclick = () => {
    document.querySelectorAll('.afb-q-cb').forEach(cb => {
      cb.checked = true; selected.add(cb.value); scoreFor(cb.value);
    });
    updateCount(); renderScores();
  };
  document.getElementById('afb-none').onclick = () => {
    selected.clear(); Object.keys(scoreOverrides).forEach(k => delete scoreOverrides[k]);
    document.querySelectorAll('.afb-q-cb').forEach(cb => { cb.checked = false; });
    updateCount(); renderScores();
  };
  const modeEl = document.getElementById('afb-mode');
  const uniformWrap = document.getElementById('afb-uniform-wrap');
  const applyMode = () => {
    if (uniformWrap) uniformWrap.style.display = modeEl.value === 'uniform' ? '' : 'none';
    for (const f of selected) {
      const it = items.find(x => String(x.folder) === String(f));
      if (it) scoreOverrides[f] = defaultFor(it.blank_count);
    }
    renderScores();
  };
  if (modeEl) modeEl.onchange = applyMode;
  const uniformEl = document.getElementById('afb-uniform');
  if (uniformEl) uniformEl.onchange = () => { if (modeEl && modeEl.value === 'uniform') applyMode(); };
}

async function tabAssignments(c) {
  const myGen = _adminTabGen;
  const classes = await api('/admin/classes');
  if (_adminTabGen !== myGen) return;
  // 分页加载（每页 20 条 + 页码导航；后端 /admin/assignments 原生支持 page/page_size）
  const PAGE_SIZE = 20;
  let items = [], total = 0, page = 1;

  c.innerHTML = `<div class="card">
    <div class="toolbar"><h2>📋 作业管理</h2><div style="flex:1;"></div>
      <button class="btn" id="clear-sub-assign" title="按班级与作业标题勾选，一次性清除对应提交记录（含批改成绩）">🧹 清除提交记录</button>
      <button class="btn" id="export-assign" title="导出全部作业（含附件），用于数据迁移备份">📤 导出作业</button>
      <button class="btn" id="import-assign" title="从备份 zip 批量导入作业（导入为草稿）">📥 导入作业</button>
      <input type="file" id="import-assign-file" accept=".zip" style="display:none;" />
      <button class="btn btn-primary" id="batch-pub-assign" style="display:none;">📢 批量发布</button>
      <button class="btn btn-danger" id="batch-del-assign" style="display:none;">🗑️ 批量删除</button>
      <button class="btn" id="assign-from-bank" title="从学生端 Python 题库挑选题目生成作业（自动带公式图/表格）">📚 从题库布置作业</button>
      <button class="btn btn-primary" id="new-assign">+ 创建作业</button>
    </div>
    <div style="padding:0 0 10px;font-size:12px;color:#6b7280;">
      <label><input type="checkbox" id="sel-all-assign" /> 全选本页</label>
    </div>
    <div id="assign-list">加载中…</div>
    <div id="assign-pager" style="display:flex;justify-content:center;align-items:center;gap:6px;padding:12px 0 2px;flex-wrap:wrap;"></div>
  </div>`;

  const getChecked = () => [...c.querySelectorAll('.assign-cb:checked')].map(cb => cb.dataset.aid);

  const toggleBatchBtn = () => {
    const has = getChecked().length > 0;
    const pubBtn = document.getElementById('batch-pub-assign');
    const delBtn = document.getElementById('batch-del-assign');
    if (pubBtn) pubBtn.style.display = has ? '' : 'none';
    if (delBtn) delBtn.style.display = has ? '' : 'none';
  };

  const renderList = () => {
    const listEl = document.getElementById('assign-list');
    if (!listEl) return;
    // 重建前快照已勾选的 aid（重渲染会清空所有勾选，而 header 的"全选"与
    // 批量按钮仍按旧状态显示——状态错位）
    const checkedBefore = new Set(getChecked());
    listEl.innerHTML = items.length === 0 ? '<p style="color:#9ca3af;">暂无作业</p>' : items.map(a => `
      <div class="card" style="margin-bottom:10px;" data-aid="${a.id}">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
          <div style="display:flex;align-items:center;gap:8px;flex:1;min-width:200px;cursor:pointer;" class="assign-row-info">
            <input type="checkbox" class="assign-cb" data-aid="${a.id}" onclick="event.stopPropagation();" />
            <div>
              <strong>${escapeHtml(a.title)}</strong>
              <span style="color:#6b7280;font-size:12px;margin-left:8px;">截止：${escapeHtml(a.due_date || '-')}</span>
              ${a.attachments?.length ? `<span style="font-size:11px;color:#3b82f6;margin-left:6px;">📎 ${a.attachments.length} 附件</span>` : ''}
            </div>
          </div>
          <div style="display:flex;gap:8px;align-items:center;">
            ${a.stats ? `<span style="font-size:12px;color:#6b7280;">已交 ${a.stats.submitted}/${a.stats.total_students}</span>
              ${a.stats.ungraded > 0 ? `<span class="tag tag-danger">${a.stats.ungraded} 待批</span>` : `<span class="tag tag-success">全部批完</span>`}` : ''}
            ${a.status==='draft' ? `<button class="btn btn-primary btn-sm" data-pub="${a.id}">📢 发布</button>` : ''}
            <span class="tag ${a.status==='published'?'tag-success':'tag-warning'}">${a.status==='draft'?'草稿':'已发布'}</span>
            <button class="btn btn-sm" style="font-size:10px;padding:1px 5px;color:#ef4444;" data-del="${a.id}" title="删除">✕</button>
          </div>
        </div>
      </div>`).join('');
    // 行级事件重绑（列表重渲染后）
    c.querySelectorAll('.assign-cb').forEach(cb => {
      cb.checked = checkedBefore.has(cb.dataset.aid);  // 恢复重建前的勾选状态
      cb.onchange = () => {
        // 同步"全选"复选框：取消任一行即取消全选
        const selAll = document.getElementById('sel-all-assign');
        const checkedCount = c.querySelectorAll('.assign-cb:checked').length;
        if (selAll && selAll.checked && checkedCount < c.querySelectorAll('.assign-cb').length) {
          selAll.checked = false;
        }
        toggleBatchBtn();
      };
    });
    c.querySelectorAll('[data-del]').forEach(btn => btn.onclick = (e) => {
      e.stopPropagation();
      const aid = btn.dataset.del;
      const a = items.find(x => x.id === aid);
      const dialogHtml = `
        <div>
          <p>确定删除作业「${a?.title || aid}」吗？<br>将同时删除附件、提交记录和学生网盘中的对应文件夹，此操作不可恢复。</p>
          <label style="display:flex;align-items:center;gap:8px;margin-top:16px;padding:12px;background:#fef2f2;border-radius:8px;cursor:pointer;font-size:14px;">
            <input type="checkbox" id="del-teacher-ws-cb" style="width:16px;height:16px;accent-color:#ef4444;cursor:pointer;" />
            <span>同时清除我的网盘中相应作业文件夹及其内容</span>
          </label>
        </div>
      `;
      modal('删除作业', dialogHtml, async () => {
        const deleteTeacherWs = document.getElementById('del-teacher-ws-cb')?.checked || false;
        try {
          await api(`/admin/assignments/${aid}`, { method: 'DELETE', body: JSON.stringify({ delete_teacher_workspace: deleteTeacherWs }) });
          toast('已删除'); loadPage(page);  // 页码越界（末页删空）由 loadPage 兜底回退
        } catch (e) { toast(e.message || '删除失败', 'error'); }
      }, { danger: true, okText: '确认删除' });
    });
    c.querySelectorAll('[data-pub]').forEach(btn => btn.onclick = async (e) => {
      e.stopPropagation();
      try {
        const r = await api(`/admin/assignments/${btn.dataset.pub}/publish`, { method: 'POST' });
        toast(`已发布到 ${r.published} / ${r.total_students} 名学生`); loadPage(page);
      } catch (e) { toast(e.message, 'error'); }
    });
    c.querySelectorAll('.assign-row-info').forEach(el => el.onclick = async () => {
      const aid = el.closest('[data-aid]').dataset.aid;
      const a = items.find(x => x.id === aid);
      assignmentDetail(a, classes);
    });
    // 重渲染后同步批量按钮与"全选"显示状态
    toggleBatchBtn();
    const selAll = document.getElementById('sel-all-assign');
    const checkedCount = c.querySelectorAll('.assign-cb:checked').length;
    if (selAll) selAll.checked = checkedCount > 0 && checkedCount === c.querySelectorAll('.assign-cb').length;
  };

  const totalPages = () => Math.max(1, Math.ceil(total / PAGE_SIZE));

  const renderPager = () => {
    const el = document.getElementById('assign-pager');
    if (!el) return;
    if (total <= 0) { el.innerHTML = ''; return; }
    const tp = totalPages();
    // 页码窗口：首末页恒显 + 当前页 ±2，间隔以 … 表示
    const nums = [1];
    for (let n = page - 2; n <= page + 2; n++) if (n > 1 && n < tp && !nums.includes(n)) nums.push(n);
    if (tp > 1) nums.push(tp);
    nums.sort((x, y) => x - y);
    let html = `<span style="font-size:12px;color:#6b7280;">共 ${total} 条 · ${tp} 页</span>`;
    html += `<button class="btn btn-sm" id="pg-prev" ${page <= 1 ? 'disabled' : ''}>‹ 上一页</button>`;
    let prev = 0;
    for (const n of nums) {
      if (prev && n - prev > 1) html += `<span style="color:#9ca3af;font-size:12px;">…</span>`;
      html += `<button class="btn btn-sm${n === page ? ' btn-primary' : ''}" data-pg="${n}"${n === page ? ' disabled' : ''}>${n}</button>`;
      prev = n;
    }
    html += `<button class="btn btn-sm" id="pg-next" ${page >= tp ? 'disabled' : ''}>下一页 ›</button>`;
    el.innerHTML = html;
    const go = (p) => { if (p >= 1 && p <= tp && p !== page) loadPage(p); };
    const prevBtn = document.getElementById('pg-prev');
    const nextBtn = document.getElementById('pg-next');
    if (prevBtn) prevBtn.onclick = () => go(page - 1);
    if (nextBtn) nextBtn.onclick = () => go(page + 1);
    el.querySelectorAll('[data-pg]').forEach(b => { b.onclick = () => go(parseInt(b.dataset.pg, 10)); });
  };

  const loadPage = async (p) => {
    const listEl = document.getElementById('assign-list');
    if (listEl) listEl.innerHTML = '加载中…';
    try {
      const r = await api(`/admin/assignments?page_size=${PAGE_SIZE}&page=${p}`);
      if (_adminTabGen !== myGen) return;
      page = r.page || p;
      total = r.total ?? 0;
      items = r.items || [];
      // 页码越界兜底（删除/清除后最后一页变空 → 回退到最后一页）
      if (items.length === 0 && page > 1 && total > 0) return loadPage(totalPages());
      renderList(); renderPager();
    } catch (e) {
      if (_adminTabGen !== myGen) return;
      if (listEl) listEl.innerHTML = `<p style="color:#ef4444;">${escapeHtml(e.message)}</p>`;
    }
  };

  // 首次加载第 1 页
  await loadPage(1);

  // 全选仅作用于当前页（分页视图下跨页选择易误操作，跨页请使用批量接口的筛选）
  $('#sel-all-assign').onclick = () => {
    const checked = $('#sel-all-assign').checked;
    c.querySelectorAll('.assign-cb').forEach(cb => cb.checked = checked);
    toggleBatchBtn();
  };

  // 导出全部作业（数据迁移备份）
  $('#export-assign').onclick = () => {
    downloadFile('/admin/assignments/export-all', '作业备份.zip');
  };

  // 导入作业备份 zip（批量创建草稿）
  $('#import-assign').onclick = () => $('#import-assign-file').click();
  $('#import-assign-file').onchange = async () => {
    const input = document.getElementById('import-assign-file');
    const file = input?.files?.[0];
    if (!file) return;
    try {
      const r = await uploadFile('/admin/assignments/import', file);
      const imported = Array.isArray(r.imported) ? r.imported : [];
      const skipped = Array.isArray(r.skipped) ? r.skipped : [];
      const lines = [];
      if (imported.length) {
        lines.push(`<div style="font-weight:600;color:#059669;margin-bottom:6px;">✅ 成功导入 ${imported.length} 个作业（均为草稿，发布前请先设置接收班级/学生）</div>`);
        lines.push(...imported.map(it => `<div style="padding:4px 8px;background:#f9fafb;border-radius:4px;margin:2px 0;font-size:13px;">${escapeHtml(it.title)}${it.new_title && it.new_title !== it.title ? ' → <b>' + escapeHtml(it.new_title) + '</b>' : ''}${(it.attachments_skipped || []).length ? `<span style="color:#d97706;font-size:12px;">（跳过 ${it.attachments_skipped.length} 个缺失附件）</span>` : ''}</div>`));
      }
      if (skipped.length) {
        lines.push(`<div style="font-weight:600;color:#dc2626;margin:10px 0 6px;">⚠️ 跳过 ${skipped.length} 个作业</div>`);
        lines.push(...skipped.map(s => `<div style="padding:4px 8px;background:#fef2f2;border-radius:4px;margin:2px 0;font-size:13px;">${escapeHtml(s.title)}：${escapeHtml(s.reason)}</div>`));
      }
      if (!lines.length) lines.push('<div style="color:#6b7280;">备份中无作业</div>');
      modal('📥 导入结果', lines.join(''), null, { width: '520px' });
      loadAdminTab('assignments');  // 刷新列表（缓存已失效）
    } catch (e) {
      toast(e.message || '导入失败', 'error');
    } finally {
      input.value = '';
    }
  };

  // 批量发布：勾选的作业统一发布，并统一设定接收班级（覆盖各作业原班级设置）
  $('#batch-pub-assign').onclick = () => {
    const ids = getChecked();
    if (!ids.length) return toast('请先勾选作业', 'warn');
    if (!(classes || []).length) return toast('暂无班级，请先在「班级管理」创建班级', 'error');
    const clsRows = classes.map(cl => `
      <label style="display:flex;align-items:center;gap:8px;padding:6px 10px;background:#f9fafb;border-radius:6px;margin:3px 0;cursor:pointer;font-size:14px;">
        <input type="checkbox" class="bp-class-cb" value="${cl.id}" style="width:15px;height:15px;accent-color:#2563eb;cursor:pointer;" />
        <span>${escapeHtml(cl.class_name)}</span>
        <span style="color:#9ca3af;font-size:12px;margin-left:auto;">${cl.student_count ?? 0} 人</span>
      </label>`).join('');
    const dialogHtml = `
      <div>
        <p>将把选中的 <b>${ids.length}</b> 个作业统一发布，并把接收班级设定为下面勾选的班级（覆盖各作业原班级设置；作业中显式指定的个别学生保留）。</p>
        <div style="display:flex;justify-content:space-between;align-items:center;margin:10px 0 4px;">
          <strong style="font-size:13px;">🏫 接收班级</strong>
          <label style="font-size:12px;color:#6b7280;cursor:pointer;"><input type="checkbox" id="bp-class-all" /> 全选</label>
        </div>
        <div style="max-height:220px;overflow:auto;border:1px solid #e5e7eb;border-radius:8px;padding:6px;">${clsRows}</div>
        <p style="font-size:12px;color:#d97706;margin-top:10px;">⚠️ 学生网盘中已被修改过的同名文件不会被覆盖（计入"跳过"）；已发布作业会同步补发文件到新增班级。</p>
      </div>`;
    modal('📢 批量发布作业', dialogHtml, async () => {
      const cids = [...document.querySelectorAll('.bp-class-cb:checked')].map(cb => cb.value);
      if (!cids.length) { toast('请选择接收班级', 'warn'); return false; }
      try {
        const r = await api('/admin/assignments/batch-publish', {
          method: 'POST',
          body: JSON.stringify({ assignment_ids: ids, class_ids: cids }),
        });
        loadPage(page);  // 刷新列表（状态/接收班级已变）
        const results = r.results || [];
        const bad = results.filter(x => !x.ok);
        const hasDetail = bad.length > 0 || results.some(x =>
          (x.skipped_students || []).length > 0 || (x.failed_students || []).length > 0);
        if (hasDetail) {
          // modal() 内部会先完整关闭旧弹窗（含监听器清理），随后的 return false
          // 跳过旧 onConfirm 的 closeModal，避免清掉本结果弹窗
          const okLines = results.filter(x => x.ok).map(x => {
            const sk = (x.skipped_students || []).length;
            const fd = (x.failed_students || []).length;
            return `<div style="padding:4px 8px;background:#f9fafb;border-radius:4px;margin:2px 0;font-size:13px;">✅ ${escapeHtml(x.title || x.assignment_id)}：已发布到 ${x.published}/${x.total_students} 名学生${sk ? `，跳过 ${sk} 人（文件已修改）` : ''}${fd ? `，失败 ${fd} 人` : ''}</div>`;
          });
          const badLines = bad.map(x => `<div style="padding:4px 8px;background:#fef2f2;border-radius:4px;margin:2px 0;font-size:13px;">❌ ${escapeHtml(x.title || x.assignment_id)}：${escapeHtml(x.error || '发布失败')}</div>`);
          modal('📢 批量发布结果',
            (bad.length ? `<div style="font-weight:600;color:#dc2626;margin-bottom:6px;">${r.succeeded}/${r.total} 个作业发布成功，${bad.length} 个失败：</div>` : '') +
            okLines.join('') + badLines.join(''), null, { width: '520px' });
          return false;
        }
        toast(`已批量发布 ${r.succeeded} 个作业`);  // 全部成功 → 弹窗随 onConfirm 正常关闭
      } catch (e) {
        toast(e.message || '发布失败', 'error');
        return false;  // 保留弹窗供修改后重试
      }
    }, { okText: '发布' });
    const bpAll = document.getElementById('bp-class-all');
    if (bpAll) bpAll.onchange = () => {
      document.querySelectorAll('.bp-class-cb').forEach(cb => { cb.checked = bpAll.checked; });
    };
  };

  // 批量清除提交记录：勾选班级 × 作业标题，一次性清除对应提交与批改记录
  $('#clear-sub-assign').onclick = async () => {
    let allA = [];
    try {
      allA = await api('/admin/assignments');  // 全量轻量列表（缓存 60s），仅取 id/title
    } catch (e) { return toast(e.message || '加载作业列表失败', 'error'); }
    if (!allA.length) return toast('暂无作业，无需清除', 'warn');
    if (!(classes || []).length) return toast('暂无班级，无需清除', 'warn');
    const clsRows = classes.map(cl => `
      <label style="display:flex;align-items:center;gap:8px;padding:5px 10px;background:#f9fafb;border-radius:6px;margin:3px 0;cursor:pointer;font-size:13px;">
        <input type="checkbox" class="cs-class-cb" value="${cl.id}" style="width:15px;height:15px;accent-color:#ef4444;cursor:pointer;" />
        <span>${escapeHtml(cl.class_name)}</span>
        <span style="color:#9ca3af;font-size:12px;margin-left:auto;">${cl.student_count ?? 0} 人</span>
      </label>`).join('');
    const asgRows = allA.map(a => `
      <label style="display:flex;align-items:center;gap:8px;padding:5px 10px;background:#f9fafb;border-radius:6px;margin:3px 0;cursor:pointer;font-size:13px;">
        <input type="checkbox" class="cs-asg-cb" value="${a.id}" style="width:15px;height:15px;accent-color:#ef4444;cursor:pointer;" />
        <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml(a.title)}">${escapeHtml(a.title)}</span>
      </label>`).join('');
    const dialogHtml = `
      <div>
        <p style="color:#dc2626;font-size:13px;">⚠️ 将删除所选班级在所选作业下的<b>全部提交记录与批改成绩</b>，不可恢复。常用于作业重做 / 换班重置。</p>
        <div style="display:flex;gap:12px;flex-wrap:wrap;margin-top:8px;">
          <div style="flex:1;min-width:230px;">
            <div style="display:flex;justify-content:space-between;align-items:center;margin:2px 0 4px;">
              <strong style="font-size:13px;">🏫 班级</strong>
              <label style="font-size:12px;color:#6b7280;cursor:pointer;"><input type="checkbox" id="cs-class-all" /> 全选</label>
            </div>
            <div style="max-height:260px;overflow:auto;border:1px solid #e5e7eb;border-radius:8px;padding:6px;">${clsRows}</div>
          </div>
          <div style="flex:1;min-width:230px;">
            <div style="display:flex;justify-content:space-between;align-items:center;margin:2px 0 4px;">
              <strong style="font-size:13px;">📋 作业标题</strong>
              <label style="font-size:12px;color:#6b7280;cursor:pointer;"><input type="checkbox" id="cs-asg-all" /> 全选</label>
            </div>
            <div style="max-height:260px;overflow:auto;border:1px solid #e5e7eb;border-radius:8px;padding:6px;">${asgRows}</div>
          </div>
        </div>
      </div>`;
    modal('🧹 批量清除提交记录', dialogHtml, async () => {
      const cids = [...document.querySelectorAll('.cs-class-cb:checked')].map(cb => cb.value);
      const aids = [...document.querySelectorAll('.cs-asg-cb:checked')].map(cb => cb.value);
      if (!cids.length) { toast('请选择班级', 'warn'); return false; }
      if (!aids.length) { toast('请选择作业', 'warn'); return false; }
      // 二次确认（confirmDlg 内部 modal() 会先完整关闭当前选择弹窗）
      confirmDlg(`确定清除所选 ${cids.length} 个班级 × ${aids.length} 个作业的全部提交记录（含批改成绩）吗？此操作不可恢复。`, async () => {
        try {
          const r = await api('/admin/assignments/submissions/clear-batch', {
            method: 'POST',
            body: JSON.stringify({ class_ids: cids, assignment_ids: aids }),
          });
          toast(r.message || `已清除 ${r.deleted} 条提交记录`);
          loadPage(page);  // 刷新列表统计
        } catch (e) { toast(e.message || '清除失败', 'error'); }
      }, { okText: '确认清除' });
      return false;  // 已切换到确认弹窗，跳过旧 onConfirm 的 closeModal
    }, { danger: true, okText: '下一步' });
    const bindGroupAll = (allId, cls) => {
      const allCb = document.getElementById(allId);
      if (allCb) allCb.onchange = () => {
        document.querySelectorAll('.' + cls).forEach(cb => { cb.checked = allCb.checked; });
      };
    };
    bindGroupAll('cs-class-all', 'cs-class-cb');
    bindGroupAll('cs-asg-all', 'cs-asg-cb');
  };

  // 批量删除
  $('#batch-del-assign').onclick = () => {
    const ids = getChecked();
    if (!ids.length) return toast('请先勾选作业', 'warn');
    const dialogHtml = `
      <div>
        <p>确定要删除选中的 ${ids.length} 个作业吗？<br>将同时删除附件、提交记录和学生网盘中的对应文件夹，此操作不可恢复。</p>
        <label style="display:flex;align-items:center;gap:8px;margin-top:16px;padding:12px;background:#fef2f2;border-radius:8px;cursor:pointer;font-size:14px;">
          <input type="checkbox" id="del-teacher-ws-cb" style="width:16px;height:16px;accent-color:#ef4444;cursor:pointer;" />
          <span>同时清除我的网盘中相应作业文件夹及其内容</span>
        </label>
      </div>
    `;
    modal('批量删除作业', dialogHtml, async () => {
      const deleteTeacherWs = document.getElementById('del-teacher-ws-cb')?.checked || false;
      try {
        const r = await api('/admin/assignments/batch-delete', { method: 'POST', body: JSON.stringify({ assignment_ids: ids, delete_teacher_workspace: deleteTeacherWs }) });
        if (r.failures && r.failures.length) {
          toast(`已删除 ${r.deleted} 个，${r.failures.length} 个失败：` + r.failures.map(f => `${f.title||f.id}: ${f.error}`).join('；').slice(0, 120), 'error');
        } else {
          toast(`已删除 ${r.deleted} / ${r.total} 个作业`);
        }
        loadPage(page);
      } catch (e) { toast(e.message || '删除失败', 'error'); }
    }, { danger: true, okText: '确认删除' });
  };

  $('#new-assign').onclick = () => assignmentForm({}, classes);
  $('#assign-from-bank').onclick = () => assignmentFromBank(classes);
}

function assignmentForm(m, classes) {
  // 修复：表单内增删（填空项/附件/类型切换）会重建整个 modal，
  // 保存并恢复滚动位置，避免每次操作后跳到顶部
  // 修复：querySelector('.modal-body, .modal') 按文档顺序返回 .modal（祖先先出现），
  // 但 modal-sized 时 .modal 的 scrollTop 恒为 0（overflow:hidden，滚动在 .modal-body 上），
  // 导致保存的滚动位置恒为 0、恢复永远失败。两个容器都读，取较大的 scrollTop。
  const _afBodyEl = document.querySelector('#modal-root .modal-body');
  const _afModalEl = document.querySelector('#modal-root .modal');
  const _afSavedTop = Math.max(_afBodyEl ? _afBodyEl.scrollTop : 0, _afModalEl ? _afModalEl.scrollTop : 0);
  const isEdit = !!m.id;
  const assignmentType = m.assignment_type || 'programming';
  const fillBlankItems = m.fill_blank_items || [
    {key: 'blank_1', answer: '', score: 3, alt_answers: []},
    {key: 'blank_2', answer: '', score: 3, alt_answers: []},
    {key: 'blank_3', answer: '', score: 4, alt_answers: []},
  ];
  const classOpts = (classes||[]).map(c => `<label style="display:flex;align-items:center;gap:8px;font-size:14px;cursor:pointer;padding:8px 12px;border-radius:6px;transition:background 0.15s;" onmouseover="this.style.background='#f3f4f6'" onmouseout="this.style.background='transparent'"><input type="checkbox" class="a-class-cb" value="${c.id}" style="width:16px;height:16px;accent-color:#4f46e5;cursor:pointer;" ${(m.target_class_ids||[]).includes(c.id)?'checked':''} /> ${escapeHtml(c.class_name)}</label>`).join('');
  const attList = (m.attachments||[]).map(a => {
    const _isImg = /\.(png|jpe?g|gif|webp|bmp|svg)$/i.test(a.name || '');
    return `<div style="font-size:12px;margin:3px 0;display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
      <span>📎 ${escapeHtml(a.name)}</span>
      ${_isImg ? `<button class="btn btn-sm" type="button" data-ins-img="${escapeHtml(a.id)}" data-ins-name="${escapeHtml(a.name)}" style="font-size:10px;padding:1px 6px;background:#eff6ff;border:1px solid #bfdbfe;color:#2563eb;">插入题目</button>` : ''}
      <span style="color:#ef4444;cursor:pointer;" data-rm-att="${a.id}">✕</span>
    </div>`;
  }).join('');
  
  const fillBlankHtml = assignmentType === 'fill_blank' ? `
    <div class="form-group" id="fill-blank-section">
      <label style="font-weight:600;margin-bottom:8px;display:block;">填空题答案配置</label>
      <div id="fill-blank-items" style="border:1px solid #e5e7eb;border-radius:8px;padding:12px;background:#fafafa;">
        ${fillBlankItems.map((item, idx) => {
          const chineseNum = ['①', '②', '③', '④', '⑤', '⑥', '⑦', '⑧', '⑨', '⑩'][idx] || (idx+1);
          return `
            <div class="fb-item" data-idx="${idx}" style="display:flex;gap:8px;align-items:center;margin-bottom:8px;padding:8px;background:#fff;border-radius:6px;border:1px solid #e5e7eb;">
              <span style="font-weight:600;min-width:40px;">空${chineseNum}</span>
              <input class="fb-answer" placeholder="参考答案" value="${escapeHtml(item.answer||'')}" style="flex:1;padding:4px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;" />
              <input class="fb-score" type="number" min="1" max="100" value="${item.score||3}" style="width:60px;padding:4px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;text-align:center;" title="分值" />
              <input class="fb-alt" placeholder="备选答案(逗号分隔)" value="${escapeHtml((item.alt_answers||[]).join(','))}" style="flex:1;padding:4px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;" title="多个备选答案用逗号分隔" />
              <button class="btn btn-sm fb-del" data-idx="${idx}" style="color:#ef4444;padding:2px 6px;">✕</button>
            </div>
          `;
        }).join('')}
      </div>
      <button class="btn btn-sm" id="add-fill-blank" style="margin-top:8px;">+ 添加填空</button>
      <div style="font-size:11px;color:#6b7280;margin-top:4px;">备选答案：多个正确答案用逗号分隔，学生答案与任一答案匹配即算正确</div>
    </div>
    <div class="form-group" style="margin-top:14px;">
      <label style="font-weight:600;margin-bottom:8px;display:block;">模板文件（自动批改用）</label>
      <input id="a-fb-tf-name" placeholder="answer.py" value="${escapeHtml((m.template_files||[])[0]?.name||'')}" style="width:100%;padding:6px 10px;border:1px solid #d1d5db;border-radius:6px;font-size:13px;margin-bottom:6px;" />
      <textarea id="a-fb-tf-content" rows="6" placeholder="示例：&#10;total = ①&#10;price = ②" style="width:100%;padding:8px 10px;border:1px solid #d1d5db;border-radius:6px;font-size:13px;font-family:Consolas,monospace;line-height:1.5;resize:vertical;">${escapeHtml((m.template_files||[])[0]?.content||'')}</textarea>
      <div style="font-size:11px;color:#6b7280;margin-top:4px;">用 ① ② ③ 标记填空位置（与上方填空序号一一对应），发布后下发学生网盘；学生下载后替换标记并上传<b>同名文件</b>，系统按模板逐空自动判分，不再调用 AI。</div>
    </div>
  ` : '';
  
  const programmingHtml = assignmentType === 'programming' ? `
    <div style="display:flex;gap:12px;">
      <div class="form-group" style="flex:1;"><label>作业文件名</label><input id="a-tf-name" placeholder="answer.py" value="${escapeHtml((m.template_files||[]).map(f=>f.name).join(','))}" /></div>
      <div class="form-group" style="flex:1;"><label>作业文件内容</label><textarea id="a-tf-content" rows="2">${escapeHtml((m.template_files||[]).map(f=>f.content).join('\n'))}</textarea></div>
    </div>
    <div class="form-group"><label>标准范例/参考答案</label><textarea id="a-ref-sol" rows="4" placeholder="用于AI批改时的参考对比">${escapeHtml(m.reference_solution||'')}</textarea></div>
  ` : '';

  modal(isEdit ? '编辑作业' : '创建作业', `
    <div style="display:flex;gap:20px;">
      <div style="flex:1;min-width:0;">
        <div class="form-group"><label>标题</label><input id="a-title" value="${escapeHtml(m.title||'')}" /></div>
        <div class="form-group"><label>描述（支持 Markdown；题图请上传附件后点「插入题目」）</label><textarea id="a-desc" rows="6">${escapeHtml(m.description||'')}</textarea><div style="font-size:11px;color:#6b7280;margin-top:3px;">学生端「查看题目」会按 Markdown 渲染并显示图片；程序题、填空题都适用。</div></div>
        <div class="form-group">
          <label>作业类型</label>
          <select id="a-type" style="padding:8px;border:1px solid #d1d5db;border-radius:6px;font-size:14px;">
            <option value="programming" ${assignmentType==='programming'?'selected':''}>主观题</option>
            <option value="fill_blank" ${assignmentType==='fill_blank'?'selected':''}>填空题</option>
          </select>
        </div>
        <div style="display:flex;gap:12px;">
          <div class="form-group" style="flex:1;"><label>截止日期</label><input id="a-due" type="date" value="${m.due_date||''}" /></div>
          <div class="form-group" style="flex:1;"><label>满分（预设分值）</label><input id="a-max-score" type="number" min="1" max="1000" value="${assignmentType==='fill_blank' ? 100 : (m.max_score ?? 100)}" ${assignmentType==='fill_blank' ? 'disabled' : ''} style="font-size:16px;font-weight:600;${assignmentType==='fill_blank' ? 'opacity:.5;' : ''}" /><div style="font-size:11px;color:#6b7280;margin-top:2px;">${assignmentType==='fill_blank' ? '填空题满分由各空分值合计决定' : '约束人工/AI/批量批改的分数上限'}</div></div>
          <div class="form-group" style="flex:1;">
            <label>优秀分数线</label>
            <select id="a-exc-mode" style="width:100%;padding:6px;border:1px solid #d1d5db;border-radius:6px;font-size:12px;margin-bottom:4px;">
              <option value="percent" ${(m.excellent_threshold_mode||'percent')==='percent'?'selected':''}>百分制比例</option>
              <option value="score" ${(m.excellent_threshold_mode||'percent')==='score'?'selected':''}>指定分数</option>
            </select>
            <input id="a-excellent" type="number" min="0" max="1000" value="${m.excellent_threshold ?? 80}" style="font-size:16px;font-weight:600;" />
            <div style="font-size:11px;color:#6b7280;margin-top:2px;">百分制：得分 ≥ 满分×比例 视为优秀；指定分数：得分 ≥ 该分数 视为优秀</div>
          </div>
        </div>
        ${programmingHtml}
        ${fillBlankHtml}
      </div>
      <div style="width:220px;border-left:1px solid #e5e7eb;padding-left:16px;display:flex;flex-direction:column;gap:4px;">
        <div class="form-group" style="margin-bottom:0;">
          <label style="font-weight:600;margin-bottom:8px;display:block;">接收班级</label>
          <div style="max-height:260px;overflow-y:auto;border:1px solid #e5e7eb;border-radius:8px;padding:4px 0;background:#fafafa;">${classOpts||'<div style="padding:16px;text-align:center;color:#9ca3af;font-size:13px;">暂无班级</div>'}</div>
        </div>
        <div class="form-group" style="margin-bottom:0;">
          <label style="font-weight:600;margin-bottom:8px;display:block;">附件</label>
          <input type="file" id="a-att-input" style="display:none;" multiple />
          <button class="btn btn-sm" id="a-att-btn" style="width:100%;">📎 上传附件</button>
          <div id="a-att-list" style="margin-top:6px;max-height:120px;overflow-y:auto;">${attList}</div>
        </div>
      </div>
    </div>`, async () => {
      const cids = Array.from(document.querySelectorAll('.a-class-cb:checked')).map(cb => cb.value);
      const newType = document.getElementById('a-type').value;
      
      let fbItems = [];
      if (newType === 'fill_blank') {
        document.querySelectorAll('.fb-item').forEach(el => {
          const idx = el.dataset.idx;
          fbItems.push({
            key: 'blank_' + (parseInt(idx) + 1),
            answer: el.querySelector('.fb-answer').value.trim(),
            score: parseInt(el.querySelector('.fb-score').value) || 3,
            alt_answers: el.querySelector('.fb-alt').value.split(',').map(s => s.trim()).filter(s => s),
          });
        });
      }
      
      // 模板文件按题型取数：填空题用自动批改模板区，主观题用原模板区
      const templateFiles = newType === 'fill_blank'
        ? ($('#a-fb-tf-name')?.value.trim() ? [{ name: $('#a-fb-tf-name').value.trim(), content: $('#a-fb-tf-content')?.value || '' }] : [])
        : ($('#a-tf-name')?.value.trim() ? [{ name: $('#a-tf-name').value.trim(), content: $('#a-tf-content')?.value || '' }] : []);
      const body = {
        title: $('#a-title').value, description: $('#a-desc').value, due_date: $('#a-due').value,
        template_files: templateFiles,
        target_class_ids: cids, target_student_ids: m.target_student_ids || [],
        attachments: m.attachments || [],
        reference_solution: document.getElementById('a-ref-sol')?.value || '',
        excellent_threshold: parseFloat(document.getElementById('a-excellent')?.value) || 80,
        excellent_threshold_mode: document.getElementById('a-exc-mode')?.value || 'percent',
        assignment_type: newType,
        // 预设满分：填空题忽略（后端以各空分值合计为准）
        max_score: newType === 'fill_blank' ? null : (parseInt(document.getElementById('a-max-score')?.value) || 100),
        fill_blank_items: fbItems,
      };
      try {
        if (isEdit) await api(`/admin/assignments/${m.id}`, { method: 'PUT', body: JSON.stringify(body) });
        else await api('/admin/assignments', { method: 'POST', body: JSON.stringify(body) });
        toast('已保存'); loadAdminTab('assignments');
      } catch (e) { toast(e.message, 'error'); }
    }, { width: '75vw', height: '85vh' });
  // 恢复滚动位置（增删填空/附件/类型切换时保持原位）。
  // 两个滚动容器都设置（默认 modal 滚动容器是 .modal，modal-sized 是 .modal-body）。
  // token 机制：重建会注册多个恢复回调，旧回调延迟执行会覆盖用户最新滚动位置——
  // 只有最后一次调用的回调（token 最新）才允许恢复。
  const _afToken = (window.__afToken = (window.__afToken || 0) + 1);
  const _restoreAfScroll = () => {
    if (window.__afToken !== _afToken) return;  // 旧回调失效
    const _afModal = document.querySelector('#modal-root .modal');
    const _afBody = document.querySelector('#modal-root .modal-body');
    if (_afModal && _afSavedTop) _afModal.scrollTop = _afSavedTop;
    if (_afBody && _afSavedTop) _afBody.scrollTop = _afSavedTop;
  };
  requestAnimationFrame(_restoreAfScroll);
  setTimeout(_restoreAfScroll, 0);

  // 保存当前表单值到 m，防止重建时丢失用户输入
  const _saveFormToM = () => {
    m.title = $('#a-title').value;
    m.description = $('#a-desc').value;
    m.due_date = $('#a-due').value;
    m.reference_solution = document.getElementById('a-ref-sol')?.value || '';
    m.excellent_threshold = parseFloat(document.getElementById('a-excellent')?.value) || 80;
    m.excellent_threshold_mode = document.getElementById('a-exc-mode')?.value || 'percent';
    m.assignment_type = document.getElementById('a-type').value;
    const _msEl = document.getElementById('a-max-score');
    m.max_score = (m.assignment_type === 'fill_blank' || !_msEl) ? null : (parseInt(_msEl.value) || 100);
    // 模板文件按题型取数（填空题用自动批改模板区，主观题用原模板区）
    if (m.assignment_type === 'fill_blank') {
      const fbTfName = $('#a-fb-tf-name')?.value.trim();
      m.template_files = fbTfName ? [{ name: fbTfName, content: $('#a-fb-tf-content')?.value || '' }] : [];
    } else {
      const tfName = $('#a-tf-name')?.value.trim();
      m.template_files = tfName ? [{ name: tfName, content: $('#a-tf-content')?.value || '' }] : [];
    }
    m.target_class_ids = Array.from(document.querySelectorAll('.a-class-cb:checked')).map(cb => cb.value);

    // 保存填空题配置
    if (m.assignment_type === 'fill_blank') {
      m.fill_blank_items = [];
      document.querySelectorAll('.fb-item').forEach(el => {
        const idx = el.dataset.idx;
        m.fill_blank_items.push({
          key: 'blank_' + (parseInt(idx) + 1),
          answer: el.querySelector('.fb-answer').value.trim(),
          score: parseInt(el.querySelector('.fb-score').value) || 3,
          alt_answers: el.querySelector('.fb-alt').value.split(',').map(s => s.trim()).filter(s => s),
        });
      });
    }
  };

  // 作业类型切换
  document.getElementById('a-type').onchange = () => {
    _saveFormToM();
    assignmentForm(m, classes);
  };

  // 添加填空
  const addBtn = document.getElementById('add-fill-blank');
  if (addBtn) {
    addBtn.onclick = () => {
      _saveFormToM();
      if (!m.fill_blank_items) m.fill_blank_items = [];
      m.fill_blank_items.push({key: 'blank_' + (m.fill_blank_items.length + 1), answer: '', score: 3, alt_answers: []});
      assignmentForm(m, classes);
    };
  }

  // 删除填空
  document.querySelectorAll('.fb-del').forEach(btn => {
    btn.onclick = () => {
      _saveFormToM();
      const idx = parseInt(btn.dataset.idx);
      m.fill_blank_items.splice(idx, 1);
      // 重新编号
      m.fill_blank_items.forEach((item, i) => item.key = 'blank_' + (i + 1));
      assignmentForm(m, classes);
    };
  });

  $('#a-att-btn').onclick = () => $('#a-att-input').click();
  $('#a-att-input').onchange = async () => {
    const files = Array.from($('#a-att-input').files);
    if (!files.length) return;
    try {
      for (const file of files) {
        const fd = new FormData(); fd.append('file', file);
        const r = await fetch('/admin/assignments/upload-attachment', { method:'POST', body:fd, headers: State.token ? {Authorization:'Bearer '+State.token} : {} });
        if (!r.ok) throw new Error((await r.json()).detail||'upload failed');
        const att = await r.json();
        if (!m.attachments) m.attachments = [];
        m.attachments.push(att);
      }
      _saveFormToM();
      assignmentForm(m, classes);
    } catch(e) { toast(e.message, 'error'); }
  };
  // 删除附件按钮
  setTimeout(() => {
    document.querySelectorAll('[data-rm-att]').forEach(el => el.onclick = () => {
      const fid = el.dataset.rmAtt;
      m.attachments = (m.attachments||[]).filter(a => a.id !== fid);
      api('/admin/assignments/attachment/'+encodeURIComponent(fid), {method:'DELETE'}).catch(()=>{});
      _saveFormToM();
      assignmentForm(m, classes);
    });
    // V6.1：把图片附件以 Markdown 形式插入题目描述（主观题/填空题通用）
    document.querySelectorAll('[data-ins-img]').forEach(el => el.onclick = () => {
      const ta = $('#a-desc');
      if (!ta) return;
      const snippet = `\n![${el.dataset.insName || '题图'}](attachment:${encodeURIComponent(el.dataset.insImg)})\n`;
      const start = ta.selectionStart ?? ta.value.length;
      const end = ta.selectionEnd ?? start;
      ta.value = ta.value.slice(0, start) + snippet + ta.value.slice(end);
      ta.focus();
      ta.selectionStart = ta.selectionEnd = start + snippet.length;
      toast('已插入题图，可继续编辑描述');
    });
  }, 100);
}

// ============= 提示词构建器 =============
async function promptBuilderModal(assignment, submission) {
  const url = submission
    ? `/admin/assignments/${assignment.id}/prompt-preview/${submission.id}`
    : `/admin/assignments/${assignment.id}/prompt-preview`;

  const root = document.getElementById('modal-root');
  // 修复（P2）：覆盖 #modal-root 前先走 _closeModalRoot 关闭旧弹窗——原实现
  // 直接 innerHTML 覆盖，遗留的 keydown/遮罩监听器与 onClose 回调不被清理
  _closeModalRoot();
  root.innerHTML = `<div class="modal-mask"><div class="modal" style="max-width:500px;"><h3>🔧 提示词构建</h3><p style="text-align:center;padding:40px;">加载提示词组件…</p></div></div>`;

  let data, models;
  try {
    data = await api(url, { method: 'POST' });
    models = await api('/admin/models?model_type=chat');
  } catch (e) { toast(e.message, 'error'); root.innerHTML = ''; return null; }

  const items = data.items;
  let dimCounter = (items.find(it => it.key === 'rubric')?.dimensions?.length) || 5;
  let selectedModelId = '';

  return new Promise((resolve) => {
    // 终审修复（P2-3）：Esc / 遮罩点击关闭——原实现手动渲染到 #modal-root，
    // 无键盘/遮罩关闭，且取消/开始路径直接 innerHTML 清空、不清理监听。
    // 按 modal()（138 行）的关闭模式实现：Esc + 遮罩点击关闭 + 关闭时清理
    // 监听。编辑子弹窗（_editTextModal/_editDimModal）打开期间主视图被替换
    //（无 #pb-cancel），此时按 Esc/点遮罩不关闭父弹窗并自清理，避免误关；
    // render() 每次重建视图后重新挂绑（先移除后添加，同一时刻只有一对监听）。
    let pbClosed = false;
    const closePb = (result) => {
      if (pbClosed) return;
      pbClosed = true;
      pbCleanup();
      root.innerHTML = '';
      resolve(result);
    };
    const pbOnKey = (e) => {
      if (e.key !== 'Escape') return;
      if (!root.querySelector('#pb-cancel')) { pbCleanup(); return; }
      closePb(null);
    };
    const pbOnMask = (e) => {
      if (!e.target || !e.target.classList.contains('modal-mask')) return;
      if (!root.querySelector('#pb-cancel')) { pbCleanup(); return; }
      closePb(null);
    };
    const pbCleanup = () => {
      document.removeEventListener('keydown', pbOnKey);
      root.removeEventListener('click', pbOnMask);
    };
    const bindPbClose = () => {
      pbCleanup();
      document.addEventListener('keydown', pbOnKey);
      root.addEventListener('click', pbOnMask);
    };
    // 加载占位阶段即可 Esc/遮罩关闭
    bindPbClose();

    function render() {
      // 修复：添加/删除评分维度、填空项时整块重渲染会重置 .modal-body 的滚动位置，
      // 用户每次点击都要重新滚动定位。此处保存并恢复滚动位置。
      const _pbBody = root.querySelector('.modal-body');
      const _pbSavedScroll = _pbBody ? _pbBody.scrollTop : 0;
      let html = '';
      items.forEach((item, idx) => {
        const checked = item.checked ? 'checked' : '';
        html += `<div style="margin-bottom:10px;padding:10px;background:#f9fafb;border-radius:6px;border:1px solid #e5e7eb;">
          <div style="display:flex;align-items:center;gap:8px;">
            <input type="checkbox" class="pb-check" data-idx="${idx}" ${checked} style="width:16px;height:16px;flex-shrink:0;" />
            <strong style="flex:1;">${escapeHtml(item.label)}</strong>
            ${item.editable ? `<button class="btn btn-sm btn-secondary pb-edit" data-idx="${idx}" style="font-size:11px;">✏️ 编辑</button>` : ''}
          </div>`;

        if (item.key === 'rubric') {
          const dims = item.dimensions || [];
          html += `<div style="margin-top:6px;font-size:12px;color:#6b7280;" class="pb-dim-list" data-idx="${idx}">
            ${dims.map((d, di) => `
              <div style="display:flex;align-items:center;gap:4px;margin:2px 0;padding:3px 6px;background:#fff;border-radius:3px;">
                <span style="flex:1;"><b>${escapeHtml(d.name)}</b> (${d.max_score}分)</span>
                <span style="font-size:11px;color:#9ca3af;">${escapeHtml((d.description||'').slice(0,24))}</span>
                <button class="btn btn-sm pb-dim-edit" data-idx="${idx}" data-dim="${di}" style="font-size:10px;padding:1px 4px;">✏️</button>
                <button class="btn btn-sm pb-dim-del" data-idx="${idx}" data-dim="${di}" style="font-size:10px;padding:1px 4px;color:#ef4444;">✕</button>
              </div>`).join('')}
          </div>
          <button class="btn btn-sm pb-dim-add" data-idx="${idx}" style="font-size:11px;margin-top:4px;">+ 添加维度</button>`;
        } else if (item.key === 'comment_guidance') {
          html += `<div style="margin-top:6px;${item.checked?'':'display:none;'}" class="pb-cg-wrap">
            <textarea class="pb-cg-text" data-idx="${idx}" placeholder="${escapeHtml(item.placeholder||'')}" style="width:100%;height:60px;font-size:12px;border:1px solid #d1d5db;border-radius:4px;padding:4px;">${escapeHtml(item.content||'')}</textarea>
          </div>`;
        } else if (item.key === 'scoring_principles') {
          html += `<div style="margin-top:6px;${item.checked?'':'display:none;'}" class="pb-sp-wrap">
            <textarea class="pb-sp-text" data-idx="${idx}" style="width:100%;height:100px;font-size:12px;border:1px solid #d1d5db;border-radius:4px;padding:6px;line-height:1.5;">${escapeHtml(item.content||'')}</textarea>
            <div style="font-size:11px;color:#9ca3af;margin-top:2px;">修改后将替换内置评分原则，清空则不添加此项</div>
          </div>`;
        } else if (item.key === 'fill_blank_config') {
          const fbItems = item.fill_blank_items || [];
          const totalScore = item.total_score || fbItems.reduce((sum, it) => sum + (it.score||0), 0);
          html += `<div style="margin-top:6px;${item.checked?'':'display:none;'}" class="pb-fb-wrap">
            <div style="font-size:12px;color:#6b7280;margin-bottom:6px;">满分：${totalScore}分</div>
            <div class="pb-fb-items" data-idx="${idx}">
              ${fbItems.map((fb, fi) => {
                const chineseNum = ['①', '②', '③', '④', '⑤', '⑥', '⑦', '⑧', '⑨', '⑩'][fi] || (fi+1);
                return `
                  <div class="pb-fb-item" data-fi="${fi}" style="display:flex;gap:6px;align-items:center;margin:4px 0;padding:6px 8px;background:#fff;border-radius:4px;border:1px solid #e5e7eb;">
                    <span style="font-weight:600;min-width:36px;">空${chineseNum}</span>
                    <input class="pb-fb-answer" placeholder="参考答案" value="${escapeHtml(fb.answer||'')}" style="flex:1;padding:3px 6px;border:1px solid #d1d5db;border-radius:3px;font-size:12px;" />
                    <input class="pb-fb-score" type="number" min="1" max="100" value="${fb.score||3}" style="width:50px;padding:3px 6px;border:1px solid #d1d5db;border-radius:3px;font-size:12px;text-align:center;" title="分值" />
                    <input class="pb-fb-alt" placeholder="备选答案" value="${escapeHtml((fb.alt_answers||[]).join(','))}" style="flex:1;padding:3px 6px;border:1px solid #d1d5db;border-radius:3px;font-size:12px;" title="逗号分隔" />
                    <button class="btn btn-sm pb-fb-del" data-fi="${fi}" style="font-size:10px;padding:1px 4px;color:#ef4444;">✕</button>
                  </div>
                `;
              }).join('')}
            </div>
            <button class="btn btn-sm pb-fb-add" data-idx="${idx}" style="font-size:11px;margin-top:4px;">+ 添加填空</button>
          </div>`;
        } else if (item.key === 'fill_blank_rules') {
          html += `<div style="margin-top:6px;${item.checked?'':'display:none;'}" class="pb-fr-wrap">
            <textarea class="pb-fr-text" data-idx="${idx}" style="width:100%;height:120px;font-size:12px;border:1px solid #d1d5db;border-radius:4px;padding:6px;line-height:1.5;">${escapeHtml(item.content||'')}</textarea>
            <div style="font-size:11px;color:#9ca3af;margin-top:2px;">修改后将替换内置评分规则，清空则不添加此项</div>
          </div>`;
        } else {
          const preview = (item.content||'').slice(0, 80);
          html += `<div style="margin-top:4px;font-size:12px;color:#9ca3af;">${escapeHtml(preview)}${(item.content||'').length>80 ? '…' : ''}</div>`;
        }
        html += `</div>`;
      });

      root.innerHTML = `
        <div class="modal-mask">
          <div class="modal" style="max-width:720px;max-height:90vh;display:flex;flex-direction:column;overflow:hidden;">
            <h3 style="flex-shrink:0;">🔧 提示词构建 — ${escapeHtml(data.student_name || assignment.title || '批量评分')}</h3>
            <div class="modal-body" style="flex:1;overflow:auto;min-height:0;padding:8px 16px;">
              <div style="margin-bottom:12px;padding:10px;background:#eff6ff;border-radius:6px;border:1px solid #bfdbfe;">
                <label style="font-size:13px;font-weight:600;color:#1e40af;">🤖 选择模型</label>
                <select id="pb-model" style="width:100%;margin-top:4px;padding:6px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;">
                  <option value="">使用系统默认模型</option>
                  ${(models||[]).filter(m=>m.is_active).map(m=>`<option value="${escapeHtml(m.model_id)}">${escapeHtml(m.model_name||m.model_id)} ${m.provider?`(${escapeHtml(m.provider)})`:''}</option>`).join('')}
                </select>
              </div>
              ${html}
            </div>
            <div class="actions" style="flex-shrink:0;">
              <button class="btn btn-secondary" id="pb-cancel">取消</button>
              <button class="btn btn-primary" id="pb-start">🤖 开始评分</button>
            </div>
          </div>
        </div>`;
      // 恢复滚动位置（重渲染后；.modal 与 .modal-body 都设置；rAF + setTimeout 双触发）
      // token 机制防旧回调覆盖
      const _pbToken = (window.__pbToken = (window.__pbToken || 0) + 1);
      const _restorePbScroll = () => {
        if (window.__pbToken !== _pbToken) return;
        const _pbNewBody = root.querySelector('.modal-body');
        const _pbNewModal = root.querySelector('.modal');
        if (_pbNewBody && _pbSavedScroll) _pbNewBody.scrollTop = _pbSavedScroll;
        if (_pbNewModal && _pbSavedScroll) _pbNewModal.scrollTop = _pbSavedScroll;
      };
      requestAnimationFrame(_restorePbScroll);
      setTimeout(_restorePbScroll, 0);

      // Checkbox toggle
      root.querySelectorAll('.pb-check').forEach(cb => {
        cb.onchange = () => {
          items[+cb.dataset.idx].checked = cb.checked;
          const item = items[+cb.dataset.idx];
          if (item.key === 'comment_guidance') {
            const wrap = root.querySelector(`.pb-cg-wrap`);
            if (wrap) wrap.style.display = cb.checked ? '' : 'none';
          }
          if (item.key === 'scoring_principles') {
            const wrap = root.querySelector(`.pb-sp-wrap`);
            if (wrap) wrap.style.display = cb.checked ? '' : 'none';
          }
          if (item.key === 'fill_blank_config') {
            const wrap = root.querySelector(`.pb-fb-wrap`);
            if (wrap) wrap.style.display = cb.checked ? '' : 'none';
          }
          if (item.key === 'fill_blank_rules') {
            const wrap = root.querySelector(`.pb-fr-wrap`);
            if (wrap) wrap.style.display = cb.checked ? '' : 'none';
          }
        };
      });

      // Edit content
      root.querySelectorAll('.pb-edit').forEach(btn => {
        btn.onclick = () => {
          const item = items[+btn.dataset.idx];
          // 修复：取消编辑时传 render 作 onCancel，回到构建器视图，保留已填内容
          _editTextModal(item.label, item.content || '', (v) => { item.content = v; render(); }, render);
        };
      });

      // Sync scoring_principles textarea to item.content in real-time
      root.querySelectorAll('.pb-sp-text').forEach(ta => {
        ta.oninput = () => { items[+ta.dataset.idx].content = ta.value; };
      });

      // Sync fill_blank_rules textarea to item.content in real-time
      root.querySelectorAll('.pb-fr-text').forEach(ta => {
        ta.oninput = () => { items[+ta.dataset.idx].content = ta.value; };
      });

      // Delete fill blank item
      root.querySelectorAll('.pb-fb-del').forEach(btn => {
        btn.onclick = () => {
          const item = items.find(it => it.key === 'fill_blank_config');
          if (item && item.fill_blank_items) {
            item.fill_blank_items.splice(+btn.dataset.fi, 1);
            render();
          }
        };
      });

      // Add fill blank item
      root.querySelectorAll('.pb-fb-add').forEach(btn => {
        btn.onclick = () => {
          const item = items.find(it => it.key === 'fill_blank_config');
          if (item) {
            if (!item.fill_blank_items) item.fill_blank_items = [];
            item.fill_blank_items.push({key: 'blank_' + (item.fill_blank_items.length + 1), answer: '', score: 3, alt_answers: []});
            render();
          }
        };
      });

      // Edit dimension
      root.querySelectorAll('.pb-dim-edit').forEach(btn => {
        btn.onclick = () => {
          const dim = items[+btn.dataset.idx].dimensions[+btn.dataset.dim];
          // 修复：取消编辑维度时传 render 作 onCancel，回到构建器视图
          _editDimModal(dim, (v) => { items[+btn.dataset.idx].dimensions[+btn.dataset.dim] = v; render(); }, render);
        };
      });

      // Delete dimension
      root.querySelectorAll('.pb-dim-del').forEach(btn => {
        btn.onclick = () => {
          items[+btn.dataset.idx].dimensions.splice(+btn.dataset.dim, 1);
          render();
        };
      });

      // Add dimension
      root.querySelectorAll('.pb-dim-add').forEach(btn => {
        btn.onclick = () => {
          dimCounter++;
          items[+btn.dataset.idx].dimensions.push({ name: '新维度', max_score: 10, key: 'dim_' + dimCounter, description: '' });
          render();
        };
      });

      // Cancel（走统一关闭入口：清理 Esc/遮罩监听后再 resolve）
      document.getElementById('pb-cancel').onclick = () => closePb(null);

      // Start grading
      document.getElementById('pb-start').onclick = () => {
        // Collect comment_guidance text
        root.querySelectorAll('.pb-cg-text').forEach(ta => { items[+ta.dataset.idx].content = ta.value; });
        // Collect scoring_principles text
        root.querySelectorAll('.pb-sp-text').forEach(ta => { items[+ta.dataset.idx].content = ta.value; });
        // Collect fill_blank_rules text
        root.querySelectorAll('.pb-fr-text').forEach(ta => { items[+ta.dataset.idx].content = ta.value; });
        
        // Collect fill_blank_config items
        root.querySelectorAll('.pb-fb-items').forEach(container => {
          const idx = container.dataset.idx;
          const item = items[+idx];
          if (item && item.key === 'fill_blank_config') {
            const fbItems = [];
            container.querySelectorAll('.pb-fb-item').forEach(el => {
              fbItems.push({
                key: 'blank_' + (fbItems.length + 1),
                answer: el.querySelector('.pb-fb-answer').value.trim(),
                score: parseInt(el.querySelector('.pb-fb-score').value) || 3,
                alt_answers: el.querySelector('.pb-fb-alt').value.split(',').map(s => s.trim()).filter(s => s),
              });
            });
            item.fill_blank_items = fbItems;
            item.total_score = fbItems.reduce((sum, it) => sum + (it.score||0), 0);
          }
        });

        if (!items.find(it => it.checked && it.key === 'student_code')) {
          toast('请至少勾选「学生作业」', 'warn'); return;
        }

        const modelSelect = document.getElementById('pb-model');
        const modelId = modelSelect ? modelSelect.value : '';

        // 走统一关闭入口：清理 Esc/遮罩监听后再携带配置 resolve
        closePb({ items: items.map(it => {
          const out = { key: it.key, checked: it.checked, content: it.content || '' };
          if (it.key === 'rubric') out.dimensions = it.dimensions || [];
          if (it.key === 'fill_blank_config') {
            out.fill_blank_items = it.fill_blank_items || [];
            out.total_score = it.total_score || 0;
          }
          return out;
        }), model_id: modelId });
      };
      // 视图重建后重新挂绑 Esc/遮罩关闭（先移除后添加，保证只有一对监听）
      bindPbClose();
    }

    render();
  });
}

// 修复：编辑弹窗取消时不再清空整个 #modal-root（会连提示词构建器父弹窗一并销毁，
// 已填写的评分原则/勾选项全部丢失）。改为仅关闭编辑层，并通过 onCancel 恢复构建器视图（render）。
function _editTextModal(title, content, onSave, onCancel) {
  const root = document.getElementById('modal-root');
  // 修复（P2）：入口统一先清理旧弹窗（幂等——编辑层为覆盖式渲染，取消时由
  // onCancel → render() 从闭包状态重建父弹窗，不受清理影响）
  _closeModalRoot();
  root.innerHTML = `
    <div class="modal-mask">
      <div class="modal" style="max-width:680px;max-height:80vh;display:flex;flex-direction:column;overflow:hidden;">
        <h3 style="flex-shrink:0;">✏️ 编辑：${escapeHtml(title)}</h3>
        <div class="modal-body" style="flex:1;overflow:auto;min-height:0;padding:8px 16px;">
          <textarea id="et-text" style="width:100%;height:300px;font-size:13px;border:1px solid #d1d5db;border-radius:4px;padding:8px;font-family:monospace;resize:vertical;">${escapeHtml(content)}</textarea>
        </div>
        <div class="actions" style="flex-shrink:0;">
          <button class="btn btn-secondary" id="et-cancel">取消</button>
          <button class="btn btn-primary" id="et-save">保存</button>
        </div>
      </div>
    </div>`;
  document.getElementById('et-cancel').onclick = () => {
    root.innerHTML = '';
    onCancel && onCancel();  // 恢复父弹窗（构建器 render），不清空整个 modal-root 之外的状态
  };
  document.getElementById('et-save').onclick = () => {
    const val = document.getElementById('et-text').value;
    root.innerHTML = '';
    onSave(val);
  };
}

function _editDimModal(dim, onSave, onCancel) {
  const root = document.getElementById('modal-root');
  // 修复（P2）：入口统一先清理旧弹窗（幂等——取消时由 onCancel → render() 重建父弹窗）
  _closeModalRoot();
  root.innerHTML = `
    <div class="modal-mask">
      <div class="modal" style="max-width:480px;">
        <h3>✏️ 编辑评分维度</h3>
        <div class="modal-body">
          <div class="form-group"><label>名称</label><input id="ed-name" value="${escapeHtml(dim.name||'')}" /></div>
          <div class="form-group"><label>满分</label><input id="ed-max" type="number" value="${dim.max_score||10}" /></div>
          <div class="form-group"><label>Key（JSON字段名）</label><input id="ed-key" value="${escapeHtml(dim.key||'')}" /></div>
          <div class="form-group"><label>描述</label><input id="ed-desc" value="${escapeHtml(dim.description||'')}" /></div>
        </div>
        <div class="actions">
          <button class="btn btn-secondary" id="ed-cancel">取消</button>
          <button class="btn btn-primary" id="ed-save">保存</button>
        </div>
      </div>
    </div>`;
  document.getElementById('ed-cancel').onclick = () => {
    root.innerHTML = '';
    onCancel && onCancel();  // 恢复父弹窗（构建器 render），避免评分维度编辑前已填内容丢失
  };
  document.getElementById('ed-save').onclick = () => {
    const updated = {
      name: document.getElementById('ed-name').value || dim.name,
      max_score: +document.getElementById('ed-max').value || 10,
      key: document.getElementById('ed-key').value || dim.key,
      description: document.getElementById('ed-desc').value || '',
    };
    root.innerHTML = '';
    onSave(updated);
  };
}

// 优秀分数线输入（百分制比例 / 指定分数 双模式），供导出弹窗复用
function excellentThresholdInputHtml(a) {
  const mode = a.excellent_threshold_mode || 'percent';
  const val = a.excellent_threshold ?? 80;
  return `<div class="form-group"><label>优秀分数线</label>
    <select id="exc-mode" style="width:100%;padding:6px;border:1px solid #d1d5db;border-radius:6px;font-size:12px;margin-bottom:4px;">
      <option value="percent" ${mode==='percent'?'selected':''}>百分制比例</option>
      <option value="score" ${mode==='score'?'selected':''}>指定分数</option>
    </select>
    <input id="exc-threshold" type="number" min="0" max="1000" value="${val}" style="width:100%;padding:8px;border:1px solid #d1d5db;border-radius:6px;font-size:14px;" />
    <div style="font-size:11px;color:#6b7280;margin-top:2px;">百分制：得分 ≥ 满分×比例 视为优秀；指定分数：得分 ≥ 该分数 视为优秀（仅影响本次导出，不修改作业设置）</div>
  </div>`;
}

// 读取导出弹窗的阈值输入 → URL 查询片段（prefix 为 '?' 或 '&'）；未输入合法值返回 ''
function excellentThresholdQuery(a, prefix) {
  const mode = document.getElementById('exc-mode')?.value;
  const v = parseFloat(document.getElementById('exc-threshold')?.value);
  if (!(v >= 0)) return '';
  if (mode === 'score') {
    if (v > (a.max_score || 100)) return '';
    return `${prefix}threshold_score=${v}`;
  }
  if (v > 100) return '';
  return `${prefix}threshold=${v}`;
}

// 修复（P2）：loadSubs 班级筛选并发请求的递增序号——快速切换下拉时丢弃过期响应
//（参照 tabWorkspace 的 wsSeq 模式）
let subsSeq = 0;
// 修复（P2）：批量评分进度弹窗关闭时保留的 task_id——弹窗关闭后后台轮询继续运行，
// 终态分支凭此识别任务归属并补发结果 toast
let _batchTaskId = null;

async function assignmentDetail(a, classes) {
  const c = $('#admin-content');
  const attHtml = (a.attachments||[]).map(att => {
    return `<span style="font-size:12px;margin-right:8px;cursor:pointer;color:#3b82f6;" class="att-preview" data-att-id="${escapeHtml(att.id)}" data-att-name="${escapeHtml(att.name)}">📎 ${escapeHtml(att.name)}</span>`;
  }).join('');
  c.innerHTML = `<div class="card">
    <div class="toolbar"><h2>📋 ${escapeHtml(a.title)}</h2><div style="flex:1;"></div>
      <button class="btn" id="export-excellent">📦 打包优秀作业</button>
      <button class="btn" id="export-gradings">📥 导出评分结果</button>
      <button class="btn" id="batch-ai-grade" style="background:#dbeafe;color:#2563eb;">${a.assignment_type === 'fill_blank' ? '⚙ 批量自动批改' : '🤖 批量AI评分'}</button>
      <button class="btn" id="back-assign">← 返回</button>
      ${a.status === 'draft' ? '<button class="btn btn-primary" id="pub-assign" style="font-size:14px;padding:6px 16px;">📢 发布作业</button>' : ''}
      <button class="btn btn-secondary" id="edit-assign">✏️ 编辑</button>
    </div>
    <p id="assign-desc" style="white-space:pre-wrap;">${escapeHtml(a.description||'')}</p>
    <p style="color:#6b7280;font-size:12px;">满分：${a.max_score ?? 100} 分 | 截止：${escapeHtml(a.due_date||'-')} | 优秀标准：${a.excellent_threshold_mode === 'score' ? '≥ ' + (a.excellent_threshold ?? 0) + ' 分' : '≥ ' + (a.excellent_threshold ?? 80) + '%'} | 状态：${a.status} ${attHtml ? '| 附件：'+attHtml : ''}</p>
  </div>
  <div class="card" style="margin-top:12px;">
    <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px;">
      <h3 style="margin:0;">📤 提交记录</h3>
      <select id="sub-class-filter" style="font-size:12px;"><option value="">全部班级</option>${(classes||[]).map(c=>`<option value="${c.id}">${escapeHtml(c.class_name)}</option>`).join('')}</select>
    </div>
    <div id="sub-list">加载中…</div>
  </div>`;

  // V6.1：题目描述按 Markdown 渲染，并把 attachment:<fid> 替换为短效图片 URL
  (async () => {
    const el = $('#assign-desc');
    if (!el) return;
    let desc = a.description || '';
    const imgAtts = (a.attachments || []).filter(att => /\.(png|jpe?g|gif|webp|bmp|svg)$/i.test(att.name || ''));
    if (imgAtts.length && desc.includes('attachment:')) {
      const map = {};
      for (const att of imgAtts) {
        try {
          const r = await api(`/admin/assignments/attachment/${encodeURIComponent(att.id)}/public-url`);
          if (r && r.url) map[att.id] = r.url;
        } catch (e) { /* 单个图片签名失败不影响其余内容 */ }
      }
      desc = desc.replace(/attachment:(?:\/\/)?([A-Za-z0-9%._~-]+)/g,
        (mm, enc) => { try { return map[decodeURIComponent(enc)] || mm; } catch { return map[enc] || mm; } });
    }
    if ($('#assign-desc')) $('#assign-desc').innerHTML = renderMarkdown(desc) || '<span style="color:#9ca3af;">（无描述）</span>';
  })();

  $('#back-assign').onclick = () => loadAdminTab('assignments');
  $('#edit-assign').onclick = () => assignmentForm(a, classes);
  $('#export-excellent').onclick = () => {
    // 支持人工指定优秀分数线（百分制比例或指定分数，默认作业配置）
    modal('📦 打包优秀作业', excellentThresholdInputHtml(a) + '<p style="font-size:12px;color:#6b7280;">按 ≥ 此分数线筛选优秀作业；教师手动勾选「⭐ 优秀」的提交始终包含。留空或恢复默认可清除修改。</p>', () => {
      const q = excellentThresholdQuery(a, '?');
      downloadFile('/admin/assignments/' + a.id + '/export-excellent' + q, `优秀作业_${a.title}.zip`);
    }, { okText: '打包下载' });
  };
  $('#export-gradings').onclick = () => {
    const storedClasses = assignmentDetail._classes || [];
    // 填空题：批改类型为"自动批改"（规则化判分）；主观题维持 AI批改
    const isFillBlank = a.assignment_type === 'fill_blank';
    const typeOpts = isFillBlank
      ? '<option value="">全部类型</option><option value="manual">人工批改</option><option value="auto">自动批改</option><option value="dual">双评批改</option>'
      : '<option value="">全部类型</option><option value="manual">人工批改</option><option value="ai">AI批改</option><option value="dual">双评批改</option>';
    const exportHint = isFillBlank ? '导出 Excel 包含学号、姓名、分数、逐空明细（学生答案/对错/得分）、批改类型等字段' : '导出 Excel 包含学号、姓名、分数、AI评分、批改类型等字段';
    modal('📥 导出评分结果', '<div class="form-group"><label>批改类型</label><select id="eg-type" style="width:100%;padding:8px;">' + typeOpts + '</select></div><div class="form-group"><label>班级（可选）</label><select id="eg-class" style="width:100%;padding:8px;"><option value="">全部班级</option>' + storedClasses.map(c => '<option value="' + c.id + '">' + escapeHtml(c.class_name) + '</option>').join('') + '</select></div>' + excellentThresholdInputHtml(a) + '<p style="font-size:12px;color:#6b7280;">' + exportHint + '</p>',
      async () => {
        const gtype = document.getElementById('eg-type').value;
        const ecid = document.getElementById('eg-class').value;
        const params = new URLSearchParams();
        if (gtype) params.set('grading_type', gtype);
        if (ecid) params.set('class_id', ecid);
        const tq = excellentThresholdQuery(a, '');
        if (tq) {
          const [k, v] = tq.split('=');
          params.set(k, v);
        }
        downloadFile('/admin/assignments/' + a.id + '/export-gradings?' + params.toString(), '评分结果_' + a.title + '.xlsx');
      }, { okText: '导出', hideCancel: false });
  };
  $('#batch-ai-grade').onclick = async () => {
    // 填空题：规则化自动批改，无需提示词构建与模型选择；主观题走原 AI 流程
    const isFillBlank = a.assignment_type === 'fill_blank';
    const batchBtnLabel = isFillBlank ? '⚙ 批量自动批改' : '🤖 批量AI评分';
    let models = [];
    let config = null;
    let modelName = '系统默认模型';
    let promptItems = [];
    if (!isFillBlank) {
      try { models = await api('/admin/models?model_type=chat'); } catch {}
      config = await promptBuilderModal(a, null);
      if (!config) return;
      modelName = (models||[]).find(m=>m.model_id===config?.model_id)?.model_name || '系统默认模型';
      promptItems = config?.items || config || [];
    }
    const enabledItems = promptItems.filter(it=>it.checked);
    const classOpts = (classes||[]).map(c =>
      `<label class="class-chip${classes.length<=6?' class-chip-wide':''}" data-id="${c.id}">
        <input type="checkbox" class="batch-class-cb" value="${c.id}" checked />
        <span>${escapeHtml(c.class_name)}</span>
      </label>`).join('');

    const root = document.getElementById('modal-root');
    root.innerHTML = `
      <div class="modal-mask" id="batch-grade-mask">
        <div class="batch-modal" id="batch-grade-panel">
          <div class="batch-modal-header">
            <div class="batch-modal-title">
              <span class="batch-modal-icon">${isFillBlank ? '⚙' : '🤖'}</span>
              <div>
                <div class="batch-modal-title-text">${isFillBlank ? '批量自动批改' : '批量 AI 评分'}</div>
                <div class="batch-modal-title-sub">${escapeHtml(a.title)}</div>
              </div>
            </div>
            <button class="batch-modal-close" id="batch-grade-close">✕</button>
          </div>

          <div class="batch-modal-body">
            <div class="batch-info-bar">
              ${isFillBlank ? `
              <div class="batch-info-item">
                <span class="batch-info-icon">⚙</span>
                <div>
                  <div class="batch-info-label">批改方式</div>
                  <div class="batch-info-value">规则化自动批改</div>
                </div>
              </div>
              <div class="batch-info-item">
                <span class="batch-info-icon">📋</span>
                <div>
                  <div class="batch-info-label">判分方式</div>
                  <div class="batch-info-value">逐空判分，无需模型</div>
                </div>
              </div>` : `
              <div class="batch-info-item">
                <span class="batch-info-icon">📋</span>
                <div>
                  <div class="batch-info-label">提示词项目</div>
                  <div class="batch-info-value">${enabledItems.length} 项已启用</div>
                </div>
              </div>
              <div class="batch-info-item">
                <span class="batch-info-icon">🤖</span>
                <div>
                  <div class="batch-info-label">评分模型</div>
                  <div class="batch-info-value">${escapeHtml(modelName)}</div>
                </div>
              </div>`}
            </div>

            <div class="batch-section">
              <div class="batch-section-title">
                <span>🏫 选择班级</span>
                <label class="batch-check-all">
                  <input type="checkbox" id="batch-class-all" checked />
                  <span>全选</span>
                </label>
              </div>
              <div class="batch-class-grid" id="batch-class-grid">
                ${classOpts}
                ${classes.length === 0 ? '<div style="color:#9ca3af;font-size:13px;padding:8px 0;">暂无可选班级</div>' : ''}
              </div>
            </div>

            <div class="batch-section">
              <div class="batch-section-title">⚙️ 评分选项</div>
              <div class="batch-toggle-row">
                <div class="batch-toggle-info">
                  <span class="batch-toggle-label">覆盖已有评分</span>
                  <span class="batch-toggle-desc">对已人工或 AI 批改的提交重新评分</span>
                </div>
                <label class="batch-toggle" for="batch-overwrite">
                  <input type="checkbox" id="batch-overwrite" />
                  <span class="batch-toggle-slider"></span>
                </label>
              </div>
            </div>

            <div class="batch-hint">
              💡 评分在后台执行，可关闭此窗口继续其他操作
            </div>
          </div>

          <div class="batch-modal-footer">
            <button class="btn btn-secondary" id="batch-cancel-btn">取消</button>
            <button class="btn btn-primary" id="batch-start-btn">🚀 开始评分</button>
          </div>
        </div>
      </div>`;

    const mask = document.getElementById('batch-grade-mask');
    const closeBtn = document.getElementById('batch-grade-close');
    const cancelBtn = document.getElementById('batch-cancel-btn');
    const startBtn = document.getElementById('batch-start-btn');

    // 终审修复（P2-2）：统一走 _closeModalRoot 关闭——直接清空 #modal-root 会
    // 绕过 Esc/遮罩监听器移除、onClose 清理与媒体回收（含覆盖前残留的旧监听器）
    const closeModal = () => _closeModalRoot();

    mask.onclick = (e) => { if (e.target === mask) closeModal(); };
    closeBtn.onclick = closeModal;
    cancelBtn.onclick = closeModal;

    const classAllCb = document.getElementById('batch-class-all');
    classAllCb?.addEventListener('change', e => {
      document.querySelectorAll('.batch-class-cb').forEach(cb => { cb.checked = e.target.checked; cb.closest('.class-chip')?.classList.toggle('class-chip-active', e.target.checked); });
    });

    document.querySelectorAll('.batch-class-cb').forEach(cb => {
      cb.addEventListener('change', () => {
        cb.closest('.class-chip')?.classList.toggle('class-chip-active', cb.checked);
        if (classAllCb) {
          const all = document.querySelectorAll('.batch-class-cb');
          classAllCb.checked = all.length > 0 && Array.from(all).every(c => c.checked);
        }
      });
    });

    document.querySelectorAll('.class-chip').forEach(chip => chip.classList.add('class-chip-active'));

    startBtn.onclick = async () => {
      let pollTimer, closed = false;
      const selectedClassIds = Array.from(document.querySelectorAll('.batch-class-cb:checked')).map(cb => cb.value);
      const overwrite = document.getElementById('batch-overwrite')?.checked || false;
      const modelId = config?.model_id || '';
      closeModal();
      const btn = $('#batch-ai-grade');
      if (btn) { btn.textContent = '⏳ 评分中…'; btn.disabled = true; }

      const progRoot = document.getElementById('modal-root');
      progRoot.innerHTML = `
        <div class="modal-mask" id="batch-prog-mask">
          <div class="batch-modal batch-modal-sm">
            <div class="batch-modal-header">
              <div class="batch-modal-title">
                <span class="batch-modal-icon">${isFillBlank ? '⚙' : '🤖'}</span>
                <div>
                  <div class="batch-modal-title-text">${isFillBlank ? '自动批改进行中' : 'AI 评分进行中'}</div>
                  <div class="batch-modal-title-sub">${escapeHtml(a.title)}</div>
                </div>
              </div>
            </div>
            <div class="batch-modal-body batch-progress-body">
              <div class="batch-progress-stats" id="batch-prog-text">0 / —</div>
              <div class="batch-progress-bar-wrap">
                <div class="batch-progress-bar" id="batch-prog-bar"></div>
              </div>
              <div class="batch-progress-msg" id="batch-prog-msg">正在提交评分任务…</div>
            </div>
            <div class="batch-modal-footer">
              <button class="btn btn-secondary" id="batch-prog-close-btn">关闭</button>
              <button class="btn btn-danger" id="batch-prog-cancel-btn" style="background:#dc2626;color:#fff;">⏹ 取消任务</button>
            </div>
          </div>
        </div>`;

      let batchTaskId = null;  // 修复 M2：支持中途取消任务
      let cancelRequested = false;
      let terminalToasted = false;  // 修复（P2）：弹窗关闭后终态 toast 只补发一次
      // 终审修复：进度弹窗补齐 Esc/遮罩关闭（与库内 modal() 行为一致——
      // 原实现手工渲染到 modal-root，无 keydown/遮罩监听，只能点按钮关闭）。
      // 通过挂载 root._closeModal 与 _closeModalRoot 统一入口联动：任何路径
      // 调用 _closeModalRoot 都会清理监听、停止轮询并恢复按钮；终态分支渲染
      // 结果前会置回 null 走标准关闭（见下）。
      const _batchKeyHandler = (e) => { if (e.key === 'Escape') closeBatchProg(); };
      const closeBatchProg = () => {
        document.removeEventListener('keydown', _batchKeyHandler);
        if (closed) return;  // 终态按钮二次触发时仅清理监听（DOM 由标准路径清空）
        closed = true;
        // 修复（P2）：关闭进度弹窗不再终止轮询——后台任务终态需有人消费，
        // 原实现 clearInterval 停掉 2s 轮询，任务完成后结果无人知晓。关闭时
        // 保留 task_id（模块级 _batchTaskId），轮询继续在后台运行（回调内全部
        // DOM 访问均已判空，安全），任务完成/失败分支对已关闭场景补发终态 toast
        _batchTaskId = batchTaskId;
        const root = document.getElementById('modal-root');
        if (root) root._closeModal = null;  // 防递归（_closeModalRoot 会回调 _closeModal）
        _closeModalRoot();
        if (btn) { btn.textContent = batchBtnLabel; btn.disabled = false; }
      };
      progRoot._closeModal = closeBatchProg;
      document.getElementById('batch-prog-close-btn').onclick = closeBatchProg;
      const progMask = document.getElementById('batch-prog-mask');
      if (progMask) progMask.onclick = (e) => { if (e.target === progMask) closeBatchProg(); };
      document.addEventListener('keydown', _batchKeyHandler);
      document.getElementById('batch-prog-cancel-btn').onclick = async () => {
        if (cancelRequested) return;
        if (!batchTaskId) { toast('任务尚未开始，请稍候', 'warn'); return; }
        cancelRequested = true;
        try {
          await api(`/admin/assignments/batch-ai-grade/${batchTaskId}/cancel`, { method: 'POST' });
          const msgEl = document.getElementById('batch-prog-msg');
          if (msgEl) msgEl.textContent = '正在取消…（当前份评分结束后停止）';
        } catch (e) {
          cancelRequested = false;
          toast(e.message || '取消失败', 'error');
        }
      };

      try {
        const batchBody = isFillBlank
          ? { class_ids: selectedClassIds, overwrite }
          : { prompt_config: { items: promptItems }, class_ids: selectedClassIds, overwrite, model_id: modelId };
        const r = await api(`/admin/assignments/${a.id}/batch-ai-grade`, { method: 'POST', body: JSON.stringify(batchBody) });
        if (!r.task_id) {
          toast(r.message || '无需评分');
          _closeModalRoot();  // 终审修复（P2-2）：统一关闭入口
          if (btn) { btn.textContent = batchBtnLabel; btn.disabled = false; }
          return;
        }
        batchTaskId = r.task_id;

        // 修复（P2）：弹窗已被关闭（如 POST 期间按 Esc）时仍启动后台轮询，
        // 任务终态由下方终态分支对已关闭场景补发 toast；原 return 会让任务
        // 静默跑完后结果无人消费
        const total = r.total || 1;
        // 终审修复：瞬时网络错误（fetch 失败/超时）不终止轮询——原实现 catch
        // 即 clearInterval，一次网络抖动或后端 5s 未响应后后台任务仍在执行，
        // 用户此后永远看不到完成/失败结果。仅 HTTP 4xx/5xx 或连续 5 次
        // 瞬时错误才停止。
        let transientErrCount = 0;
        pollTimer = setInterval(async () => {
          let s;
          try {
            s = await api(`/admin/assignments/batch-ai-grade/${r.task_id}/status`);
          } catch (e) {
            // V4.4.6（P1）：批改进行中用户可能已切换标签页（#admin-content 重渲染），
            // 轮询回调对已销毁 DOM 解引用此前每 2 秒抛一次 TypeError——先判空
            const _errMsg = document.getElementById('batch-prog-msg');
            // api() 的错误均为普通 Error：HTTP 非 2xx 时消息以 'HTTP ' 开头
            // （401 已触发 logout，继续轮询无意义），其余为瞬时网络错误
            const isHttpErr = e && /^HTTP \d{3}/.test(String(e.message || ''));
            if (isHttpErr || ++transientErrCount > 5) {
              clearInterval(pollTimer);
              if (_errMsg) _errMsg.textContent = '获取状态失败：' + e.message;
              return;
            }
            if (_errMsg) _errMsg.textContent = '获取状态失败（重试中）：' + e.message;
            return;
          }
          transientErrCount = 0;
          const progTotal = s.total || total;
          const pct = progTotal > 0 ? Math.round(s.progress / progTotal * 100) : 0;
          const progBar = document.getElementById('batch-prog-bar');
          const progText = document.getElementById('batch-prog-text');
          const progMsg = document.getElementById('batch-prog-msg');
          if (progBar) progBar.style.width = pct + '%';
          if (progText) progText.textContent = `${s.progress} / ${progTotal}`;
          if (progMsg) progMsg.textContent = s.message || '';

          if (s.status === 'done' || s.status === 'error' || s.status === 'cancelled') {
            clearInterval(pollTimer);
            // 修复（P2）：弹窗已被用户关闭（closeBatchProg/Esc）时轮询仍在后台
            // 运行，终态不再渲染 DOM（modal-root 可能已挂载新弹窗），补发终态
            // toast；terminalToasted 标志避免重复提示
            if (closed) {
              if (!terminalToasted) {
                terminalToasted = true;
                const rs = s.result || {};
                if (s.status === 'cancelled') toast('批量评分任务已取消');
                else if (s.status === 'error') toast('批量评分失败：' + (s.message || '任务异常'));
                else toast(`批量评分已完成：成功 ${rs.graded || 0} / 失败 ${rs.failed || 0}`);
              }
              return;
            }
            const result = s.result || {};
            const lines = result.details || [];
            const graded = result.graded || 0;
            const failed = result.failed || 0;
            const skipped = result.skipped || 0;
            const cancelled = s.status === 'cancelled';
            const progBody = progRoot.querySelector('.batch-modal') || progRoot.querySelector('.batch-modal-body');
            if (progBody) {
              // 终审修复：结果渲染后关闭走标准 _closeModalRoot（innerHTML 清空），
              // 摘掉进度期挂载的 _closeModal 钩子，避免 closed 短路导致结果弹窗残留
              progRoot._closeModal = null;
              progBody.innerHTML = `
                <div class="batch-result-summary">
                  <div class="batch-result-stat batch-result-stat-done">
                    <div class="batch-result-num">${result.total || progTotal}</div>
                    <div class="batch-result-label">总提交</div>
                  </div>
                  <div class="batch-result-stat batch-result-stat-ok">
                    <div class="batch-result-num">${graded}</div>
                    <div class="batch-result-label">✅ 完成</div>
                  </div>
                  <div class="batch-result-stat batch-result-stat-err">
                    <div class="batch-result-num">${failed}</div>
                    <div class="batch-result-label">❌ 失败</div>
                  </div>
                  <div class="batch-result-stat batch-result-stat-skip">
                    <div class="batch-result-num">${skipped}</div>
                    <div class="batch-result-label">⏭️ 跳过</div>
                  </div>
                </div>
                ${lines.length ? `<div class="batch-result-list"><div class="batch-result-list-title">评分详情</div>${lines.map(l => `<div class="batch-result-line ${
                  l.startsWith('✅') ? 'batch-result-line-ok' : l.startsWith('❌') ? 'batch-result-line-err' : ''
                }">${escapeHtml(l)}</div>`).join('')}</div>` : ''}
                ${cancelled ? `<div style="background:#fef2f2;border:1px solid #fecaca;border-radius:6px;padding:8px 12px;margin-top:10px;font-size:12px;color:#b91c1c;">⏹ 任务已取消，剩余提交未评分（已评分的已保存）</div>` : ''}
                <div class="batch-modal-footer" style="border-top:none;padding:12px 0 0;margin-top:12px;">
                  <button class="btn btn-secondary" id="batch-res-view-btn">查看作业</button>
                  <button class="btn btn-primary" id="batch-res-close-btn">完成</button>
                </div>`;
              const bar = document.getElementById('batch-prog-bar');
              if (bar) { bar.style.width = '100%'; bar.style.background = '#10b981'; }
              document.getElementById('batch-res-view-btn').onclick = () => { _closeModalRoot(); assignmentDetail(a, classes); };  // 终审修复（P2-2）：轮询已在终态分支停止，统一关闭入口
              document.getElementById('batch-res-close-btn').onclick = () => {
                _closeModalRoot();  // 终审修复（P2-2）：统一关闭入口
                // 终审修复：按钮文案用闭包 batchBtnLabel 恢复——原硬编码
                // '🤖 批量AI评分'，填空题模式完成/失败后按钮被误标为 AI 评分
                if (btn) { btn.textContent = batchBtnLabel; btn.disabled = false; }
              };
            }
          }
        }, 2000);
      } catch (e) {
        toast(e.message, 'error');
        // 终审修复（P2-2）：失败兜底——确保轮询定时器已停再走统一关闭入口
        if (pollTimer) clearInterval(pollTimer);
        _closeModalRoot();
        if (btn) { btn.textContent = batchBtnLabel; btn.disabled = false; }
      }
    };
  };
  $('#pub-assign') && ($('#pub-assign').onclick = async () => {
    try {
      const r = await api(`/admin/assignments/${a.id}/publish`, { method: 'POST' });
      toast(`已发布到 ${r.published} / ${r.total_students} 名学生`); loadAdminTab('assignments');
    } catch (e) { toast(e.message, 'error'); }
  });

  if (classes) assignmentDetail._classes = classes;
  const loadSubs = async (classId) => {
    const gen = ++subsSeq;  // 修复（P2）：请求发起时取递增序号，用于丢弃过期响应
    try {
      const url = `/admin/assignments/${a.id}/submissions` + (classId ? '?class_id=' + classId : '');
      const subs = await api(url);
      // 修复（P2）：渲染写入前校验序号——快速连续切换班级时后返回的过期请求
      // 直接丢弃，避免列表与下拉不一致
      if (gen !== subsSeq) return;
      const root = $('#sub-list');
      if (subs.length === 0) { root.innerHTML = '<p style="color:#9ca3af;">暂无提交</p>'; return; }

      const classMap = {};
      subs.forEach(sub => {
        const cid = sub.class_id || 'unknown';
        const cname = sub.class_name || '未分班';
        if (!classMap[cid]) classMap[cid] = { name: cname, subs: [] };
        classMap[cid].subs.push(sub);
      });

      const makeRow = sub => `
          <div class="sub-row" style="display:flex;align-items:center;gap:8px;padding:8px 12px;border-bottom:1px solid #f3f4f6;font-size:13px;cursor:pointer;transition:background .15s;" data-grade="${sub.id}" onmouseenter="this.style.background='#f9fafb'" onmouseleave="this.style.background=''">
            <div style="flex:1;min-width:0;display:flex;align-items:center;gap:8px;">
              <strong style="white-space:nowrap;">${escapeHtml(sub.student_name)}</strong>
              <span style="color:#9ca3af;font-size:12px;">${escapeHtml(sub.student_no)}</span>
              ${sub.resubmitted ? `<span style="font-size:10px;color:#f59e0b;">🔄${sub.submit_count}次</span>` : ''}
            </div>
            <div style="width:130px;font-size:11px;color:#9ca3af;white-space:nowrap;">${fmtTime(sub.submitted_at)}</div>
            <div style="width:160px;font-size:11px;color:#6b7280;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml((sub.files||[]).map(f=>f.name).join(', '))}">${(sub.files||[]).map(f=>'📄'+escapeHtml(f.name)).join(' ')||'无文件'}</div>
            ${sub.grading && !sub.grading.superseded ? `<div style="width:80px;text-align:center;font-weight:600;color:#059669;">${sub.grading.score}分${sub.grading.is_excellent?' ⭐':''}</div>
            <div style="width:200px;font-size:12px;color:#6b7280;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml(sub.grading.comment||'')}">${sub.grading.graded_by==='ai'?'🤖':(sub.grading.graded_by==='auto'?'⚙':'📝')} ${escapeHtml(sub.grading.comment||'')}</div>` : (sub.grading && sub.grading.superseded ? `<div style="width:80px;text-align:center;"><span class="tag" style="font-size:11px;background:#fffbeb;color:#b45309;border:1px solid #fde68a;">已重交</span></div><div style="width:200px;font-size:12px;color:#b45309;">待重新批改</div>` : `<div style="width:80px;text-align:center;"><span class="tag tag-info" style="font-size:11px;">待批</span></div><div style="width:200px;"></div>`)}
            <div style="width:90px;display:flex;gap:4px;flex-shrink:0;">
              <button class="btn btn-sm btn-primary" data-grade="${sub.id}" style="font-size:11px;padding:2px 8px;" onclick="event.stopPropagation()">📝</button>
              <button class="btn btn-sm" data-ai-grade="${sub.id}" style="font-size:11px;padding:2px 8px;" onclick="event.stopPropagation()">🤖</button>
              <button class="btn btn-sm" style="background:#fef2f2;color:#dc2626;font-size:11px;padding:2px 8px;" data-del-sub="${sub.id}" onclick="event.stopPropagation()">🗑️</button>
            </div>
          </div>`;

      let html = '';
      const subHeader = `<div style="display:flex;align-items:center;gap:8px;padding:6px 12px;background:#f9fafb;border-bottom:2px solid #e5e7eb;font-size:12px;font-weight:600;color:#6b7280;">
        <div style="flex:1;">学生</div>
        <div style="width:130px;">提交时间</div>
        <div style="width:160px;">文件</div>
        <div style="width:80px;text-align:center;">分数</div>
        <div style="width:200px;">评语</div>
        <div style="width:90px;">操作</div>
      </div>`;
      // 修复（P3）：提交量大时单次渲染全部行会卡顿——最多渲染 500 行，
      // 超出部分在列表末尾追加提示行（数据获取逻辑不变，仍全量拉取）
      const MAX_SUB_ROWS = 500;
      let renderedCount = 0;
      let truncated = false;
      for (const [cid, group] of Object.entries(classMap)) {
        const graded = group.subs.filter(s => s.status === 'graded');
        const ungraded = group.subs.filter(s => s.status !== 'graded');
        html += `<div style="margin-bottom:16px;">
          <div style="display:flex;align-items:center;gap:8px;margin-bottom:4px;padding:8px 12px;background:#f9fafb;border-radius:6px;">
            <span style="font-size:14px;font-weight:600;">📚 ${escapeHtml(group.name)}</span>
            <span style="font-size:12px;color:#6b7280;">(${group.subs.length} 份提交，${graded.length} 已批)</span>
            ${cid === 'unknown' ? '' : `<button class="btn btn-sm" data-export-class="${cid}" style="margin-left:auto;font-size:11px;">📦 导出本班优秀作业</button>`}
            <button class="btn btn-sm btn-danger" data-batch-del-class="${cid}" style="font-size:11px;">🗑️ 批量删除本班提交</button>
          </div>
          <div style="border:1px solid #e5e7eb;border-radius:6px;overflow:hidden;">`;
        if (ungraded.length > 0) {
          const rows = renderedCount >= MAX_SUB_ROWS ? [] : ungraded.slice(0, MAX_SUB_ROWS - renderedCount);
          renderedCount += rows.length;
          if (rows.length < ungraded.length) truncated = true;
          if (rows.length > 0) {
            html += `<div style="padding:4px 12px;background:#fffbeb;font-size:11px;color:#f59e0b;font-weight:600;">📋 未批改 (${ungraded.length})</div>`;
            html += subHeader + rows.map(makeRow).join('');
          }
        }
        if (graded.length > 0) {
          const rows = renderedCount >= MAX_SUB_ROWS ? [] : graded.slice(0, MAX_SUB_ROWS - renderedCount);
          renderedCount += rows.length;
          if (rows.length < graded.length) truncated = true;
          if (rows.length > 0) {
            html += `<div style="padding:4px 12px;background:#ecfdf5;font-size:11px;color:#10b981;font-weight:600;">✅ 已批改 (${graded.length})</div>`;
            html += subHeader + rows.map(makeRow).join('');
          }
        }
        html += `</div></div>`;
      }
      if (truncated) {
        html += `<div style="padding:8px 12px;text-align:center;font-size:12px;color:#f59e0b;">（共 ${subs.length} 条提交，仅展示前 500 条，请按班级/条件筛选查看）</div>`;
      }
      root.innerHTML = html;

      root.querySelectorAll('.sub-row').forEach(row => {
        row.onclick = () => {
          const sub = subs.find(x => x.id === row.dataset.grade);
          if (sub) gradingPanel(a, sub, subs);
        };
      });
      root.querySelectorAll('button[data-grade]').forEach(b => b.onclick = (e) => {
        e.stopPropagation();
        const sub = subs.find(x => x.id === b.dataset.grade);
        gradingPanel(a, sub, subs);
      });
      root.querySelectorAll('[data-ai-grade]').forEach(b => b.onclick = async (e) => {
        e.stopPropagation();  // 防止冒泡触发行点击（批改面板）
        const sub = subs.find(x => x.id === b.dataset.aiGrade);
        if (!sub) return;
        if (a.assignment_type === 'fill_blank') {
          // 填空题：规则化自动批改（不调用 AI），无需提示词构建/模型选择，直接弹逐空结果
          try {
            const r = await api(`/admin/assignments/${a.id}/ai-grade/${b.dataset.aiGrade}`, { method: 'POST', body: JSON.stringify({}) });
            if (!r.ai_grade) return;
            const g = r.ai_grade;
            const blankKeys = Object.keys(g).filter(k => /^blank_\d+$/.test(k)).sort((x, y) => parseInt(x.split('_')[1]) - parseInt(y.split('_')[1]));
            const fbTotal = a.max_score || blankKeys.reduce((s, k) => s + (g[k]?.max_score || 0), 0) || 100;
            modal('⚙ 自动批改结果', `<div style="max-height:450px;overflow:auto;">
              <div style="text-align:center;margin-bottom:12px;padding:12px;background:#ecfdf5;border-radius:8px;"><span style="font-size:32px;font-weight:700;color:#059669;">${g.score||0}</span><span style="color:#6b7280;"> / ${fbTotal} 分</span></div>
              ${blankKeys.map(k => { const v = g[k] || {}; return `<div style="margin:4px 0;padding:8px;background:${v.is_correct ? '#f0fdf4' : '#fef2f2'};border-radius:6px;border:1px solid ${v.is_correct ? '#bbf7d0' : '#fecaca'};">
                <div style="display:flex;align-items:center;gap:8px;"><strong>${escapeHtml(v.label||k)}</strong><span style="margin-left:auto;font-weight:600;color:${v.is_correct ? '#059669' : '#dc2626'};">${v.is_correct ? '✓ 正确' : '✗ 错误'}</span><span style="font-weight:600;">${v.score||0} / ${v.max_score||0}</span></div>
                <div style="font-size:12px;color:#374151;margin-top:4px;">学生答案：${escapeHtml(v.student_answer || '（未作答）')}</div>
                ${v.comment ? `<div style="font-size:12px;color:#6b7280;margin-top:2px;">${escapeHtml(v.comment)}</div>` : ''}
              </div>`; }).join('')}
              ${g.suggestions ? `<div style="margin-top:8px;"><strong>💡 改进建议：</strong><ul style="margin:4px 0;padding-left:20px;">${(Array.isArray(g.suggestions)?g.suggestions:[g.suggestions]).map(s=>`<li style="font-size:13px;">${escapeHtml(s)}</li>`).join('')}</ul></div>` : ''}
              ${g.comment ? `<div style="margin-top:8px;padding:8px;background:#fef9e7;border-radius:4px;"><strong>📋 总评：</strong>${escapeHtml(g.comment)}</div>` : ''}
            </div>`, () => { assignmentDetail(a, classes); }, { okText: '关闭' });
          } catch (err) { toast(err.message, 'error'); }
          return;
        }
        const config = await promptBuilderModal(a, sub);
        if (!config) return;
        const modelId = config?.model_id || '';
        const promptItems = config?.items || config || [];
        try {
          const r = await api(`/admin/assignments/${a.id}/ai-grade/${b.dataset.aiGrade}`, { method: 'POST', body: JSON.stringify({ prompt_config: { items: promptItems }, model_id: modelId }) });
          if (r.ai_grade) {
            const g = r.ai_grade;
            const dimKeys = Object.keys(g).filter(k => k !== 'score' && k !== 'comment' && k !== 'suggestions' && typeof g[k] === 'object');
            const items = config?.items || [];
            const rubricItem = items.find(it => it.key === 'rubric');
            let rubricTotal = rubricItem?.dimensions?.reduce((s, d) => s + (d.max_score || 0), 0) || 0;
            const fbItem = items.find(it => it.key === 'fill_blank_config');
            if (fbItem) {
              const fbItems = fbItem.fill_blank_items || [];
              const fbTotal = fbItem.total_score || fbItems.reduce((sum, it) => sum + (it.score||0), 0);
              if (fbTotal > 0) rubricTotal = fbTotal;
            }
            if (!rubricTotal) rubricTotal = 100;
            const renderDim = (key) => {
              const v = g[key];
              if (!v || typeof v !== 'object') return '';
              const label = key.replace(/_/g, ' ');
              const dimCfg = rubricItem?.dimensions?.find(d => d.key === key);
              const dimMax = dimCfg?.max_score || '';
              return `<div style="margin:4px 0;padding:6px;background:#f9fafb;border-radius:4px;"><span style="text-transform:capitalize;">${escapeHtml(label)}</span><span style="float:right;font-weight:600;">${v.score||0}${dimMax ? '/' + dimMax : ''}</span><div style="font-size:12px;color:#6b7280;">${escapeHtml(v.comment||'')}</div></div>`;
            };
            modal('🤖 AI 评分建议', `<div style="max-height:450px;overflow:auto;">
              <div style="text-align:center;margin-bottom:12px;padding:12px;background:#ecfdf5;border-radius:8px;"><span style="font-size:32px;font-weight:700;color:#059669;">${g.score||0}</span><span style="color:#6b7280;"> / ${rubricTotal} 分</span></div>
              ${dimKeys.map(renderDim).join('')}
              ${g.suggestions ? `<div style="margin-top:8px;"><strong>💡 改进建议：</strong><ul style="margin:4px 0;padding-left:20px;">${(Array.isArray(g.suggestions)?g.suggestions:[g.suggestions]).map(s=>`<li style="font-size:13px;">${escapeHtml(s)}</li>`).join('')}</ul></div>` : ''}
              ${g.comment ? `<div style="margin-top:8px;padding:8px;background:#fef9e7;border-radius:4px;"><strong>📋 总评：</strong>${escapeHtml(g.comment)}</div>` : ''}
            </div>`, () => { assignmentDetail(a, classes); }, { okText: '关闭' });
          }
        } catch (e) { toast(e.message, 'error'); }
      });
      root.querySelectorAll('[data-export-class]').forEach(b => b.onclick = async () => {
        const cid = b.dataset.exportClass;
        const group = classMap[cid];
        // 支持人工指定优秀分数线（百分制比例或指定分数，默认作业配置）
        modal(`📦 导出本班优秀作业 — ${group.name}`, excellentThresholdInputHtml(a) + '<p style="font-size:12px;color:#6b7280;">按 ≥ 此分数线筛选本班优秀作业；教师手动勾选「⭐ 优秀」的提交始终包含。</p>', () => {
          const q = excellentThresholdQuery(a, '&');
          try {
            downloadFile(`/admin/assignments/${a.id}/export-excellent-by-class?class_id=${encodeURIComponent(cid)}${q}`, `优秀作业_${group.name}.zip`);
            toast(`${group.name} 优秀作业打包下载已开始`);
          } catch (e) { toast(e.message || '导出失败', 'error'); }
        }, { okText: '打包下载' });
      });
      root.querySelectorAll('[data-del-sub]').forEach(b => b.onclick = (e) => {
        e.stopPropagation();  // 修复：内联 onclick 被此赋值覆盖后失去 stopPropagation，
                              // 删除会冒泡触发行点击（打开批改面板）——用户看到的"删除=编辑"
        confirmDlg('确定删除该提交记录及其批改记录？', async () => {
          try {
            await api(`/admin/assignments/submissions/${b.dataset.delSub}`, { method: 'DELETE' });
            toast('已删除'); loadSubs($('#sub-class-filter').value);
          } catch (e) { toast(e.message, 'error'); }
        });
      });
      root.querySelectorAll('[data-batch-del-class]').forEach(b => b.onclick = () => {
        const cid = b.dataset.batchDelClass;
        const group = classMap[cid];
        const subIds = group.subs.map(s => s.id);
        confirmDlg(`确定删除 ${group.name} 的 ${subIds.length} 份提交记录及其批改记录？`, async () => {
          try {
            const r = await api('/admin/assignments/submissions/batch-delete', { method: 'POST', body: JSON.stringify({ submission_ids: subIds }) });
            toast(`已删除 ${r.deleted} 份提交`); loadSubs($('#sub-class-filter').value);
          } catch (e) { toast(e.message, 'error'); }
        });
      });
    } catch (e) {
      // 修复（P2）：过期请求的错误信息不覆盖新结果
      if (gen !== subsSeq) return;
      $('#sub-list').innerHTML = `<p style="color:#ef4444;">${escapeHtml(e.message)}</p>`;
    }
  };

  c.querySelectorAll('.att-preview').forEach(el => {
    el.onclick = async () => {
      let rawUrl = '';
      try {
        const r = await api(`/admin/assignments/attachment/${encodeURIComponent(el.dataset.attId || '')}/public-url`);
        rawUrl = r.url || '';
      } catch (e) {
        toast(e.message, 'error');
        return;
      }
      if (!rawUrl) { toast('附件预览链接生成失败', 'error'); return; }
      const name = el.dataset.attName;
      const ext = (name || '').split('.').pop().toLowerCase();
      const downloadOnlyExts3 = ['doc', 'xls', 'ppt'];
      const nativeExts = ['mp3','mp4','webm','ogg','wav','avi','mov','mkv','flv','html','htm','png','jpg','jpeg','gif','svg','webp','bmp'];
      const jitExts = ['pdf','docx','xlsx','ofd','txt','md','markdown','csv'];
      // 旧版 Office → 仅下载
      if (downloadOnlyExts3.includes(ext)) {
        modal('此格式无法在线预览', `
          <div style="text-align:center;padding:20px;">
            <div style="font-size:48px;margin-bottom:16px;">⬇️</div>
            <div style="font-size:15px;color:#374151;margin-bottom:8px;">旧版 Office 格式（.${ext}）</div>
            <div style="font-size:13px;color:#6b7280;margin-bottom:20px;">此文件格式为旧版二进制格式，无法在浏览器中直接预览。<br>请下载后使用本地 Office 软件打开。</div>
            <button class="btn btn-primary" id="dl-legacy-t" style="padding:8px 20px;">⬇ 下载文件</button>
          </div>`, null, { width: '420px', hideCancel: true, okText: '关闭' });
        $('#dl-legacy-t') && ($('#dl-legacy-t').onclick = () => {
          const dlUrl = rawUrl.startsWith('http') ? rawUrl : (location.origin + rawUrl);
          const a = document.createElement('a'); a.href = dlUrl; a.download = name; a.click();
          _closeModalRoot();
        });
        return;
      }
      if (nativeExts.includes(ext)) {
        const fullRaw = rawUrl.startsWith('http') ? rawUrl : (location.origin + rawUrl);
        // 修复（V4.4.4）：与管理端附件预览对齐学生端 4398-4404 的加固——
        // src 统一 escapeHtml 转义；html iframe 加 sandbox=""（空属性=全限制），
        // 防学生上传的 HTML 页内脚本在同源 iframe 中越权
        if (['mp3','wav'].includes(ext)) {
          modal('预览: ' + name, `<div style="display:flex;align-items:center;justify-content:center;height:100%;"><audio controls autoplay style="width:80%;"><source src="${escapeHtml(String(fullRaw))}" type="audio/${ext}"></audio></div>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
        } else if (['mp4','webm','ogg','avi','mov','mkv','flv'].includes(ext)) {
          modal('预览: ' + name, `<div style="display:flex;align-items:center;justify-content:center;height:100%;"><video controls autoplay style="max-width:100%;max-height:100%;"><source src="${escapeHtml(String(fullRaw))}" type="video/${ext}"></video></div>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
        } else if (['html','htm'].includes(ext)) {
          modal('预览: ' + name, `<iframe src="${escapeHtml(String(fullRaw))}" sandbox="" style="width:100%;height:100%;border:none;border-radius:6px;"></iframe>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
        } else {
          modal('预览: ' + name, `<div style="text-align:center;display:flex;align-items:center;justify-content:center;height:100%;"><img src="${escapeHtml(String(fullRaw))}" style="max-width:100%;max-height:100%;object-fit:contain;" /></div>`, ()=>{}, {okText:'关闭',width:'75vw',height:'75vh'});
        }
        return;
      }
      // .pptx → PPTist 预览（附件 public-url 为签名 URL，iframe 内直接 fetch 即可；
      // 与网盘对齐先转 blob URL，防签名过期/连按等竞态导致白屏）
      if (ext === 'pptx') {
        try {
          const fullRaw = rawUrl.startsWith('http') ? rawUrl : (location.origin + rawUrl);
          const resp = await fetch(fullRaw);
          if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
          const blob = await resp.blob();
          const blobUrl = URL.createObjectURL(blob);
          const viewerId = 'pptist-att-' + Date.now();
          let _cleaned = false;
          const onMsg = (e) => {
            if (e.origin !== window.location.origin) return;
            if (e.data.source === 'pptist-embed' && e.data.action === 'ready') {
              window.removeEventListener('message', onMsg);
              const iframe = document.getElementById(`${viewerId}-iframe`);
              if (iframe) {
                try { iframe.contentWindow.postMessage({ source: 'pptist-host', action: 'loadPPTX', url: blobUrl, filename: name }, window.location.origin); }
                catch (err) { console.error('PPTist loadPPTX error:', err); }
              }
            }
            // 终审十八批（P3）：PPTist 解析失败（损坏/不支持的结构）会 postMessage
            // {action:'error'}——原实现不处理，用户只看到空白放映页无任何提示
            if (e.data.source === 'pptist-embed' && e.data.action === 'error') {
              toast('PPTX 解析失败：文件可能损坏或格式不受支持，请下载后本地打开', 'error');
            }
          };
          window.addEventListener('message', onMsg);
          // 终审十八批（P1）：清理必须挂 opts.onClose——modal() 第 3 参是
          // onConfirm，仅点「关闭」按钮时执行；Esc/遮罩关闭走 onClose，
          // 原写法经 Esc 关闭后 message 监听器与 blobUrl 永久残留
          modal(`预览: ${name}`, `
            <div id="${viewerId}" style="width:100%;height:100%;display:flex;flex-direction:column;">
              <iframe id="${viewerId}-iframe" src="/pptist/index.html?mode=embed&submode=preview" style="width:100%;height:100%;border:none;border-radius:4px;"></iframe>
            </div>`, null, {okText:'关闭',hideCancel:true,width:'85vw',height:'85vh', onClose: () => {
            if (_cleaned) return; _cleaned = true;
            window.removeEventListener('message', onMsg);
            // PPTist iframe 异步拉取可能尚未完成，立即 revoke 会白屏；3 秒后释放
            setTimeout(() => URL.revokeObjectURL(blobUrl), 3000);
          }});
        } catch (e) { toast('PPTX 加载失败: ' + (e.message || '未知错误'), 'error'); }
        return;
      }
      // 使用 JitViewer 预览文档格式（管理端页面需按需加载 SDK，否则 window.JitViewer 恒为 undefined）
      if (jitExts.includes(ext)) await loadJitViewer();
      if (jitExts.includes(ext) && window.JitViewer) {
        const fullRaw = rawUrl.startsWith('http') ? rawUrl : (location.origin + rawUrl);
        const viewerId = 'jit-viewer-' + Date.now();
        modal('预览: ' + name, `<div id="${viewerId}" style="width:100%;height:100%;"></div>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
        setTimeout(async () => {
          const container = document.getElementById(viewerId);
          if (!container) return;
          try {
            // 终审九批（P3）：删除 xls 不可达分支——旧版 .xls 已在
            // downloadOnlyExts3 提前 return（仅下载），且不在 jitExts 列表内
            const viewer = JitViewer.createViewer({
              target: container,
              file: fullRaw,
              filename: name,
              toolbar: true,
              theme: 'light',
              width: '100%',
              height: '100%',
              onError: (err) => _jitViewerOnError(err),
            });
            viewer.mount();
          } catch (e) { toast('预览加载失败: ' + e.message, 'error'); }
        }, 100);
        return;
      }
      // 降级：新窗口打开
      window.open(rawUrl, '_blank');
    };
  });

  $('#sub-class-filter').onchange = () => loadSubs($('#sub-class-filter').value);
  loadSubs('');
}

async function tabPythonStats(c) {
  const myGen = _adminTabGen;
  let classes = [];
  try { classes = await api('/admin/classes'); } catch (e) { classes = []; }
  if (_adminTabGen !== myGen) return;
  c.innerHTML = `<div class="card">
    <div class="toolbar"><h2>🧪 题库学情分析</h2><div style="flex:1"></div>
      <select id="ps-class" style="padding:6px;border:1px solid #d1d5db;border-radius:6px;font-size:13px;">
        <option value="">全部班级</option>
        ${(classes || []).map(cl => `<option value="${escapeHtml(cl.id)}">${escapeHtml(cl.class_name)}</option>`).join('')}
      </select>
      <select id="ps-days" style="padding:6px;border:1px solid #d1d5db;border-radius:6px;font-size:13px;">
        <option value="7">最近 7 天</option><option value="30" selected>最近 30 天</option><option value="90">最近 90 天</option>
      </select>
      <button class="btn btn-secondary" id="ps-refresh" type="button">🔄 刷新</button>
    </div>
    <div id="ps-body"><p style="color:#6b7280;">加载中…</p></div>
  </div>`;
  let loadSeq = 0;
  const load = async () => {
    const seq = ++loadSeq;
    const body = $('#ps-body');
    if (!body) return;
    body.innerHTML = '<p style="color:#6b7280;">加载中…</p>';
    const cid = $('#ps-class')?.value || '';
    const days = $('#ps-days')?.value || '30';
    try {
      const d = await api(`/admin/python-bank/analytics?class_id=${encodeURIComponent(cid)}&days=${encodeURIComponent(days)}`);
      if (seq !== loadSeq || _adminTabGen !== myGen || !$('#ps-body')) return;
      const s = d.summary || {};
      const diffRows = (d.difficulty || []).map(x => `<div style="margin-bottom:10px;">
          <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:3px;">
            <span style="font-weight:600;color:${escapeHtml(x.color || '#334155')};">${escapeHtml(x.stars || '')} ${escapeHtml(x.label || '')}</span>
            <span style="color:#6b7280;">${x.questions || 0} 题 · 掌握 ${x.mastered || 0}/${x.records || 0} 条（${x.mastery_percent || 0}%）</span>
          </div>
          <div style="height:8px;background:#e5e7eb;border-radius:999px;overflow:hidden;"><div style="height:100%;width:${Math.min(100, Number(x.mastery_percent) || 0)}%;background:${escapeHtml(x.color || '#2563eb')};"></div></div>
        </div>`).join('');
      const kpRows = (d.knowledge_nodes || []).map(n => `<tr>
          <td>${escapeHtml(n.name)}</td>
          <td style="color:#6b7280;">${escapeHtml(n.category || '')}</td>
          <td>${n.students || 0}</td>
          <td>${n.mastered || 0}</td>
          <td style="color:${n.wrong ? '#b91c1c' : '#6b7280'};">${n.wrong || 0}</td>
          <td style="min-width:120px;"><div style="display:flex;align-items:center;gap:6px;"><div style="flex:1;height:7px;background:#f1f5f9;border-radius:999px;overflow:hidden;"><div style="height:100%;width:${Math.min(100, Number(n.mastery_percent) || 0)}%;background:${n.mastery_percent >= 80 ? '#16a34a' : (n.wrong ? '#ef4444' : '#f59e0b')};"></div></div><span style="font-size:11px;color:#64748b;">${n.mastery_percent || 0}%</span></div></td>
        </tr>`).join('');
      const hardRows = (d.questions || []).slice(0, 15).map(q => `<tr>
          <td>${escapeHtml(q.title || q.id)}</td>
          <td><span style="color:${escapeHtml(q.difficulty_color || '#16a34a')};font-weight:600;font-size:11px;">${escapeHtml(q.difficulty_stars || '')} ${escapeHtml(q.difficulty_label || '')}</span></td>
          <td>${q.students || 0}</td>
          <td>${q.mastered || 0}</td>
          <td style="color:${q.wrong ? '#b91c1c' : '#6b7280'};font-weight:600;">${q.wrong || 0}</td>
          <td>${q.pass_rate || 0}%</td>
        </tr>`).join('') || '<tr><td colspan="6" style="color:#9ca3af;">暂无练习数据</td></tr>';
      const stuRows = (d.students || []).map(st => `<tr>
          <td>${escapeHtml(st.student_no || st.student_id || '')}</td>
          <td>${escapeHtml(st.name || '')}</td>
          <td>${escapeHtml(st.class_name || '')}</td>
          <td>${st.attempted || 0}</td>
          <td style="color:#15803d;font-weight:600;">${st.mastered || 0}</td>
          <td style="color:${st.wrong ? '#b91c1c' : '#6b7280'};font-weight:600;">${st.wrong || 0}</td>
          <td>${st.attempts || 0}</td>
          <td style="font-size:11px;color:#6b7280;">${escapeHtml(fmtTime(st.last_attempt_at))}</td>
          <td><button class="btn btn-sm btn-secondary" data-ps-stu="${escapeHtml(st.student_id)}" type="button">详情</button></td>
        </tr>`).join('') || '<tr><td colspan="9" style="color:#9ca3af;">暂无学生练习记录</td></tr>';
      body.innerHTML = `
        <div class="stat-grid" style="margin-bottom:14px;">
          <div class="stat-card"><div class="label">学生数（已练/总数）</div><div class="value">${s.active_students || 0}/${s.total_students || 0}</div></div>
          <div class="stat-card"><div class="label">近 ${s.days || 30} 天练习人次</div><div class="value">${s.attempts || 0}</div></div>
          <div class="stat-card"><div class="label">已掌握（生·题）</div><div class="value" style="color:#15803d;">${s.mastered_records || 0}</div></div>
          <div class="stat-card"><div class="label">错题待订正</div><div class="value" style="color:#b91c1c;">${s.wrong_records || 0}</div></div>
          <div class="stat-card"><div class="label">整体掌握率</div><div class="value">${s.mastery_percent || 0}%</div></div>
        </div>
        <div style="display:flex;gap:14px;flex-wrap:wrap;margin-bottom:14px;">
          <div style="width:300px;flex:none;border:1px solid #e5e7eb;border-radius:10px;padding:12px;background:#fff;">
            <div style="font-size:13px;font-weight:600;margin-bottom:10px;">🎯 难度分层掌握情况</div>
            ${diffRows || '<div style="color:#9ca3af;font-size:12px;">暂无数据</div>'}
          </div>
          <div style="flex:1;min-width:320px;border:1px solid #e5e7eb;border-radius:10px;padding:12px;background:#fff;">
            <div style="font-size:13px;font-weight:600;margin-bottom:8px;">🕸 知识点掌握度（按学生练习记录）</div>
            <div style="overflow:auto;max-height:300px;">
              <table><thead><tr><th>知识点</th><th>类别</th><th>练习学生</th><th>掌握</th><th>错题</th><th>掌握率</th></tr></thead>
              <tbody>${kpRows || '<tr><td colspan="6" style="color:#9ca3af;">暂无数据</td></tr>'}</tbody></table>
            </div>
          </div>
        </div>
        <div style="border:1px solid #e5e7eb;border-radius:10px;padding:12px;background:#fff;margin-bottom:14px;">
          <div style="font-size:13px;font-weight:600;margin-bottom:8px;">🔥 错题最多 / 最需讲解的题目 <span style="font-size:11px;font-weight:400;color:#9ca3af;">（按待订正人数排序，最多显示 15 题）</span></div>
          <div style="overflow:auto;"><table><thead><tr><th>题目</th><th>难度</th><th>练习学生</th><th>已掌握</th><th>错题</th><th>掌握率</th></tr></thead>
          <tbody>${hardRows}</tbody></table></div>
        </div>
        <div style="border:1px solid #e5e7eb;border-radius:10px;padding:12px;background:#fff;">
          <div style="font-size:13px;font-weight:600;margin-bottom:8px;">👨‍🎓 学生练习明细 <span style="font-size:11px;font-weight:400;color:#9ca3af;">（点击「详情」查看该生知识点掌握度、错题本与最近练习）</span></div>
          <div style="overflow:auto;max-height:420px;"><table><thead><tr><th>学号</th><th>姓名</th><th>班级</th><th>已练</th><th>已掌握</th><th>错题</th><th>练习次数</th><th>最近练习</th><th>操作</th></tr></thead>
          <tbody>${stuRows}</tbody></table></div>
        </div>`;
      body.querySelectorAll('[data-ps-stu]').forEach(btn => {
        btn.onclick = () => showPbStudentDetail(btn.dataset.psStu);
      });
    } catch (e) {
      if (seq === loadSeq && $('#ps-body')) $('#ps-body').innerHTML = `<p style="color:#ef4444;">加载失败：${escapeHtml(e.message || String(e))}</p>`;
    }
  };
  $('#ps-class').onchange = load;
  $('#ps-days').onchange = load;
  $('#ps-refresh').onclick = load;
  await load();
}

async function showPbStudentDetail(sid) {
  try {
    const d = await api(`/admin/python-bank/students/${encodeURIComponent(sid)}`);
    const st = d.student || {};
    const s = d.summary || {};
    const wrong = (d.wrong_book || []).slice(0, 30).map(it => `<div style="display:flex;align-items:center;gap:8px;padding:5px 0;border-bottom:1px dashed #f1f5f9;font-size:12px;">
      <span style="flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(it.title || it.id)}</span>
      <span style="font-size:11px;color:${it.status === 'wrong' ? '#b91c1c' : '#6b7280'};">${escapeHtml(it.status_label || '')}${it.wrong_count ? ' ×' + it.wrong_count : ''}</span>
    </div>`).join('') || '<div style="color:#16a34a;font-size:12px;padding:8px 0;">暂无错题</div>';
    const recent = (d.recent_attempts || []).slice(0, 20).map(a => `<div style="display:flex;gap:8px;padding:4px 0;border-bottom:1px dashed #f1f5f9;font-size:12px;">
      <span style="color:#6b7280;min-width:96px;">${escapeHtml(fmtTime(a.created_at))}</span>
      <span style="flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(a.title || a.question_id)}</span>
      <span style="color:#475569;">${escapeHtml(a.action_label || a.action)}${a.action === 'check' ? (a.passed ? ' · 正确' : ' · ' + (a.score || 0) + ' 分') : ''}</span>
    </div>`).join('') || '<div style="color:#9ca3af;font-size:12px;padding:8px 0;">暂无练习记录</div>';
    modal(`👨‍🎓 ${st.name || ''}（${st.student_no || st.student_id || ''}）· 题库练习详情`, `
      <div style="font-size:13px;line-height:1.8;max-height:66vh;overflow:auto;">
        <div style="display:flex;gap:16px;flex-wrap:wrap;margin-bottom:10px;font-size:12px;">
          <span>班级：<b>${escapeHtml(st.class_name || '')}</b></span>
          <span>已练习：<b>${s.attempted || 0}</b> 题</span>
          <span style="color:#15803d;">已掌握：<b>${s.mastered || 0}</b> 题</span>
          <span style="color:#b91c1c;">错题待订正：<b>${s.wrong || 0}</b> 题</span>
          <span>累计练习：<b>${s.total_attempts || 0}</b> 次</span>
        </div>
        <div style="font-weight:600;margin:8px 0 4px;">错题本 / 待订正</div>${wrong}
        <div style="font-weight:600;margin:12px 0 4px;">最近练习留痕</div>${recent}
      </div>`, () => {}, { okText: '关闭', hideCancel: true, width: '720px' });
  } catch (e) {
    toast('学生练习详情加载失败：' + (e.message || e), 'error');
  }
}

async function tabAssignmentStats(c) {
  const myGen = _adminTabGen;
  // 加载兜底提示：全量聚合统计在数据量大时可能较慢
  const slowTimer = setTimeout(() => {
    if (_adminTabGen !== myGen) return;
    c.innerHTML = '<p style="color:#6b7280;">⏳ 数据量较大，正在生成统计（首次加载可能较慢）…</p>';
  }, 8000);
  try {
    // 按需加载 Chart.js（202KB，仅统计页需要）
    if (window.__loadChartJS) await window.__loadChartJS();
    const [stats, classes] = await Promise.all([
      api('/admin/assignments/stats'),
      api('/admin/classes'),
    ]);
    clearTimeout(slowTimer);
    if (_adminTabGen !== myGen) return;

    c.innerHTML = `
    <div class="card">
      <div class="toolbar"><h2>📊 作业数据统计</h2><div style="flex:1;"></div>
        <button class="btn btn-sm" id="as-export-all">📥 导出全部数据 (Excel)</button>
      </div>
      <div class="stat-grid">
        <div class="stat-card"><div class="label">作业总数</div><div class="value">${stats.total_assignments}</div></div>
        <div class="stat-card"><div class="label">班级数</div><div class="value">${stats.class_stats.length}</div></div>
        <div class="stat-card"><div class="label">总提交次数</div><div class="value">${stats.class_stats.reduce((s,x)=>s+x.total_submissions,0)}</div></div>
        <div class="stat-card"><div class="label">总优秀人数</div><div class="value">${stats.class_stats.reduce((s,x)=>s+x.excellent_count,0)}</div></div>
      </div>
    </div>
    <div class="card" style="margin-top:12px;">
      <h3>📈 成绩发展趋势</h3>
      <canvas id="as-trend-chart" height="80"></canvas>
    </div>
    <div class="card" style="margin-top:12px;">
      <h3>🏫 各班级作业统计</h3>
      <table><thead><tr><th>班级</th><th>人数</th><th>作业次数</th><th>提交次数</th><th>已批改</th><th>平均分</th><th>优秀人数</th><th>操作</th></tr></thead>
      <tbody>${stats.class_stats.map(cs => `<tr>
        <td>${escapeHtml(cs.class_name)}</td>
        <td>${cs.student_count ?? '-'}</td>
        <td>${cs.total_assignments}</td>
        <td>${cs.total_submissions}</td>
        <td>${cs.total_graded}</td>
        <td>${cs.avg_score}</td>
        <td>${cs.excellent_count}</td>
        <td><button class="btn btn-sm" data-as-export-class="${cs.class_id}">📥 导出本班</button></td>
      </tr>`).join('') || '<tr><td colspan="8" style="color:#6b7280;">暂无数据</td></tr>'}</tbody></table>
    </div>
    <div class="card" style="margin-top:12px;">
      <div class="toolbar"><h3>👤 个人完成情况查询</h3><div style="flex:1;"></div>
        <select id="as-student-class" style="font-size:13px;"><option value="">全部班级</option>${classes.map(cl=>`<option value="${cl.id}">${escapeHtml(cl.class_name)}</option>`).join('')}</select>
      </div>
      <div id="as-student-list" style="margin-top:8px;"><span style="color:#6b7280;">选择班级后加载学生完成情况</span></div>
    </div>`;

    $('#as-export-all').onclick = () => { downloadFile('/admin/assignments/export', '作业数据汇总.xlsx'); toast('导出已开始'); };
    c.querySelectorAll('[data-as-export-class]').forEach(b => b.onclick = () => { downloadFile(`/admin/assignments/export?class_id=${b.dataset.asExportClass}`, `作业数据_${b.closest('tr').querySelector('td').textContent}.xlsx`); toast('导出已开始'); });

    const trendCtx = $('#as-trend-chart');
    // 审查 P2：score_trend 可能缺失（无数据时后端不返回）
    const trend = stats.score_trend || { assignments: [], classes: [] };
    if (trend.assignments && trend.assignments.length > 0 && trend.classes && trend.classes.length > 0) {
      const old = Chart.getChart(trendCtx); if (old) old.destroy();
      const COLORS = ['#4f46e5','#ef4444','#10b981','#f59e0b','#8b5cf6','#ec4899','#06b6d4','#f97316','#6366f1','#14b8a6'];
      const datasets = trend.classes.map((cl, i) => ({
        label: cl.class_name,
        data: cl.scores,
        borderColor: COLORS[i % COLORS.length],
        backgroundColor: COLORS[i % COLORS.length] + '20',
        fill: false,
        tension: .3,
        spanGaps: true,
        pointRadius: 4,
        pointHoverRadius: 6,
      }));
      new Chart(trendCtx, {
        type: 'line',
        data: {
          labels: trend.assignments.map(a => a.title),
          datasets,
        },
        options: {
          responsive: true,
          plugins: { legend: { position: 'top' } },
          scales: { y: { beginAtZero: true, max: 100, title: { display: true, text: '平均分' } } },
        }
      });
    } else {
      trendCtx.parentElement.innerHTML += '<p style="color:#6b7280;font-size:13px;">暂无成绩趋势数据</p>';
    }

    // 终审修复：个人完成情况查询加请求序号防护——快速连续切换班级下拉时，
    // 后返回的过期响应会覆盖新选择班级的列表（与 loadSubs 的 subsSeq 同型）
    let asStuSeq = 0;
    $('#as-student-class').onchange = async () => {
      const cid = $('#as-student-class').value;
      const mySeq = ++asStuSeq;
      const root = $('#as-student-list');
      if (!cid) { root.innerHTML = '<span style="color:#6b7280;">选择班级后加载学生完成情况</span>'; return; }
      root.innerHTML = '加载中…';
      try {
        const data = await api(`/admin/assignments/stats/student?class_id=${cid}`);
        if (mySeq !== asStuSeq) return; // 过期响应丢弃
        const students = data.students || [];
        const allAssignments = data.assignments || [];

        if (students.length === 0) { root.innerHTML = '<span style="color:#6b7280;">该班级暂无学生</span>'; return; }

        const summary = data.summary || {};
        root.innerHTML = `<div style="margin-bottom:8px;color:#6b7280;font-size:13px;">
          班级人数：${summary.total_students || students.length} | 作业总数：${summary.total_assignments || allAssignments.length}
        </div>
        <table><thead><tr><th>姓名</th><th>学号</th><th>完成/总作业</th><th>已批改</th><th>平均分</th><th>优秀次数</th><th>操作</th></tr></thead>
          <tbody>${students.map(st => {
            const graded = st.assignments.filter(a => a.status === 'graded');
            const avg = st.avg_score !== null ? st.avg_score : '-';
            const exc = st.assignments.filter(a => a.is_excellent).length;
            return `<tr>
              <td>${escapeHtml(st.student_name)}</td>
              <td>${escapeHtml(st.student_id)}</td>
              <td>${st.completed}/${st.total}</td>
              <td>${graded.length}</td>
              <td>${avg}</td>
              <td>${exc}</td>
              <td><button class="btn btn-sm" data-as-detail="${st.student_db_id}" data-as-name="${escapeHtml(st.student_name)}" data-as-assignments="${escapeHtml(JSON.stringify(st.assignments))}">📋 详情</button></td>
            </tr>`;
          }).join('')}</tbody></table>`;

        root.querySelectorAll('[data-as-detail]').forEach(b => b.onclick = () => {
          const name = b.dataset.asName;
          let mySubs;
          try { mySubs = JSON.parse(b.dataset.asAssignments); } catch { mySubs = []; }
          const sumbitCount = mySubs.filter(a => a.submitted).length;
          modal(`📋 ${name} 的作业完成情况`, `
            <p style="color:#6b7280;">已提交 ${sumbitCount} / ${mySubs.length} 份作业</p>
            <table><thead><tr><th>作业标题</th><th>状态</th><th>得分</th><th>优秀</th><th>提交时间</th><th>评语</th></tr></thead>
            <tbody>${mySubs.map(a => {
              const statusLabel = a.status === 'graded' ? '已批改' : a.status === 'submitted' ? '已提交' : '未提交';
              const statusTag = a.status === 'graded' ? 'tag-success' : a.status === 'submitted' ? 'tag-info' : 'tag-warning';
              return `<tr>
                <td>${escapeHtml(a.assignment_title)}</td>
                <td><span class="tag ${statusTag}">${statusLabel}</span></td>
                <td>${a.score !== null ? a.score : '-'}</td>
                <td>${a.is_excellent ? '⭐' : ''}</td>
                <td>${fmtTime(a.submitted_at)}</td>
                <td style="max-width:200px;white-space:pre-wrap;font-size:12px;">${escapeHtml(a.comment||'')}</td>
              </tr>`;
            }).join('')}</tbody></table>
          `, ()=>{}, {okText:'关闭',width:'80vw',height:'70vh'});
        });
      } catch (e) { if (mySeq === asStuSeq) root.innerHTML = `<p style="color:#ef4444;">${escapeHtml(e.message)}</p>`; }
    };
  } catch (e) { clearTimeout(slowTimer); c.innerHTML = `<p style="color:#ef4444;">${escapeHtml(e.message)}</p>`; }
}

function gradingPanel(a, sub, allSubs) {
  const classSubs = (allSubs||[]).filter(function(s) { return s.class_id === sub.class_id; });
  const currentIdx = classSubs.findIndex(function(s) { return s.id === sub.id; });
  const hasPrev = currentIdx > 0;
  const hasNext = currentIdx < classSubs.length - 1;
  const files = sub.files||[];
  const activeFileIdx = files.length > 0 ? 0 : -1;
  const mkCode = (idx) => {
    if (idx < 0 || idx >= files.length) return '';
    return files[idx].content || '';
  };

  // 修复：满分优先使用后端计算的 max_score（契约审计 F4——
  // 原实现从后端不返回的 a.prompt_config 推导，满分恒为 100，
  // 与自定义评分标准/AI 评分满分不一致）
  let maxScore = a.max_score || 100;
  try {
    // 兜底：后端无 max_score 时回退到旧推导逻辑
    if (!a.max_score) {
      const promptConfig = a.prompt_config || {};
      const items = promptConfig.items || [];
      const rubricItem = items.find(it => it.key === 'rubric');
      if (rubricItem && rubricItem.dimensions) {
        maxScore = rubricItem.dimensions.reduce((s, d) => s + (d.max_score || 0), 0);
      }
      const fbItem = items.find(it => it.key === 'fill_blank_config');
      if (fbItem) {
        const fbItems = fbItem.fill_blank_items || [];
        const fbTotal = fbItem.total_score || fbItems.reduce((sum, it) => sum + (it.score||0), 0);
        if (fbTotal > 0) maxScore = fbTotal;
      }
    }
  } catch (e) { maxScore = a.max_score || 100; }

  const navHtml = classSubs.length > 1 ? '<div style="display:flex;align-items:center;gap:8px;margin-bottom:8px;"><button class="btn btn-sm" id="grade-prev" ' + (hasPrev ? '' : 'disabled') + ' style="font-size:11px;">◀ 上一个</button><span style="font-size:12px;color:#6b7280;">' + (currentIdx+1) + ' / ' + classSubs.length + '</span><button class="btn btn-sm" id="grade-next" ' + (hasNext ? '' : 'disabled') + ' style="font-size:11px;">下一个 ▶</button></div>' : '';

  // 修复（P2）：标题不在此转义——modal() 内部渲染 <h3> 时已统一 escapeHtml，
  // 外层再转义会双重编码（学生姓名含 & < > 等字符时显示为乱码实体）
  modal('📝 批改: ' + (sub.student_name||''), navHtml + `
    <div style="display:flex;gap:16px;height:70vh;">
      <div style="flex:1;display:flex;flex-direction:column;min-width:0;">
        <div style="display:flex;gap:4px;margin-bottom:6px;flex-wrap:wrap;">
          ${files.map((f,i) => `<button class="btn btn-sm grade-file-tab" data-gf-idx="${i}" style="font-size:11px;${i===0?'background:#3b82f6;color:#fff;':''}">📄 ${escapeHtml(f.name)}</button>`).join('')}
        </div>
        <pre id="grade-code-view" style="flex:1;min-height:0;background:#1e1e1e;color:#d4d4d4;padding:10px;border-radius:6px;font-size:13px;overflow:auto;white-space:pre-wrap;font-family:Consolas,monospace;tab-size:4;margin:0;">${escapeHtml(mkCode(0))}</pre>
        <div style="margin-top:8px;display:flex;gap:8px;align-items:center;">
          <span style="font-size:12px;color:#6b7280;white-space:nowrap;">标准输入：</span>
          <textarea id="grade-stdin" placeholder="如有多个 input() 用换行分隔" rows="2" style="flex:1;padding:6px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:12px;font-family:Consolas,monospace;resize:vertical;"></textarea>
          <button class="btn btn-sm btn-primary" id="grade-run" style="white-space:nowrap;">▶ 运行</button>
          <button class="btn btn-sm" id="grade-flow" style="white-space:nowrap;" title="运行并弹出流程图（不关闭批改面板）">🧩 流程图</button>
        </div>
        <pre id="grade-output" style="margin-top:6px;background:#0d1117;color:#98c379;padding:10px;border-radius:6px;font-size:12px;max-height:150px;overflow:auto;white-space:pre-wrap;font-family:Consolas,monospace;display:none;"></pre>
      </div>
      <div style="width:280px;display:flex;flex-direction:column;gap:10px;flex-shrink:0;">
        <div style="background:#f9fafb;border-radius:8px;padding:12px;">
          <div style="font-size:12px;color:#6b7280;margin-bottom:6px;">学生信息</div>
          <div style="font-size:14px;font-weight:600;">${escapeHtml(sub.student_name||'')}</div>
          <div style="font-size:12px;color:#6b7280;">学号：${escapeHtml(sub.student_no||'')}</div>
          <div style="font-size:12px;color:#6b7280;">班级：${escapeHtml(sub.class_name||'')}</div>
          <div style="font-size:12px;color:#6b7280;">提交时间：${fmtTime(sub.submitted_at)}</div>
          ${sub.resubmitted ? `<div style="font-size:12px;color:#f59e0b;">第 ${sub.submit_count||1} 次提交（重新提交）</div>` : ''}
        </div>
        ${sub.grading?.ai_score != null ? `<div style="background:${sub.grading.graded_by === 'auto' ? '#f0fdf4' : '#eff6ff'};border-radius:8px;padding:10px;font-size:12px;">
          <div style="font-weight:600;color:${sub.grading.graded_by === 'auto' ? '#059669' : '#2563eb'};margin-bottom:4px;">${sub.grading.graded_by === 'auto' ? '⚙ 自动批改结果' : '🤖 AI 评分参考'}</div>
          <div style="display:flex;gap:16px;margin-bottom:4px;"><span>得分：<b>${sub.grading.ai_score} / ${maxScore} 分</b></span></div>
          ${(() => { const br = sub.grading.ai_rubric || {}; const bk = Object.keys(br).filter(k => /^blank_\d+$/.test(k)).sort((x, y) => parseInt(x.split('_')[1]) - parseInt(y.split('_')[1])); return bk.length ? bk.map(k => { const v = br[k] || {}; return `<div style="margin:3px 0;padding:4px 6px;background:${v.is_correct ? '#f0fdf4' : '#fef2f2'};border-radius:4px;"><span style="font-weight:600;">${escapeHtml(v.label || k)}</span> <span style="color:${v.is_correct ? '#059669' : '#dc2626'};">${v.is_correct ? '✓' : '✗'}</span> <span style="float:right;font-weight:600;">${escapeHtml(String(v.score ?? 0))}/${escapeHtml(String(v.max_score ?? 0))}</span><div style="font-size:11px;color:#6b7280;">学生答案：${escapeHtml(v.student_answer || '（未作答）')}</div></div>`; }).join('') : ''; })()}
          <div style="color:#374151;">${escapeHtml(sub.grading.ai_comment||'')}</div>
          ${(Array.isArray(sub.grading.ai_suggestions) ? sub.grading.ai_suggestions : []).length ? `<ul style="margin:4px 0 0;padding-left:16px;color:#6b7280;">${(Array.isArray(sub.grading.ai_suggestions) ? sub.grading.ai_suggestions : []).map(s=>`<li>${escapeHtml(s)}</li>`).join('')}</ul>` : ''}
        </div>` : ''}
        <div style="background:#f9fafb;border-radius:8px;padding:12px;">
          <div class="form-group" style="margin-bottom:8px;"><label>总分 (0-${maxScore})</label><input id="grade-score" type="number" min="0" max="${maxScore}" value="${sub.grading?.score||''}" style="font-size:24px;font-weight:700;text-align:center;width:100%;" /></div>
          <div class="form-group" style="margin-bottom:8px;"><label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer;"><input type="checkbox" id="grade-excellent" ${sub.grading?.is_excellent?'checked':''} style="width:16px;height:16px;accent-color:#f59e0b;" /> ⭐ 标记为优秀作业</label></div>
        </div>
        <div style="flex:1;display:flex;flex-direction:column;min-height:0;">
          <label style="font-size:12px;color:#6b7280;margin-bottom:4px;">评语</label>
          <textarea id="grade-comment" style="flex:1;min-height:120px;font-size:12px;padding:8px;border:1px solid #d1d5db;border-radius:6px;resize:none;" placeholder="对学生作业的整体评价…">${escapeHtml(sub.grading?.comment||'')}</textarea>
        </div>
      </div>
    </div>`, async () => {
      await saveGradeForm(a, sub);
      assignmentDetail(a, assignmentDetail._classes);
    }, { width: '75vw', height: '75vh' });

    // 提取当前表单值并保存批改
    async function saveGradeForm(assign, targetSub) {
      const body = { score: parseInt($('#grade-score').value)||0, comment: $('#grade-comment').value, rubric: {}, is_ai_assisted: false, is_excellent: document.getElementById('grade-excellent')?.checked||false };
      await api(`/admin/assignments/${assign.id}/grade/${targetSub.id}`, { method: 'POST', body: JSON.stringify(body) });
    }

  let currentGfIdx = activeFileIdx;
  document.querySelectorAll('.grade-file-tab').forEach(btn => {
    btn.onclick = () => {
      document.querySelectorAll('.grade-file-tab').forEach(b => { b.style.background=''; b.style.color=''; });
      btn.style.background = '#3b82f6'; btn.style.color = '#fff';
      currentGfIdx = parseInt(btn.dataset.gfIdx);
      document.getElementById('grade-code-view').textContent = files[currentGfIdx]?.content||'';
    };
  });

  async function runGradeCode(withFlow) {
    const rawCode = files[currentGfIdx]?.content||'';
    const code = rawCode.trim();
    if (!code) return toast('当前文件无代码内容', 'warn');
    const gradeRunBtn = $('#grade-run');
    const gradeFlowBtn = $('#grade-flow');
    if ((gradeRunBtn && gradeRunBtn.disabled) || (gradeFlowBtn && gradeFlowBtn.disabled)) return;
    if (gradeRunBtn) gradeRunBtn.disabled = true;
    if (gradeFlowBtn) gradeFlowBtn.disabled = true;
    const restoreGradeButtons = () => {
      if (gradeRunBtn && gradeRunBtn.isConnected) gradeRunBtn.disabled = false;
      if (gradeFlowBtn && gradeFlowBtn.isConnected) gradeFlowBtn.disabled = false;
    };
    const stdin = $('#grade-stdin')?.value || '';
    const out = $('#grade-output');
    out.style.display = 'block'; out.textContent = '运行中…（最多 30 秒）'; out.style.color = '#c9d1d9';
    const startTime = Date.now();
    try {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 36000);
      const reqBody = withFlow ? { code, stdin, flowchart: true } : { code, stdin };
      const r = await api('/admin/assignments/run-code', { method: 'POST', body: JSON.stringify(reqBody), signal: ctrl.signal });
      clearTimeout(timer);
      const elapsed = ((Date.now() - startTime) / 1000).toFixed(1);
      let display = '';
      if (r.stdout) display += '【标准输出】\n' + r.stdout;
      if (r.stderr) display += (display ? '\n' : '') + '【标准错误/异常】\n' + r.stderr;
      if (!r.stdout && !r.stderr) display = '（无输出）';
      display += `\n\n--- 返回码: ${r.returncode} | 耗时: ${elapsed}s ---`;
      out.textContent = display;
      out.style.color = r.returncode !== 0 ? '#e06c75' : '#98c379';
      if (withFlow && r.flowchart) {
        if (r.flowchart.ok) {
          if (window.FlowchartModal && window.FlowchartModal.openOverlay) {
            window.FlowchartModal.openOverlay({
              code,
              flowchart: r.flowchart,
              trace: r.trace || [],
              trace_truncated: !!r.trace_truncated,
              stdout: r.stdout || '',
              stderr: r.stderr || '',
              returncode: r.returncode
            }, `作业批改 · ${files[currentGfIdx]?.name || '代码文件'}`);
          } else {
            toast('流程图组件未加载，请刷新页面后重试', 'error');
          }
        } else {
          toast('流程图未生成：' + (r.flowchart.error || '代码暂无法解析'), 'warn');
        }
      }
    } catch (e) {
      const elapsed = ((Date.now() - startTime) / 1000).toFixed(1);
      if (e.name === 'AbortError') {
        out.textContent = `⏱ 执行超时（超过 30 秒）\n[耗时 ${elapsed}s]`;
      } else {
        out.textContent = '【系统错误】\n' + (e.message || '请求失败');
      }
      out.style.color = '#e06c75';
    } finally {
      restoreGradeButtons();
    }
  }
  $('#grade-run').onclick = () => runGradeCode(false);
  $('#grade-flow').onclick = () => runGradeCode(true);

  // 上一个/下一个学生导航（先保存当前批改，再切换）
  var gp = document.getElementById('grade-prev');
  if (gp) gp.onclick = async function() {
    if (currentIdx > 0) {
      gp.disabled = true;
      // 修复（P3）：保存失败时恢复按钮可用——原实现 catch return 后按钮永久置灰
      try { await saveGradeForm(a, sub); } catch (e) { gp.disabled = false; toast('保存失败: ' + e.message, 'error'); return; }
      gradingPanel(a, classSubs[currentIdx-1], allSubs);
    }
  };
  var gn = document.getElementById('grade-next');
  if (gn) gn.onclick = async function() {
    if (currentIdx < classSubs.length - 1) {
      gn.disabled = true;
      // 修复（P3）：保存失败时恢复按钮可用——原实现 catch return 后按钮永久置灰
      try { await saveGradeForm(a, sub); } catch (e) { gn.disabled = false; toast('保存失败: ' + e.message, 'error'); return; }
      gradingPanel(a, classSubs[currentIdx+1], allSubs);
    }
  };
}

// ============= 教师网盘管理 =============
// 分页状态：每页 65 条，首屏只加载第 1 页（后端按学生粒度缓存用量，秒开），
// 点击分页或切换班级时按需加载对应页
const WS_PAGE_SIZE = 65;
let _wsState = { page: 1, classId: '' };

async function tabWorkspace(c) {
  // V4.4.6（性能）：切回本标签时重置页码——_wsState 模块级跨 tab 保留，
  // 此前停留在旧页码/旧筛选重新加载对应页（请求量 + 体验双优化）
  _wsState.page = 1;
  // 终审修复（P2-7）：勾选状态跨页保持——wsSel 保存全部已选学生 id，
  // 翻页/切换班级后重渲染按 wsSel 回填勾选，批量操作作用于全部已选项
  const wsSel = new Set();
  c.innerHTML = '<div class="card"><h2>☁️ 网盘管理</h2><p style="color:#6b7280;">加载中…</p></div>';
  const myGen = _adminTabGen;
  // 加载兜底提示：网盘用量需扫描磁盘，数据量大时可能较慢，超时后给出说明而非一直"加载中"
  const slowTimer = setTimeout(() => {
    if (_adminTabGen !== myGen) return;
    const p = c.querySelector('p');
    if (p) p.textContent = '⏳ 数据量较大，仍在加载（需统计各学生网盘用量，首次进入可能较慢）…';
  }, 8000);
  try {
    const wsQuery = `page=${_wsState.page}&page_size=${WS_PAGE_SIZE}` + (_wsState.classId ? `&class_id=${_wsState.classId}` : '');
    const [settings, studentsRes, classes] = await Promise.all([
      api('/admin/workspace/settings'),
      api('/admin/workspace/students?' + wsQuery),
      api('/admin/classes'),
    ]);
    clearTimeout(slowTimer);
    if (_adminTabGen !== myGen) return;
    const allStudents = studentsRes.items || studentsRes;
    const studentsTotal = studentsRes.total || allStudents.length;  // 后端真实总数

    const renderTable = (students) => {
      const totalUsed = students.reduce((s,x)=>s+x.used_bytes, 0);
      const totalQuota = students.reduce((s, x) => s + (x.ws_quota_mb || settings.default_quota_mb) * 1024 * 1024, 0);
      return `
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px;margin-bottom:12px;">
        <div class="stat-card"><div class="label">总人数</div><div class="value">${studentsTotal}</div></div>
        <div class="stat-card"><div class="label">当前显示</div><div class="value">${students.length}</div></div>
        <div class="stat-card"><div class="label">已用总计</div><div class="value">${(totalUsed/1048576).toFixed(1)} MB</div></div>
        <div class="stat-card"><div class="label">配额总计</div><div class="value">${(totalQuota/1048576).toFixed(0)} MB</div></div>
      </div>
      <div style="margin-bottom:6px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
        <button class="btn btn-sm" id="ws-sel-all" title="勾选当前页全部学生（跨页操作时仅影响本页）">☑ 本页全选</button>
        <button class="btn btn-sm" id="ws-sel-none" title="取消当前页全部勾选（其他页已选项保留）">☐ 本页取消</button>
        <span id="ws-sel-count" style="font-size:12px;color:#6b7280;font-weight:600;"></span>
        <span style="color:#d1d5db;">|</span>
        <button class="btn btn-sm" id="ws-batch-enable" style="background:#ecfdf5;color:#059669;">✅ 开启选中</button>
        <button class="btn btn-sm" id="ws-batch-disable" style="background:#fef2f2;color:#dc2626;">⛔ 关闭选中</button>
        <button class="btn btn-sm" id="ws-batch-upload-on" style="background:#eff6ff;color:#2563eb;">📤 允许上传</button>
        <button class="btn btn-sm" id="ws-batch-upload-off" style="background:#fefce8;color:#ca8a04;">🚫 禁止上传</button>
        <button class="btn btn-sm" id="ws-batch-quota">📏 修改配额</button>
        <button class="btn btn-sm btn-danger" id="ws-batch-reset">🔄 恢复默认</button>
        <button class="btn btn-sm" id="ws-batch-cleanup-media" style="background:#fefce8;color:#ca8a04;">🧹 清理媒体文件</button>
        <button class="btn btn-sm btn-danger" id="ws-batch-del" style="margin-left:auto;">🗑️ 删除网盘</button>
      </div>
      <table><thead><tr><th><input type="checkbox" id="ws-check-all" /></th><th>学生</th><th>学号</th><th>班级</th><th>状态</th><th>上传</th><th>已用</th><th>配额</th><th>使用率</th><th>操作</th></tr></thead>
      <tbody>${students.map(stu => `
        <tr>
          <td><input type="checkbox" class="ws-stu-cb" value="${escapeHtml(stu.student_id)}" ${wsSel.has(stu.student_id) ? 'checked' : ''} /></td>
          <td>${escapeHtml(stu.name)}</td>
          <td>${escapeHtml(stu.student_no)}</td>
          <td>${escapeHtml(stu.class_name)}</td>
          <td><span style="font-size:12px;color:${stu.ws_enabled?'#059669':'#dc2626'};">${stu.ws_enabled?'✅ 已开启':'⛔ 已关闭'}</span>${stu.has_personal?'<span style="font-size:10px;color:#9ca3af;"> *个人</span>':''}</td>
          <td><span style="font-size:12px;color:${stu.ws_upload_enabled?'#2563eb':'#ca8a04'};">${stu.ws_upload_enabled?'✅ 允许':'🚫 禁止'}</span></td>
          <td>${stu.used_mb} MB</td>
          <td>${stu.ws_quota_mb} MB</td>
          <td><div style="background:#e5e7eb;border-radius:8px;height:8px;width:80px;overflow:hidden;display:inline-block;vertical-align:middle;"><div style="height:100%;background:${stu.usage_pct>80?'#ef4444':stu.usage_pct>60?'#f59e0b':'#10b981'};width:${Math.min(stu.usage_pct,100)}%;border-radius:8px;"></div></div> ${stu.usage_pct}%</td>
          <td><button class="btn btn-sm" data-ws-view="${stu.student_id}">📂 查看</button></td>
        </tr>`).join('')}</tbody></table>`;
    };

    const renderPager = (total, page) => {
      const pages = Math.max(1, Math.ceil((total || 0) / WS_PAGE_SIZE));
      const start = (page - 1) * WS_PAGE_SIZE + 1;
      const end = Math.min(page * WS_PAGE_SIZE, total);
      return `
      <div style="display:flex;align-items:center;gap:12px;margin-top:12px;font-size:13px;color:#6b7280;flex-wrap:wrap;">
        <span>共 <b>${total}</b> 人，当前显示 <b>${start}-${end}</b> 人</span>
        <div style="flex:1;"></div>
        <button class="btn btn-sm" id="ws-page-prev" ${page <= 1 ? 'disabled' : ''}>« 上一页</button>
        <span>第 <b>${page}</b> / ${pages} 页</span>
        <button class="btn btn-sm" id="ws-page-next" ${page >= pages ? 'disabled' : ''}>下一页 »</button>
      </div>`;
    };

    c.innerHTML = `<div class="card">
      <div class="toolbar"><h2>☁️ 网盘管理</h2><div style="flex:1;"></div>
        <button class="btn btn-sm" id="ws-teacher-files">📚 教师资源库</button>
        <button class="btn btn-sm btn-primary" id="ws-distribute">📤 下发文件</button>
        <button class="btn btn-sm" id="ws-preview-cleanup">🔍 预览清理</button>
        <button class="btn btn-sm btn-danger" id="ws-cleanup">🧹 立即清理</button>
      </div>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:16px;">
        <div class="stat-card"><div class="label">全局默认网盘</div><div class="value" id="ws-stat-enabled">${settings.enabled ? '✅ 已开启' : '⛔ 已关闭'}</div></div>
        <div class="stat-card"><div class="label">全局默认配额</div><div class="value" id="ws-stat-quota">${settings.default_quota_mb} MB</div></div>
        <div class="stat-card"><div class="label">全局默认上传</div><div class="value" id="ws-stat-upload">${settings.upload_enabled ? '✅ 允许' : '⛔ 禁止'}</div></div>
        <div class="stat-card"><div class="label">自动清理</div><div class="value" id="ws-stat-cleanup">${settings.auto_cleanup_enabled ? '✅ 已开启' : '⛔ 已关闭'} · ${settings.auto_cleanup_days} 天</div></div>
      </div>
      <div style="display:flex;gap:8px;margin-bottom:12px;flex-wrap:wrap;">
        <span style="font-size:12px;color:#6b7280;padding:4px 0;">全局默认设置：</span>
        <button class="btn btn-sm" id="ws-toggle">${settings.enabled?'关闭默认':'开启默认'}</button>
        <button class="btn btn-sm" id="ws-upload-toggle">${settings.upload_enabled?'禁止默认上传':'允许默认上传'}</button>
        <button class="btn btn-sm" id="ws-quota-set">默认配额</button>
        <button class="btn btn-sm" id="ws-cleanup-days">清理周期</button>
        <button class="btn btn-sm" id="ws-cleanup-toggle" style="${settings.auto_cleanup_enabled ? 'background:#dcfce7;color:#166534;' : 'background:#fee2e2;color:#991b1b;'}">${settings.auto_cleanup_enabled ? '🔴 关闭周期自动清理' : '🟢 开启周期自动清理'}</button>
      </div>
      <p style="font-size:11px;color:#9ca3af;margin:-4px 0 10px;line-height:1.5;">⚠️ 周期自动清理每 6 小时执行一次，会删除学生网盘中超过周期的全部文件（作业/教师资源库除外），<b>默认关闭</b>。开启前请先在「预览清理」确认范围；「立即清理」按钮不受开关限制。</p>
      <p style="font-size:11px;color:#9ca3af;margin:0 0 8px;">💡 勾选学生后使用下方按钮进行精准操作；未勾选学生的设置继承全局默认；标有 <span style="color:#9ca3af;">*个人</span> 表示已设置独立规则。勾选状态翻页/切换班级后保留，批量操作作用于全部已选项（见右侧计数）</p>
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:12px;">
        <h3 style="margin:0;">📊 学生网盘用量</h3>
        <select id="ws-class-filter" onchange="window._wsFilter(this.value)" style="font-size:12px;padding:4px 8px;"><option value="">全部班级</option>${classes.map(c=>`<option value="${c.id}">${escapeHtml(c.class_name)}</option>`).join('')}</select>
      </div>
      <div id="ws-table-wrap">${renderTable(allStudents)}</div>
      <div id="ws-pager">${renderPager(studentsTotal, _wsState.page)}</div>
    </div>`;

    const bindTableEvents = (students) => {
      // 终审修复（P2-7）：勾选状态存 wsSel 跨页保留；本页全选/取消只影响当前页，
      // 页脚计数显示全部已选项（跨页批量操作的唯一依据）
      const pageIds = () => Array.from(document.querySelectorAll('.ws-stu-cb')).map(cb => cb.value);
      const updateSelCount = () => {
        const el = document.getElementById('ws-sel-count');
        if (el) el.textContent = wsSel.size > 0 ? `已选 ${wsSel.size} 项（跨页）` : '';
      };
      const syncHeader = () => {
        const all = document.querySelectorAll('.ws-stu-cb');
        const checked = document.querySelectorAll('.ws-stu-cb:checked');
        $('#ws-check-all').checked = all.length > 0 && checked.length === all.length;
        $('#ws-check-all').indeterminate = checked.length > 0 && checked.length < all.length;
      };
      // 表头全选框（本页）
      $('#ws-check-all').onclick = () => {
        const cbs = document.querySelectorAll('.ws-stu-cb');
        const on = $('#ws-check-all').checked;
        cbs.forEach(cb => cb.checked = on);
        pageIds().forEach(id => on ? wsSel.add(id) : wsSel.delete(id));
        syncHeader(); updateSelCount();
      };
      $('#ws-sel-all').onclick = () => {
        pageIds().forEach(id => wsSel.add(id));
        document.querySelectorAll('.ws-stu-cb').forEach(cb => cb.checked = true);
        $('#ws-check-all').checked = true; $('#ws-check-all').indeterminate = false;
        updateSelCount();
      };
      $('#ws-sel-none').onclick = () => {
        pageIds().forEach(id => wsSel.delete(id));
        document.querySelectorAll('.ws-stu-cb').forEach(cb => cb.checked = false);
        $('#ws-check-all').checked = false; $('#ws-check-all').indeterminate = false;
        updateSelCount();
      };
      // 单选更新全选框（本页）+ 跨页集合
      document.querySelectorAll('.ws-stu-cb').forEach(cb => {
        cb.onchange = () => {
          if (cb.checked) wsSel.add(cb.value); else wsSel.delete(cb.value);
          syncHeader(); updateSelCount();
        };
      });
      const getChecked = () => Array.from(wsSel);
      const needCheck = () => { const ids = getChecked(); if (!ids.length) { toast('请先勾选学生', 'warn'); return null; } return ids; };
      // 渲染后同步表头全选框状态与页脚计数
      syncHeader(); updateSelCount();

      // 批量开启网盘
      $('#ws-batch-enable').onclick = async () => {
        const ids = needCheck(); if (!ids) return;
        try { const r = await api('/admin/workspace/batch-toggle', { method:'POST', body: JSON.stringify({ student_ids: ids, enabled: true }) }); toast(`已为 ${r.toggled} 名学生开启网盘`); loadWsTable(); } catch(e) { toast(e.message, 'error'); }
      };
      // 批量关闭网盘
      $('#ws-batch-disable').onclick = async () => {
        const ids = needCheck(); if (!ids) return;
        try { const r = await api('/admin/workspace/batch-toggle', { method:'POST', body: JSON.stringify({ student_ids: ids, enabled: false }) }); toast(`已为 ${r.toggled} 名学生关闭网盘`); loadWsTable(); } catch(e) { toast(e.message, 'error'); }
      };
      // 批量允许上传
      $('#ws-batch-upload-on').onclick = async () => {
        const ids = needCheck(); if (!ids) return;
        try { const r = await api('/admin/workspace/batch-toggle', { method:'POST', body: JSON.stringify({ student_ids: ids, upload_enabled: true }) }); toast(`已为 ${r.toggled} 名学生允许上传`); loadWsTable(); } catch(e) { toast(e.message, 'error'); }
      };
      // 批量禁止上传
      $('#ws-batch-upload-off').onclick = async () => {
        const ids = needCheck(); if (!ids) return;
        try { const r = await api('/admin/workspace/batch-toggle', { method:'POST', body: JSON.stringify({ student_ids: ids, upload_enabled: false }) }); toast(`已为 ${r.toggled} 名学生禁止上传`); loadWsTable(); } catch(e) { toast(e.message, 'error'); }
      };
      // 批量修改配额
      $('#ws-batch-quota').onclick = () => {
        const ids = needCheck(); if (!ids) return;
        modal('修改选中学生配额 (MB)', `<input id="ws-q-val" type="number" min="1" max="10000" value="50"/>`, async () => {
          const q = parseInt(document.getElementById('ws-q-val').value)||50;
          try { const r = await api('/admin/workspace/batch-toggle', { method:'POST', body: JSON.stringify({ student_ids: ids, quota_mb: q }) }); toast(`已为 ${r.toggled} 名学生设置配额 ${q} MB`); loadWsTable(); } catch(e) { toast(e.message, 'error'); }
        });
      };
      // 批量恢复默认
      $('#ws-batch-reset').onclick = async () => {
        const ids = needCheck(); if (!ids) return;
        confirmDlg(`确定恢复 ${ids.length} 名学生为全局默认设置？`, async () => {
          try { const r = await api('/admin/workspace/batch-reset', { method:'POST', body: JSON.stringify({ student_ids: ids }) }); toast(`已恢复 ${r.removed} 名学生`); loadWsTable(); } catch(e) { toast(e.message, 'error'); }
        });
      };
      // 批量删除
      $('#ws-batch-del').onclick = () => {
        const ids = needCheck(); if (!ids) return;
        confirmDlg(`确定删除 ${ids.length} 名学生的网盘数据吗？此操作不可恢复！`, async () => {
          try {
            const r = await api('/admin/workspace/batch-delete', { method:'POST', body: JSON.stringify({ student_ids: ids }) });
            toast(`已删除 ${r.deleted}/${r.total} 名学生网盘`);
            // 终审修复（P2-7）：已删除的学生从跨页勾选集合中清除，避免计数残留
            ids.forEach(id => wsSel.delete(id));
            loadWsTable();
          } catch(e) { toast(e.message, 'error'); }
        });
      };
      // 批量清理 AI 生成的媒体文件
      $('#ws-batch-cleanup-media').onclick = () => {
        const ids = needCheck(); if (!ids) return;
        confirmDlg(`将删除 ${ids.length} 名选中学生 <b>generated_images/</b> 和 <b>generated_audio/</b> 目录中的所有 AI 生成文件。<br><span style="color:#f59e0b;">⚠️ 只清理自动生成的图片和音频，不影响学生自行上传的文件；含 2 小时内新生成的文件（不区分保留期）。</span><br><br>确定继续？`, async () => {
          try {
            const r = await api('/admin/workspace/batch-cleanup-media', { method:'POST', body: JSON.stringify({ student_ids: ids }) });
            if (r.deleted_files === 0) return toast('未在 generated_images/ 或 generated_audio/ 目录下发现文件', 'info');
            toast(`已删除 ${r.deleted_files} 个 AI 生成文件（涉及 ${r.students_affected} 名学生），释放 ${r.total_size_mb} MB`);
            loadWsTable();
          } catch(e) { toast(e.message, 'error'); }
        }, { html: true });
      };
      // 查看网盘
      document.querySelectorAll('[data-ws-view]').forEach(b => b.onclick = () => {
        const stu = students.find(x => x.student_id === b.dataset.wsView);
        wsViewStudent(b.dataset.wsView, stu);
      });
    };

    // ── 分页加载：点击分页 / 切换班级时按需请求对应页（首屏仅第 1 页 65 条）──
    // 终审修复 P2-9：模块级请求序号——同 tab 内快速连续翻页时两个并发请求
    // 都可能写入（原仅 tab 级防护），后返回者覆盖先返回者造成"页码第 2 页、
    // 内容已是第 3 页"的错位；序号校验丢弃过期响应（与 loadGen 模式一致）
    let wsSeq = 0;
    const loadWsTable = async () => {
      const seq = ++wsSeq;
      const wrap = $('#ws-table-wrap');
      if (wrap) wrap.innerHTML = '<p style="color:#6b7280;padding:12px;">加载中…</p>';
      try {
        const q = `page=${_wsState.page}&page_size=${WS_PAGE_SIZE}` + (_wsState.classId ? `&class_id=${_wsState.classId}` : '');
        const res = await api('/admin/workspace/students?' + q);
        if (seq !== wsSeq || _adminTabGen !== myGen) return;
        const items = res.items || res;
        if (wrap) wrap.innerHTML = renderTable(items);
        const pagerEl = $('#ws-pager');
        if (pagerEl) pagerEl.innerHTML = renderPager(res.total || items.length, _wsState.page);
        bindTableEvents(items);
        // 分页按钮事件
        const prevBtn = $('#ws-page-prev');
        if (prevBtn) prevBtn.onclick = () => { _wsState.page = Math.max(1, _wsState.page - 1); loadWsTable(); };
        const nextBtn = $('#ws-page-next');
        if (nextBtn) nextBtn.onclick = () => { _wsState.page += 1; loadWsTable(); };
      } catch(e) {
        if (wrap) wrap.innerHTML = `<p style="color:#ef4444;">${escapeHtml(e.message)}</p>`;
      }
    };

    window._wsFilter = (cid) => {
      // 切换班级：重置到第 1 页再加载
      _wsState.classId = cid || '';
      _wsState.page = 1;
      loadWsTable();
    };
    // 终审修复（P2-4）：删除死代码——window._wsGoto（全库无引用）与首屏
    // 冗余的分页按钮绑定（loadWsTable 内每次加载已重新绑定，此处重复绑定
    // 同按钮 onclick 属无用功）。bindTableEvents(allStudents) 保留——首屏
    // 表格由 c.innerHTML 直接渲染（未走 loadWsTable），依赖它绑定行事件。
    bindTableEvents(allStudents);

    // 全局设置修改成功后即时更新页面显示（修复：原实现只刷新学生表格，
    // 顶部"自动清理/配额/开关"等 stat-card 与按钮文字不更新，始终显示旧值）
    const updateWsSettingsUI = (s) => {
      const setText = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
      setText('ws-stat-enabled', s.enabled ? '✅ 已开启' : '⛔ 已关闭');
      setText('ws-stat-quota', `${s.default_quota_mb} MB`);
      setText('ws-stat-upload', s.upload_enabled ? '✅ 允许' : '⛔ 禁止');
      setText('ws-stat-cleanup', `${s.auto_cleanup_enabled ? '✅ 已开启' : '⛔ 已关闭'} · ${s.auto_cleanup_days} 天`);
      const tgl = $('#ws-toggle'); if (tgl) tgl.textContent = s.enabled ? '关闭默认' : '开启默认';
      const utgl = $('#ws-upload-toggle'); if (utgl) utgl.textContent = s.upload_enabled ? '禁止默认上传' : '允许默认上传';
      const ctgl = $('#ws-cleanup-toggle');
      if (ctgl) {
        ctgl.textContent = s.auto_cleanup_enabled ? '🔴 关闭周期自动清理' : '🟢 开启周期自动清理';
        ctgl.style.background = s.auto_cleanup_enabled ? '#dcfce7' : '#fee2e2';
        ctgl.style.color = s.auto_cleanup_enabled ? '#166534' : '#991b1b';
      }
    };
    $('#ws-toggle').onclick = async () => {
      try {
        await api('/admin/workspace/settings', { method:'PUT', body: JSON.stringify({ enabled: !settings.enabled }) });
        settings.enabled = !settings.enabled;  // const 对象原地改属性（不能重新赋值）
        toast('已更新'); updateWsSettingsUI(settings);
      } catch(e) { toast(e.message || '操作失败', 'error'); }
    };
    $('#ws-upload-toggle').onclick = async () => {
      try {
        await api('/admin/workspace/settings', { method:'PUT', body: JSON.stringify({ upload_enabled: !settings.upload_enabled }) });
        settings.upload_enabled = !settings.upload_enabled;
        toast('已更新'); updateWsSettingsUI(settings);
      } catch(e) { toast(e.message || '操作失败', 'error'); }
    };
    $('#ws-quota-set').onclick = () => {
      modal('修改配额 (MB)', `<input id="ws-q" type="number" value="${settings.default_quota_mb}" min="1" max="10000"/>`, async () => {
        try {
          const v = parseInt($('#ws-q').value) || settings.default_quota_mb;
          await api('/admin/workspace/settings', { method:'PUT', body: JSON.stringify({ default_quota_mb: v }) });
          settings.default_quota_mb = v;
          toast('已更新'); updateWsSettingsUI(settings);
        } catch(e) { toast(e.message || '操作失败', 'error'); }
      });
    };
    $('#ws-cleanup-days').onclick = () => {
      modal('清理周期 (天)', `<input id="ws-d" type="number" value="${settings.auto_cleanup_days}" min="1" max="3650"/>`, async () => {
        try {
          const v = parseInt($('#ws-d').value) || settings.auto_cleanup_days;
          await api('/admin/workspace/settings', { method:'PUT', body: JSON.stringify({ auto_cleanup_days: v }) });
          settings.auto_cleanup_days = v;
          toast('已更新'); updateWsSettingsUI(settings);
        } catch(e) { toast(e.message || '操作失败', 'error'); }
      });
    };
    $('#ws-cleanup-toggle').onclick = () => {
      const target = !settings.auto_cleanup_enabled;
      const doToggle = async () => {
        try {
          await api('/admin/workspace/settings', { method:'PUT', body: JSON.stringify({ auto_cleanup_enabled: target }) });
          settings.auto_cleanup_enabled = target;
          toast(target ? '已开启周期自动清理' : '已关闭周期自动清理'); updateWsSettingsUI(settings);
        } catch(e) { toast(e.message || '操作失败', 'error'); }
      };
      if (!target) { doToggle(); return; }
      confirmDlg(`开启后，系统将每 6 小时自动删除学生网盘中超过 <b>${settings.auto_cleanup_days}</b> 天未修改的文件（作业/教师资源库除外）。<br><br>⚠️ 学生自建项目与笔记也会被清理，请先在「🔍 预览清理」中确认范围，确定开启？`, doToggle, { html: true });
    };
    $('#ws-preview-cleanup').onclick = async () => {
      // 终审修复：补 try/catch——原实现裸 await，失败时无 toast 无反馈，
      // 仅控制台报 unhandled rejection（与下方立即清理按钮行为不一致）
      let r;
      try { r = await api('/admin/workspace/cleanup/preview', { method:'POST' }); }
      catch(e) { toast(e.message || '操作失败', 'error'); return; }
      modal('清理预览', `<p>将清理 <b>${r.files_count}</b> 个文件，共 <b>${r.total_size_mb}</b> MB</p>
        <div style="max-height:300px;overflow:auto;font-size:12px;color:#6b7280;">${r.files.map(f=>'<div>'+escapeHtml(f)+'</div>').join('')||'无文件需清理'}</div>`, ()=>{}, {okText:'关闭'});
    };
    $('#ws-cleanup').onclick = async () => {
      // 终审修复：危险批量删除先预览规模再确认（此前裸执行，与其他删除类
      // 操作均有确认框的行为不一致，误点即批量删除超期文件）
      let r;
      try { r = await api('/admin/workspace/cleanup/preview', { method:'POST' }); }
      catch(e) { toast(e.message || '操作失败', 'error'); return; }
      confirmDlg(`将立即清理 <b>${r.files_count}</b> 个超期文件，释放 <b>${r.total_size_mb}</b> MB，此操作不可撤销，确定继续？`, async () => {
        try {
          const r2 = await api('/admin/workspace/cleanup', { method:'POST' });
          toast(`已清理 ${r2.files_count} 个文件，释放 ${r2.total_size_mb} MB`);
        } catch(e) { toast(e.message || '操作失败', 'error'); }
      }, { html: true });
    };
    $('#ws-teacher-files').onclick = () => showTeacherFilesModal();
    $('#ws-distribute').onclick = () => showDistributeModal(settings, classes);
  } catch (e) { clearTimeout(slowTimer); c.innerHTML = `<p style="color:#ef4444;">${escapeHtml(e.message)}</p>`; }
}

async function showTeacherFilesModal() {
  let teacherFiles = [];
  let currentPath = '';
  let cachedTree = null;

  try {
    cachedTree = await api('/admin/workspace/teacher-files');
    teacherFiles = cachedTree;
  } catch (e) {
    toast('加载教师资源库失败: ' + e.message, 'error');
    return;
  }

  const fmtSize = (bytes) => {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
  };

  const iconFor = (name, isDir) => {
    if (isDir) return '📁';
    const ext = (name || '').split('.').pop().toLowerCase();
    const map = { py: '🐍', pyw: '🐍', js: '🟨', mjs: '🟨', cjs: '🟨', ts: '🔷', tsx: '🔷', java: '☕', cpp: '⚙️', c: '⚙️', cc: '⚙️', cxx: '⚙️', h: '⚙️', hpp: '⚙️', go: '🔵', rs: '🦀', rb: '💎', php: '🐘', swift: '🍎', kt: '🅱️', scala: '🔴', lua: '🌙', r: '📊', sql: '🗄️', json: '📋', md: '📝', markdown: '📝', txt: '📄', ipynb: '📓', csv: '📊', tsv: '📊', xml: '📰', yml: '⚙️', yaml: '⚙️', toml: '⚙️', cfg: '⚙️', ini: '⚙️', conf: '⚙️', env: '⚙️', properties: '⚙️', html: '🌐', htm: '🌐', css: '🎨', scss: '🎨', sass: '🎨', less: '🎨', vue: '💚', jsx: '⚛️', svelte: '🧡', sh: '💻', bash: '💻', zsh: '💻', bat: '💻', cmd: '💻', ps1: '💻', png: '🖼️', jpg: '🖼️', jpeg: '🖼️', gif: '🖼️', svg: '🖼️', bmp: '🖼️', webp: '🖼️', ico: '🖼️', pdf: '📕', xlsx: '📊', xls: '📊', doc: '📄', docx: '📄', ppt: '📽️', pptx: '📽️', ofd: '📕', zip: '📦', tar: '📦', gz: '📦', rar: '📦', '7z': '📦', mp3: '🎵', wav: '🎵', ogg: '🎵', flac: '🎵', aac: '🎵', m4a: '🎵', wma: '🎵', mp4: '🎬', avi: '🎬', mov: '🎬', mkv: '🎬', flv: '🎬', webm: '🎬', wmv: '🎬', exe: '⚙️', dll: '⚙️', so: '⚙️', dylib: '⚙️', apk: '📱', ipa: '📱', iso: '💿', dmg: '💿', img: '💿', db: '🗄️', sqlite: '🗄️', mdb: '🗄️', accdb: '🗄️', dockerfile: '🐳', make: '🔧', mk: '🔧', cmake: '🔧', gradle: '🔧', log: '📋', bin: '📄', dat: '📄' };
    return map[ext] || '📄';
  };

  const buildBreadcrumb = (cwd) => {
    if (!cwd) return '<span style="color:#6b7280;">📁 根目录</span>';
    const parts = cwd.split('/');
    let html = '<span style="cursor:pointer;color:#3b82f6;" data-nav="">📁 根目录</span>';
    let accum = '';
    parts.forEach((p, i) => {
      accum += (accum ? '/' : '') + p;
      html += ` <span style="color:#9ca3af;">/</span> <span style="cursor:pointer;color:#3b82f6;" data-nav="${escapeHtml(accum)}">${escapeHtml(p)}</span>`;
    });
    return html;
  };

  const renderList = (items) => {
    if (!items || items.length === 0) return '<div style="color:#9ca3af;padding:40px 20px;text-align:center;"><div style="font-size:32px;margin-bottom:8px;">📂</div><div style="font-size:13px;">空目录</div><div style="font-size:11px;margin-top:4px;">点击上方按钮上传文件或创建目录</div></div>';
    let h = '<div style="font-size:11px;color:#9ca3af;padding:6px 8px;border-bottom:1px solid #e5e7eb;display:flex;align-items:center;"><span style="width:28px;"></span><span style="flex:1;">名称</span><span style="width:70px;text-align:right;">大小</span><span style="width:80px;text-align:center;">操作</span></div>';
    items.forEach(item => {
      const isDir = item.type === 'dir';
      const icon = iconFor(item.name, isDir);
      const fp = currentPath ? currentPath + '/' + item.name : item.name;
      // 终审十八批（P2）：⬇ 仅文件行渲染——teacher-raw 对目录 404，
      // 目录行点击必报「下载失败」；目录暂无打包接口，隐藏按钮
      const dlBtn = isDir ? '' : `<button class="btn btn-sm" style="font-size:10px;padding:2px 6px;background:#eff6ff;border:1px solid #93c5fd;color:#2563eb;border-radius:4px;" data-dl="${escapeHtml(fp)}" title="下载">⬇</button>`;
      h += `<div style="display:flex;align-items:center;padding:6px 8px;border-bottom:1px solid #f3f4f6;cursor:pointer;font-size:13px;transition:background .15s;border-radius:4px;" data-path="${escapeHtml(fp)}" data-type="${item.type}" onmouseover="this.style.background='#f0f4ff'" onmouseout="this.style.background=''">
        <span style="width:28px;font-size:16px;">${icon}</span>
        <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;${isDir?'font-weight:600;color:#1e40af;':''}">${escapeHtml(item.name)}</span>
        <span style="width:70px;text-align:right;font-size:11px;color:#9ca3af;">${isDir ? '文件夹' : fmtSize(item.size)}</span>
        <span style="width:80px;text-align:center;display:flex;gap:3px;justify-content:center;" onclick="event.stopPropagation();">
          ${dlBtn}
          <button class="btn btn-sm" style="font-size:10px;padding:2px 6px;background:#fefce8;border:1px solid #fde68a;color:#92400e;border-radius:4px;" data-rn="${escapeHtml(fp)}" title="重命名">✏️</button>
          <button class="btn btn-sm" style="font-size:10px;padding:2px 6px;background:#fef2f2;border:1px solid #fecaca;color:#dc2626;border-radius:4px;" data-del="${escapeHtml(fp)}" title="删除">✕</button>
        </span>
      </div>`;
    });
    return h;
  };

  // 全屏预览 overlay：教师资源库弹窗级联在 modal-root 上，用 modal() 再开预览会
  // 整体替换并销毁父弹窗（终审十七批 P1 已论证此问题），故预览一律用独立 body 级
  // overlay（与网盘管理详情页 JitViewer overlay 同款），不依赖 modal-root。
  // 终审十八批（P1）：打开期间挂起底层 modal 的 Esc（modal() 暴露的
  // _setEscSuspended），否则一次 Esc 同时销毁 overlay 与资源库弹窗，用户丢失
  // 浏览位置；计数器保证多层 overlay 叠放时按序恢复。z-index 降至 9600——
  // 低于 #toast-wrap（9999），预览期间的提示不被遮罩压暗。
  let _tfOverlaySeq = 0;
  let _tfOverlayOpenCount = 0;
  const _setRootEscSuspended = (b) => {
    const root = $('#modal-root');
    if (root && typeof root._setEscSuspended === 'function') root._setEscSuspended(b);
  };
  const openTfOverlay = (title, bodyHtml, onClose) => {
    const overlayId = 'tf-preview-' + (++_tfOverlaySeq);
    const overlay = document.createElement('div');
    overlay.id = overlayId;
    overlay.style.cssText = 'position:fixed;inset:0;z-index:9600;background:rgba(0,0,0,.5);display:flex;align-items:center;justify-content:center;';
    overlay.innerHTML = `<div style="position:relative;width:85vw;height:85vh;background:#fff;border-radius:8px;box-shadow:0 8px 32px rgba(0,0,0,.2);display:flex;flex-direction:column;overflow:hidden;">
      <div style="display:flex;align-items:center;justify-content:space-between;padding:10px 16px;border-bottom:1px solid #e5e7eb;flex-shrink:0;">
        <h3 style="margin:0;font-size:14px;">预览: ${escapeHtml(title)}</h3>
        <button id="${overlayId}-close" style="background:none;border:none;font-size:20px;cursor:pointer;color:#6b7280;padding:4px 8px;">✕</button>
      </div>
      <div id="${overlayId}-body" style="flex:1;min-height:0;position:relative;"></div>
    </div>`;
    document.body.appendChild(overlay);
    if (++_tfOverlayOpenCount === 1) _setRootEscSuspended(true);
    const escHandler = (e) => { if (e.key === 'Escape') close(); };
    const close = () => {
      document.removeEventListener('keydown', escHandler);
      overlay.remove();
      if (--_tfOverlayOpenCount === 0) _setRootEscSuspended(false);
      if (onClose) onClose();
    };
    document.getElementById(`${overlayId}-close`).onclick = close;
    overlay.onclick = (e) => { if (e.target === overlay) close(); };
    document.addEventListener('keydown', escHandler);
    const bodyEl = document.getElementById(`${overlayId}-body`);
    bodyEl.innerHTML = bodyHtml;
    return { bodyEl, close };
  };

  const loadDir = () => {
    // 终审十七批（P1）：嵌套弹窗（重命名/删除/新建目录）会整体替换 #modal-root、
    // 销毁本弹窗 DOM——重建完成前元素可能不存在，直接返回避免 TypeError
    if (!$('#tf-list') || !$('#tf-breadcrumb') || !$('#tf-goback')) return;
    let items = cachedTree;
    if (currentPath) {
      const parts = currentPath.split('/');
      for (const p of parts) {
        const found = items.find(x => x.name === p && x.type === 'dir');
        items = found ? (found.children || []) : [];
        if (!items.length) break;
      }
    }
    $('#tf-goback').style.display = currentPath ? '' : 'none';
    $('#tf-breadcrumb').innerHTML = buildBreadcrumb(currentPath);
    $('#tf-list').innerHTML = renderList(items);

    $('#tf-breadcrumb').querySelectorAll('[data-nav]').forEach(el => {
      el.onclick = () => { currentPath = el.dataset.nav; loadDir(); };
    });
    $('#tf-list').querySelectorAll('[data-path]').forEach(row => {
      row.onclick = async () => {
        const p = row.dataset.path, t = row.dataset.type;
        if (t === 'dir') { currentPath = p; loadDir(); return; }
        // 教师资源库文件行点击 → 在线预览（与网盘管理详情页 bindWsEvents 对齐，
        // 文件内容统一走 teacher-raw 接口；本弹窗级联在 modal-root 上，预览用
        // openTfOverlay 而非 modal()，避免销毁父弹窗）
        const ext = (p || '').split('.').pop().toLowerCase();
        const filename = p.split('/').pop();
        const tfUrl = (q) => `/admin/workspace/teacher-raw?path=${encodeURIComponent(q)}`;
        // PPTist 预览 .pptx — 先获取 Blob 创建 blob URL（PPTist 内部 fetch 无 auth）
        if (ext === 'pptx') {
          try {
            const resp = await fetch(tfUrl(p), { headers: { Authorization: `Bearer ${State.token}` } });
            if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
            const blob = await resp.blob();
            const blobUrl = URL.createObjectURL(blob);
            const viewerId = 'pptist-tf-' + Date.now();
            let _cleaned = false;
            const onMsg = (e) => {
              if (e.origin !== window.location.origin) return;
              if (e.data.source === 'pptist-embed' && e.data.action === 'ready') {
                window.removeEventListener('message', onMsg);
                const iframe = document.getElementById(`${viewerId}-iframe`);
                if (iframe) {
                  try { iframe.contentWindow.postMessage({ source: 'pptist-host', action: 'loadPPTX', url: blobUrl, filename }, window.location.origin); }
                  catch (err) { console.error('PPTist loadPPTX error:', err); }
                }
              }
              // 终审十八批（P3）：解析失败静默白屏——补 error 分支提示
              if (e.data.source === 'pptist-embed' && e.data.action === 'error') {
                toast('PPTX 解析失败：文件可能损坏或格式不受支持，请下载后本地打开', 'error');
              }
            };
            window.addEventListener('message', onMsg);
            openTfOverlay(filename, `
              <div id="${viewerId}" style="width:100%;height:100%;display:flex;flex-direction:column;">
                <iframe id="${viewerId}-iframe" src="/pptist/index.html?mode=embed&submode=preview" style="width:100%;height:100%;border:none;border-radius:4px;"></iframe>
              </div>`, () => {
              if (_cleaned) return; _cleaned = true;
              window.removeEventListener('message', onMsg);
              // PPTist iframe 异步拉取可能尚未完成，立即 revoke 会白屏；3 秒后释放
              setTimeout(() => URL.revokeObjectURL(blobUrl), 3000);
            });
          } catch (e) { toast('PPTX 加载失败: ' + (e.message || '未知错误'), 'error'); }
          return;
        }
        // JitViewer 支持的文档格式（管理端页面从未预载 SDK，先按需加载）
        const jitExts = ['pdf','docx','xlsx','ofd','txt','md','markdown','csv'];
        if (jitExts.includes(ext)) await loadJitViewer();
        // 浏览器原生预览格式
        const nativeExts = ['png','jpg','jpeg','gif','svg','webp','bmp','ico','mp3','wav','ogg','flac','aac','mp4','webm','mov','avi','mkv','html','htm'];
        if (jitExts.includes(ext) && window.JitViewer) {
          let jitViewer = null;
          const ctx = openTfOverlay(filename, '', () => {
            // 关闭时销毁 JitViewer 实例（释放内部 Vue 应用/轮询定时器）
            try { if (jitViewer && typeof jitViewer.destroy === 'function') jitViewer.destroy(); } catch (e) {}
            jitViewer = null;
          });
          fetch(tfUrl(p), { headers: { Authorization: `Bearer ${State.token}` } })
            // 终审十八批（P2）：补 resp.ok 校验与 onError——文件被删/改名、
            // token 过期（401）时错误响应体此前会被直接包成 File 喂给
            // JitViewer，解析失败且无 onError 回调，面板静默空白
            .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.blob(); })
            .then(b => {
              const f = new File([b], filename);
              if (!ctx.bodyEl.isConnected) return;
              const v = JitViewer.createViewer({ target: ctx.bodyEl, file: f, filename, toolbar: true, theme: 'light', width: '100%', height: '100%', onError: (err) => _jitViewerOnError(err) });
              if (v) { jitViewer = v; v.mount(); }
            })
            .catch(() => { if (ctx.bodyEl.isConnected) ctx.bodyEl.innerHTML = '<p style="color:#ef4444;text-align:center;padding:40px;">加载失败</p>'; });
          return;
        }
        if (nativeExts.includes(ext)) {
          // 通过 teacher-raw fetch 为 blob URL（<audio>/<video>/<img> 无法携带 auth header）
          try {
            const resp = await fetch(tfUrl(p), { headers: { Authorization: `Bearer ${State.token}` } });
            if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
            const blob = await resp.blob();
            const blobUrl = URL.createObjectURL(blob);
            const ctx = openTfOverlay(filename, '', () => URL.revokeObjectURL(blobUrl));
            if (['mp3','wav','ogg','flac','aac'].includes(ext)) {
              ctx.bodyEl.innerHTML = `<div style="display:flex;align-items:center;justify-content:center;height:100%;"><audio controls autoplay style="width:80%;"><source src="${blobUrl}" type="audio/${ext}"></audio></div>`;
            } else if (['mp4','webm','mov','avi','mkv'].includes(ext)) {
              ctx.bodyEl.innerHTML = `<div style="display:flex;align-items:center;justify-content:center;height:100%;"><video controls autoplay style="max-width:100%;max-height:100%;"><source src="${blobUrl}" type="video/${ext}"></video></div>`;
            } else if (['html','htm'].includes(ext)) {
              // 单独 fetch 文本；sandbox="" 隔离脚本/表单，防资源库 HTML 越权
              const htmlResp = await fetch(tfUrl(p), { headers: { Authorization: `Bearer ${State.token}` } });
              const htmlText = await htmlResp.text();
              const safeDoc = htmlText.replace(/&/g, '&amp;').replace(/"/g, '&quot;');
              ctx.bodyEl.innerHTML = `<iframe sandbox="" srcdoc="${safeDoc}" style="width:100%;height:100%;border:none;border-radius:6px;"></iframe>`;
            } else {
              ctx.bodyEl.innerHTML = `<div style="text-align:center;display:flex;align-items:center;justify-content:center;height:100%;"><img src="${blobUrl}" style="max-width:100%;max-height:100%;object-fit:contain;" /></div>`;
            }
            return;
          } catch (e) { toast('预览失败: ' + (e.message || '未知错误'), 'error'); return; }
        }
        // 文本/代码类 → 鉴权拉取内容后只读高亮预览（jitExts 已含 txt/md/csv，此处覆盖其余）
        const textExts = ['py','pyw','js','mjs','cjs','ts','tsx','jsx','java','c','h','cpp','cc','cxx','hpp','hh','cs','go','rs','rb','php','swift','kt','kts','scala','lua','r','sql','json','xml','yaml','yml','toml','ini','cfg','conf','sh','bash','zsh','ps1','bat','cmd','vue','svelte','less','scss','sass','log','text','properties','gradle','dockerfile','makefile','env','gitignore'];
        if (textExts.includes(ext)) {
          try {
            const resp = await fetch(tfUrl(p), { headers: { Authorization: `Bearer ${State.token}` } });
            if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
            const text = await resp.text();
            let body;
            if (window.hljs && text.length <= 200 * 1024) {
              try { body = hljs.highlightAuto(text).value; }
              catch { body = escapeHtml(text); }
            } else {
              body = escapeHtml(text);
            }
            openTfOverlay(filename, `<pre style="margin:0;height:100%;overflow:auto;background:#282c34;border-radius:6px;padding:14px;box-sizing:border-box;"><code class="hljs" style="font-family:Consolas,'Courier New',monospace;font-size:13px;line-height:1.6;white-space:pre;background:transparent;">${body}</code></pre>`);
            return;
          } catch (e) { toast('预览失败: ' + (e.message || '未知错误'), 'error'); return; }
        }
        // 其他（二进制等）格式 → 提示下载（行内 ⬇ 按钮）
        toast(`「${escapeHtml(ext)}」格式暂不支持在线预览，请点击行内 ⬇ 按钮下载后查看`, 'info');
      };
    });
    // 行内「下载」按钮：teacher-raw 带鉴权头 fetch（window.open 不带 token 会 401）
    $('#tf-list').querySelectorAll('[data-dl]').forEach(b => {
      b.onclick = async (e) => {
        e.stopPropagation();
        const p = b.dataset.dl;
        try {
          const resp = await fetch(`/admin/workspace/teacher-raw?path=${encodeURIComponent(p)}`, { headers: { Authorization: `Bearer ${State.token}` } });
          if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
          const blob = await resp.blob();
          const blobUrl = URL.createObjectURL(blob);
          const a = document.createElement('a');
          a.href = blobUrl; a.download = p.split('/').pop();
          document.body.appendChild(a); a.click();
          setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(blobUrl); }, 1000);
        } catch (e) { toast('下载失败: ' + (e.message || '未知错误'), 'error'); }
      };
    });
    $('#tf-list').querySelectorAll('[data-rn]').forEach(b => {
      b.onclick = () => {
        const p = b.dataset.rn;
        const oldName = p.split('/').pop();
        modal('重命名', `<div class="form-group"><label>新名称</label><input id="tf-rn-name" value="${escapeHtml(oldName)}" /></div>`, async () => {
          const nn = $('#tf-rn-name').value.trim();
          if (!nn || nn === oldName) { return false; }
          try {
            await api('/admin/workspace/teacher-rename', { method: 'POST', body: JSON.stringify({ path: p, new_name: nn }) });
            toast('已重命名');
            cachedTree = await api('/admin/workspace/teacher-files');
            // 终审十七批（P1）：嵌套 modal 已把本弹窗 DOM 整体替换销毁，
            // loadDir() 对已销毁元素赋值抛 TypeError（英文异常 toast、确认框
            // 停留不关、列表消失）。改为重入式重建父弹窗——保留 currentPath
            // 状态，用户停留在原目录看到最新列表。
            renderTeacherFilesModal();
            return false;  // 跳过外层 closeModal 清空新弹窗
          } catch (e) { toast(e.message, 'error'); return false; }
        });
      };
    });
    $('#tf-list').querySelectorAll('[data-del]').forEach(b => {
      b.onclick = () => {
        const p = b.dataset.del;
        confirmDlg(`确定删除 "${p}"？此操作不可恢复。`, async () => {
          try {
            await api('/admin/workspace/teacher-delete', { method: 'POST', body: JSON.stringify({ path: p }) });
            toast('已删除');
            cachedTree = await api('/admin/workspace/teacher-files');
            renderTeacherFilesModal();  // 终审十七批（P1）：同上——重建父弹窗
            return false;
          } catch (e) { toast(e.message, 'error'); return false; }
        });
      };
    });
  };

  // 终审十七批（P1）：弹窗创建与事件绑定封装为可重入函数——嵌套弹窗
  // （新建目录/重命名/删除确认）会整体替换 #modal-root 销毁本弹窗，
  // 操作成功后重建父弹窗（保留 currentPath/cachedTree，不回根目录）。
  const renderTeacherFilesModal = () => {
    modal('📚 教师资源库管理', `
      <div style="display:flex;gap:8px;margin-bottom:8px;flex-wrap:wrap;">
        <button class="btn btn-sm" id="tf-new-dir" style="background:#fef9e7;border:1px solid #e5c07b;color:#8b6914;border-radius:6px;font-size:12px;padding:4px 10px;">📁 新建目录</button>
        <button class="btn btn-sm" id="tf-upload" style="background:#eff6ff;border:1px solid #93c5fd;color:#2563eb;border-radius:6px;font-size:12px;padding:4px 10px;">📤 上传</button>
        <input type="file" id="tf-upload-input" style="display:none;" multiple />
        <button class="btn btn-sm" id="tf-goback" style="margin-left:auto;display:none;background:#3b82f6;border:1px solid #2563eb;border-radius:6px;font-size:12px;padding:4px 10px;color:#fff;">⬆ 上级</button>
      </div>
      <div id="tf-breadcrumb" style="font-size:12px;padding:4px 0;margin-bottom:8px;"></div>
      <div id="tf-list" style="max-height:400px;overflow:auto;padding:4px 8px;border:1px solid #e5e7eb;border-radius:6px;background:#fafafa;"></div>
      <div style="font-size:11px;color:#9ca3af;margin-top:8px;">💡 教师资源库中的文件可通过"下发文件"功能批量发送到学生网盘</div>
    `, null, { width: '600px', hideCancel: true, okText: '关闭' });

    loadDir();

    $('#tf-goback').onclick = () => {
      const parts = currentPath.split('/');
      parts.pop();
      currentPath = parts.join('/');
      loadDir();
    };
    $('#tf-new-dir').onclick = () => {
      const basePath = currentPath;
      modal('新建目录' + (basePath ? `（在 ${basePath}/ 下）` : ''), `<div class="form-group"><label>目录名</label><input id="tf-dir-name" placeholder="例如 课件、实验素材" /></div>`, async () => {
        const name = $('#tf-dir-name').value.trim();
        if (!name) { toast('请输入目录名', 'warn'); return false; }
        const p = basePath ? basePath + '/' + name : name;
        try {
          await api('/admin/workspace/teacher-mkdir', { method: 'POST', body: JSON.stringify({ path: p }) });
          toast('已创建');
          cachedTree = await api('/admin/workspace/teacher-files');
          renderTeacherFilesModal();  // 终审十七批（P1）：重建父弹窗（原 loadDir 访问已销毁 DOM）
          return false;
        } catch (e) { toast(e.message, 'error'); return false; }
      });
    };
    $('#tf-upload').onclick = () => $('#tf-upload-input').click();
    $('#tf-upload-input').onchange = async () => {
      const files = $('#tf-upload-input').files;
      if (!files.length) return;
      let uploaded = 0, failed = 0;
      const basePath = currentPath;
      for (const file of files) {
        try {
          await uploadFile('/admin/workspace/teacher-upload?path=' + encodeURIComponent(basePath), file);
          uploaded++;
        } catch (e) { failed++; }
      }
      $('#tf-upload-input').value = '';
      if (uploaded > 0) {
        toast(`成功上传 ${uploaded} 个文件` + (failed ? `，${failed} 个失败` : ''));
        // 终审十八批（P3）：刷新兜底——原裸 await 失败时 unhandled rejection，
        // 文件已传成功但列表不刷新、无任何提示
        try {
          cachedTree = await api('/admin/workspace/teacher-files');
        } catch (e) { toast('列表刷新失败: ' + (e.message || '未知错误') + '，请重开弹窗查看', 'warn'); return; }
        loadDir();  // 上传走原生 file input，不销毁父弹窗，局部刷新即可
      } else {
        toast('上传失败', 'error');
      }
    };
  };

  renderTeacherFilesModal();
}

async function showDistributeModal(settings, classes) {
  let teacherFiles = [];
  let selectedPaths = [];
  let selectedStudentIds = [];
  let selectedClassIds = [];
  let targetMode = 'class';

  try {
    teacherFiles = await api('/admin/workspace/teacher-files');
  } catch (e) {
    toast('加载教师资源库失败: ' + e.message, 'error');
    return;
  }
  // 下发文件弹窗需要完整学生列表：此处单独拉取全量（列表页已改为 65 条分页，不再持有全量）
  let allStudents = [];
  try {
    const res = await api('/admin/workspace/students?page_size=2000');
    allStudents = res.items || res;
  } catch (e) {
    toast('加载学生列表失败: ' + e.message, 'error');
    return;
  }

  const renderTeacherTree = (items, prefix = '', depth = 0) => {
    let html = '';
    for (const item of items) {
      const fp = prefix ? prefix + '/' + item.name : item.name;
      const checked = selectedPaths.includes(fp);
      if (item.type === 'dir') {
        html += `<div style="padding-left:${depth * 16}px;">
          <div style="display:flex;align-items:center;gap:6px;padding:4px 0;cursor:pointer;" data-toggle-dir="${escapeHtml(fp)}">
            <input type="checkbox" class="dist-file-cb" value="${escapeHtml(fp)}" ${checked ? 'checked' : ''} style="accent-color:#4f46e5;cursor:pointer;" />
            <span style="font-size:13px;">📁 ${escapeHtml(item.name)}</span>
          </div>
          <div class="dist-dir-children" data-dir-path="${escapeHtml(fp)}" style="display:none;"></div>
        </div>`;
      } else {
        html += `<div style="padding-left:${depth * 16}px;display:flex;align-items:center;gap:6px;padding:4px 0;">
          <input type="checkbox" class="dist-file-cb" value="${escapeHtml(fp)}" ${checked ? 'checked' : ''} style="accent-color:#4f46e5;cursor:pointer;" />
          <span style="font-size:13px;">📄 ${escapeHtml(item.name)}</span>
          <span style="font-size:10px;color:#9ca3af;">${fmtSize2(item.size)}</span>
        </div>`;
      }
    }
    return html;
  };

  const findDirInTree = (items, path) => {
    const parts = path.split('/');
    let current = items;
    let node = null;
    for (let i = 0; i < parts.length; i++) {
      node = current.find(x => x.name === parts[i] && x.type === 'dir');
      if (!node || !node.children) return null;
      current = node.children;
    }
    return node;
  };

  // 修复：通过资源库树判断选中路径的类型——目录显 📁，其余一律视为文件，
  // 避免无扩展名文件（README、Makefile 等）被旧逻辑 `!f.includes('.')` 误判为文件夹
  const pathTypeInTree = (path) => {
    if ((path || '').endsWith('/')) return 'dir';
    const parts = (path || '').split('/').filter(Boolean);
    let current = teacherFiles;
    for (let i = 0; i < parts.length; i++) {
      if (!Array.isArray(current)) return 'file';
      const node = current.find(x => x.name === parts[i]);
      if (!node) return 'file';
      if (node.type === 'dir') {
        if (i === parts.length - 1) return 'dir';
        current = node.children || [];
      } else {
        return 'file';
      }
    }
    return 'file';
  };

  const updateSelectedDisplay = () => {
    const el = document.getElementById('dist-selected-files');
    if (el) {
      if (selectedPaths.length === 0) {
        el.innerHTML = '<span style="color:#9ca3af;font-size:12px;">未选择文件</span>';
      } else {
        el.innerHTML = selectedPaths.map(f => `<span style="display:inline-flex;align-items:center;gap:4px;background:#eff6ff;padding:2px 8px;border-radius:4px;font-size:12px;margin:2px;">${pathTypeInTree(f) === 'dir' ? '📁' : '📄'} ${escapeHtml(f.split('/').pop())} <span style="cursor:pointer;color:#ef4444;" data-rm-path="${escapeHtml(f)}">✕</span></span>`).join('');
        document.querySelectorAll('[data-rm-path]').forEach(btn => {
          btn.onclick = () => {
            selectedPaths = selectedPaths.filter(p => p !== btn.dataset.rmPath);
            // 终审修复：遍历匹配而非 querySelector 拼接——路径含双引号/反斜杠
            // 时 CSS 选择器非法抛 SyntaxError（同 renderDistDialog 内已修的 8526 行）
            document.querySelectorAll('.dist-file-cb').forEach(cb => {
              if (cb.value === btn.dataset.rmPath) cb.checked = false;
            });
            updateSelectedDisplay();
          };
        });
      }
    }
  };

  const treeHtml = teacherFiles.length > 0 ? renderTeacherTree(teacherFiles) : '<p style="color:#9ca3af;font-size:13px;">资源库为空，请先上传文件</p>';
  const classOptions = classes.map(c => `<label style="display:flex;align-items:center;gap:6px;padding:3px 0;font-size:13px;cursor:pointer;"><input type="checkbox" class="dist-class-cb" value="${c.id}" style="accent-color:#4f46e5;" /> ${escapeHtml(c.class_name)}</label>`).join('');

  modal('📤 下发文件到学生网盘', `
    <div style="display:flex;gap:16px;margin-bottom:12px;">
      <div style="flex:1;border:1px solid #e5e7eb;border-radius:8px;padding:10px;background:#fafafa;max-height:280px;overflow:auto;">
        <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;">
          <span style="font-size:13px;font-weight:600;">📂 教师资源库</span>
          <div style="display:flex;gap:4px;">
            <button class="btn btn-sm" id="dist-upload-btn" style="font-size:11px;padding:2px 8px;">📤 上传</button>
            <button class="btn btn-sm" id="dist-mkdir-btn" style="font-size:11px;padding:2px 8px;">📁 新建目录</button>
            <input type="file" id="dist-upload-input" style="display:none;" multiple />
          </div>
        </div>
        <!-- 终审十七批（P2）：新建目录改行内表单——原实现打开嵌套 modal 的瞬间
             即整体替换 #modal-root、销毁本下发弹窗（已勾选文件/班级/学生/目录名
             全部丢失，嵌套确认后流程终止）。行内表单不触碰 #modal-root。 -->
        <div id="dist-mkdir-row" style="display:none;gap:4px;margin-bottom:6px;">
          <input id="dist-mkdir-name" placeholder="目录名，例如：课件" style="flex:1;font-size:12px;padding:3px 6px;border:1px solid #d1d5db;border-radius:4px;" maxlength="50" />
          <button class="btn btn-sm btn-primary" id="dist-mkdir-ok" style="font-size:11px;padding:2px 8px;">创建</button>
          <button class="btn btn-sm" id="dist-mkdir-cancel" style="font-size:11px;padding:2px 8px;">取消</button>
        </div>
        <div id="dist-teacher-tree">${treeHtml}</div>
      </div>
      <div style="flex:1;border:1px solid #e5e7eb;border-radius:8px;padding:10px;max-height:280px;overflow:auto;">
        <span style="font-size:13px;font-weight:600;">✅ 已选择文件 (${selectedPaths.length})</span>
        <div id="dist-selected-files" style="margin-top:6px;">${selectedPaths.length === 0 ? '<span style="color:#9ca3af;font-size:12px;">未选择文件</span>' : ''}</div>
      </div>
    </div>
    <div style="margin-bottom:12px;">
      <div class="form-group" style="margin-bottom:8px;">
        <label>下发到学生网盘的目录名</label>
        <input id="dist-dest-dir" value="下发资料" placeholder="例如：下发资料、课件、实验素材" style="width:100%;" />
      </div>
      <p style="font-size:11px;color:#9ca3af;margin:0;">💡 文件将保持原始名称复制到每位学生的网盘指定目录下。若目标已存在同名文件将跳过。</p>
    </div>
    <div style="margin-bottom:8px;">
      <div style="display:flex;gap:8px;margin-bottom:8px;">
        <button class="btn btn-sm ${targetMode === 'class' ? 'btn-primary' : ''}" id="dist-mode-class" style="font-size:11px;">按班级下发</button>
        <button class="btn btn-sm ${targetMode === 'student' ? 'btn-primary' : ''}" id="dist-mode-student" style="font-size:11px;">按学生下发</button>
      </div>
      <div id="dist-target-class" style="${targetMode !== 'class' ? 'display:none;' : ''}">
        <div style="max-height:150px;overflow:auto;border:1px solid #e5e7eb;border-radius:6px;padding:6px;">${classOptions || '<p style="color:#9ca3af;font-size:12px;">暂无班级</p>'}</div>
      </div>
      <div id="dist-target-student" style="${targetMode !== 'student' ? 'display:none;' : ''}">
        <div style="margin-bottom:6px;display:flex;gap:8px;align-items:center;">
          <select id="dist-stu-class-filter" style="font-size:12px;padding:4px 8px;border-radius:4px;border:1px solid #d1d5db;flex:1;">
            <option value="">全部班级（${allStudents.length}人）</option>
            ${classes.map(c => `<option value="${c.id}">${escapeHtml(c.class_name)}${c.student_count != null ? `（${c.student_count}人）` : ''}</option>`).join('')}
            <!-- 修复：班级人数按后端 student_count 字段显示（为空/未提供时不显示，
                 避免旧逻辑 c.student_count || 0 在后端未返回时误导性显示"0人"） -->
          </select>
          <button class="btn btn-sm" id="dist-stu-select-all" style="font-size:11px;padding:2px 8px;">全选</button>
          <button class="btn btn-sm" id="dist-stu-deselect-all" style="font-size:11px;padding:2px 8px;">取消</button>
        </div>
        <div id="dist-stu-list" style="max-height:200px;overflow:auto;border:1px solid #e5e7eb;border-radius:6px;padding:6px;">
          <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:2px 8px;">
          ${allStudents.map(s => `<label class="dist-stu-label" data-class-id="${escapeHtml(s.class_id)}" style="display:flex;align-items:center;gap:4px;font-size:12px;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;"><input type="checkbox" class="dist-stu-cb" value="${escapeHtml(s.student_id)}" style="accent-color:#4f46e5;flex-shrink:0;" /><span style="overflow:hidden;text-overflow:ellipsis;">${escapeHtml(s.name)}</span><span style="color:#9ca3af;font-size:10px;flex-shrink:0;">${escapeHtml(s.class_name || '')}</span></label>`).join('')}
          </div>
        </div>
      </div>
    </div>
  `, async () => {
    const destDir = document.getElementById('dist-dest-dir').value.trim() || '下发资料';
    if (selectedPaths.length === 0) {
      toast('请选择要下发的文件或文件夹', 'warn');
      return false;
    }
    try {
      let r;
      if (targetMode === 'class') {
        const cids = Array.from(document.querySelectorAll('.dist-class-cb:checked')).map(cb => cb.value);
        if (!cids.length) { toast('请选择目标班级', 'warn'); return false; }
        r = await api('/admin/workspace/distribute-by-class', { method: 'POST', body: JSON.stringify({ paths: selectedPaths, class_ids: cids, dest_dir: destDir }) });
      } else {
        const sids = Array.from(document.querySelectorAll('.dist-stu-cb:checked')).map(cb => cb.value);
        if (!sids.length) { toast('请选择目标学生', 'warn'); return false; }
        r = await api('/admin/workspace/distribute', { method: 'POST', body: JSON.stringify({ paths: selectedPaths, student_ids: sids, dest_dir: destDir }) });
      }
      if (r.failed > 0) {
        toast(`下发完成：成功 ${r.success} 人，失败 ${r.failed} 人`, 'warn');
      } else {
        toast(`已成功下发到 ${r.success} 名学生`);
      }
    } catch (e) { toast(e.message, 'error'); }
  }, { width: '750px' });

  const bindTeacherTreeEvents = () => {
    document.querySelectorAll('.dist-file-cb').forEach(cb => {
      cb.onchange = () => {
        if (cb.checked) {
          if (!selectedPaths.includes(cb.value)) selectedPaths.push(cb.value);
        } else {
          selectedPaths = selectedPaths.filter(p => p !== cb.value);
        }
        updateSelectedDisplay();
      };
    });
    document.querySelectorAll('[data-toggle-dir]').forEach(el => {
      el.onclick = (e) => {
        if (e.target.tagName === 'INPUT') return;
        const dirPath = el.dataset.toggleDir;
        // 终审修复（P2-3）：data-dir-path 写入时经 escapeHtml 实体化，含 & " 的
        // 目录名按原始值拼选择器匹配不到子容器——改按 dataset 值遍历匹配
        const childrenEl = Array.from(document.querySelectorAll('.dist-dir-children[data-dir-path]')).find(x => x.dataset.dirPath === dirPath);
        if (childrenEl) {
          if (childrenEl.style.display === 'none') {
            const dirItem = findDirInTree(teacherFiles, dirPath);
            if (dirItem && dirItem.children) {
              childrenEl.innerHTML = renderTeacherTree(dirItem.children, dirPath, dirPath.split('/').length);
              childrenEl.style.display = 'block';
              bindTeacherTreeEvents();
            }
          } else {
            childrenEl.style.display = 'none';
          }
        }
      };
    });
  };
  bindTeacherTreeEvents();

  const distUploadInput = document.getElementById('dist-upload-input');
  const distUploadBtn = document.getElementById('dist-upload-btn');
  if (distUploadBtn && distUploadInput) {
    distUploadBtn.onclick = () => distUploadInput.click();
    distUploadInput.onchange = async () => {
      const files = distUploadInput.files;
      if (!files.length) return;
      let uploaded = 0;
      for (const file of files) {
        try {
          await uploadFile('/admin/workspace/teacher-upload', file);
          uploaded++;
        } catch (e) { toast(`上传 ${file.name} 失败: ${e.message}`, 'error'); }
      }
      distUploadInput.value = '';
      if (uploaded > 0) {
        toast(`成功上传 ${uploaded} 个文件`);
        try {
          teacherFiles = await api('/admin/workspace/teacher-files');
          const treeEl = document.getElementById('dist-teacher-tree');
          if (treeEl) {
            treeEl.innerHTML = renderTeacherTree(teacherFiles);
            bindTeacherTreeEvents();
          }
        } catch (e) {}
      }
    };
  }
  const distMkdirBtn = document.getElementById('dist-mkdir-btn');
  if (distMkdirBtn) {
    // 终审十七批（P2）：行内表单替代嵌套 modal（原实现打开嵌套框即销毁下发弹窗本体）
    const mkdirRow = document.getElementById('dist-mkdir-row');
    const mkdirInput = document.getElementById('dist-mkdir-name');
    distMkdirBtn.onclick = () => {
      if (!mkdirRow || !mkdirInput) return;
      mkdirRow.style.display = 'flex';
      mkdirInput.value = '';
      mkdirInput.focus();
    };
    const mkdirCancel = document.getElementById('dist-mkdir-cancel');
    if (mkdirCancel) mkdirCancel.onclick = () => { mkdirRow.style.display = 'none'; };
    const mkdirOk = document.getElementById('dist-mkdir-ok');
    if (mkdirOk) mkdirOk.onclick = async () => {
      const name = (mkdirInput ? mkdirInput.value : '').trim();
      if (!name) return toast('请输入目录名', 'warn');
      try {
        await api('/admin/workspace/teacher-mkdir', { method: 'POST', body: JSON.stringify({ path: name }) });
        toast('已创建');
        mkdirRow.style.display = 'none';
        teacherFiles = await api('/admin/workspace/teacher-files');
        const treeEl = document.getElementById('dist-teacher-tree');
        if (treeEl) { treeEl.innerHTML = renderTeacherTree(teacherFiles); bindTeacherTreeEvents(); }
      } catch (e) { toast(e.message, 'error'); }
    };
  }
  const modeClassBtn = document.getElementById('dist-mode-class');
  const modeStuBtn = document.getElementById('dist-mode-student');
  const targetClassDiv = document.getElementById('dist-target-class');
  const targetStuDiv = document.getElementById('dist-target-student');
  if (modeClassBtn) modeClassBtn.onclick = () => { targetMode = 'class'; modeClassBtn.classList.add('btn-primary'); modeStuBtn.classList.remove('btn-primary'); targetClassDiv.style.display = ''; targetStuDiv.style.display = 'none'; };
  if (modeStuBtn) modeStuBtn.onclick = () => { targetMode = 'student'; modeStuBtn.classList.add('btn-primary'); modeClassBtn.classList.remove('btn-primary'); targetStuDiv.style.display = ''; targetClassDiv.style.display = 'none'; };

  // 按学生下发：班级筛选
  const classFilter = document.getElementById('dist-stu-class-filter');
  if (classFilter) {
    classFilter.onchange = () => {
      const cid = classFilter.value;
      document.querySelectorAll('.dist-stu-label').forEach(l => {
        l.style.display = (!cid || l.dataset.classId === cid) ? '' : 'none';
      });
    };
  }
  // 全选当前筛选的学生
  const selectAllBtn = document.getElementById('dist-stu-select-all');
  if (selectAllBtn) {
    selectAllBtn.onclick = () => {
      document.querySelectorAll('.dist-stu-label').forEach(l => {
        if (l.style.display !== 'none') l.querySelector('.dist-stu-cb').checked = true;
      });
    };
  }
  // 取消全选
  const deselectAllBtn = document.getElementById('dist-stu-deselect-all');
  if (deselectAllBtn) {
    deselectAllBtn.onclick = () => {
      document.querySelectorAll('.dist-stu-cb').forEach(cb => { cb.checked = false; });
    };
  }
}

async function wsViewStudent(sid, stu) {
  const c = $('#admin-content');
  c.innerHTML = '<p style="color:#6b7280;">加载中…</p>';
  try {
    const ws = await api('/admin/workspace/students/' + sid);
    // 终审修复（P2-1）：选中路径跨页/跨目录保留——原实现勾选状态只存在于
    // 当次渲染的 DOM（.ws-sel-cb:checked），翻页/进入子目录重渲染后全部丢失。
    // 仿照网盘管理页 wsSel：用路径级 Set 保存，渲染时回填 checked，操作从 Set 读取
    const wsSel = new Set();

    // 从文件树中按路径查找子项
    const findInTree = (items, pathParts) => {
      if (!pathParts || !pathParts.length) return items;
      let current = items;
      for (const part of pathParts) {
        const found = current.find(x => x.name === part && x.type === 'dir');
        current = found ? (found.children || []) : [];
        if (!current.length) break;
      }
      return current;
    };

    // 从完整树中统计文件数
    const countFilesRecursive = (items) => {
      let count = 0;
      for (const item of items) {
        if (item.type === 'file') count++;
        if (item.children) count += countFilesRecursive(item.children);
      }
      return count;
    };

    let currentPath = [];
    let wsFilePage = 1;  // 修复（P3）：文件列表当前页码——删除后的局部刷新回传该页，避免跳回第 1 页
    const rootFiles = ws.files || [];

    const iconFor = (name, isDir) => {
      if (isDir) return '📁';
      const ext = (name || '').split('.').pop().toLowerCase();
      const map = { py: '🐍', js: '🟨', ts: '🔷', java: '☕', html: '🌐', css: '🎨', json: '📋', md: '📝', txt: '📄', ipynb: '📓', csv: '📊', pdf: '📕', xlsx: '📊', xls: '📊', doc: '📄', docx: '📄', ppt: '📽️', pptx: '📽️', zip: '📦', rar: '📦', png: '🖼️', jpg: '🖼️', jpeg: '🖼️', gif: '🖼️', svg: '🖼️', webp: '🖼️', bmp: '🖼️', mp3: '🎵', wav: '🎵', ogg: '🎵', flac: '🎵', aac: '🎵', mp4: '🎬', avi: '🎬', mov: '🎬', webm: '🎬', mkv: '🎬' };
      return map[ext] || '📄';
    };

    const previewExts = new Set(['txt','md','py','js','ts','java','html','css','json','xml','csv','ipynb','c','cpp','h','hpp','go','rs','rb','php','swift','kt','lua','r','sql','yml','yaml','toml','cfg','ini','conf','sh','bat','ps1','log','svg','png','jpg','jpeg','gif','webp','bmp','ico','pdf']);
    const isPreviewable = (name) => {
      const ext = (name || '').split('.').pop().toLowerCase();
      return previewExts.has(ext);
    };

    const buildBreadcrumb = (parts) => {
      let h = '<span style="cursor:pointer;color:#3b82f6;" data-nav="">📁 根目录</span>';
      let accum = '';
      parts.forEach((p, i) => {
        accum += (accum ? '/' : '') + p;
        h += ` <span style="color:#9ca3af;">/</span> <span style="cursor:pointer;color:#3b82f6;" data-nav="${escapeHtml(accum)}">${escapeHtml(p)}</span>`;
      });
      return h;
    };

    const renderListing = (items, page = 1) => {
      if (!items || !items.length) return '<div style="color:#9ca3af;padding:40px 20px;text-align:center;"><div style="font-size:32px;">📂</div>空目录</div>';
      let h = '<div style="font-size:11px;color:#9ca3af;padding:6px 8px;border-bottom:1px solid #e5e7eb;display:flex;align-items:center;"><span style="width:26px;text-align:center;"><input type="checkbox" id="ws-file-check-all" title="全选" /></span><span style="width:28px;"></span><span style="flex:1;">名称</span><span style="width:80px;text-align:right;">大小</span><span style="width:140px;text-align:right;">修改时间</span><span style="width:44px;text-align:center;">操作</span></div>';
      // 目录在前，文件在后
      const sorted = [...items].sort((a,b) => {
        if (a.type !== b.type) return a.type === 'dir' ? -1 : 1;
        return a.name.localeCompare(b.name);
      });
      // 终审修复 P2-6：大目录前端分页渲染——后端一次返回整棵树，数千文件时
      // 一次性渲染全部行会卡顿；超过 300 条按页渲染 + 页脚翻页
      const PER_PAGE = 300;
      const totalPages = Math.max(1, Math.ceil(sorted.length / PER_PAGE));
      const cur = Math.min(page, totalPages);
      sorted.slice((cur - 1) * PER_PAGE, cur * PER_PAGE).forEach(item => {
        const isDir = item.type === 'dir';
        const icon = iconFor(item.name, isDir);
        const fp = item.path || item.name;
        // 文件 → 直接下载；文件夹 → 打包 zip 下载
        const action = isDir
          ? `<span style="width:44px;text-align:center;"><span class="ws-zip-btn" data-path="${escapeHtml(fp)}" data-name="${escapeHtml(item.name)}" title="打包下载该文件夹" style="cursor:pointer;font-size:15px;color:#3b82f6;padding:2px 8px;border-radius:4px;" onmouseover="this.style.background='#dbeafe'" onmouseout="this.style.background=''">🗜️</span></span>`
          : `<span style="width:44px;text-align:center;"><span class="ws-dl-btn" data-path="${escapeHtml(fp)}" title="下载该文件" style="cursor:pointer;font-size:15px;color:#3b82f6;padding:2px 8px;border-radius:4px;" onmouseover="this.style.background='#dbeafe'" onmouseout="this.style.background=''">⬇</span></span>`;
        h += `<div class="ws-file-row" data-path="${escapeHtml(fp)}" data-type="${item.type}" style="display:flex;align-items:center;padding:6px 8px;border-bottom:1px solid #f3f4f6;cursor:pointer;font-size:13px;transition:background .15s;" onmouseover="this.style.background='#f0f4ff'" onmouseout="this.style.background=''">
          <span style="width:26px;text-align:center;"><input type="checkbox" class="ws-sel-cb" data-path="${escapeHtml(fp)}" onclick="event.stopPropagation()" ${wsSel.has(fp) ? 'checked' : ''} /></span>
          <span style="width:28px;font-size:16px;">${icon}</span>
          <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;${isDir?'font-weight:600;color:#1e40af;':''}">${escapeHtml(item.name)}</span>
          <span style="width:80px;text-align:right;font-size:11px;color:#9ca3af;">${isDir ? '—' : fmtSize2(item.size)}</span>
          <span style="width:140px;text-align:right;font-size:11px;color:#9ca3af;">${fmtTime(item.mtime ? item.mtime*1000 : null)}</span>
          ${action}
        </div>`;
      });
      if (totalPages > 1) {
        h += `<div style="padding:8px;display:flex;gap:6px;justify-content:center;align-items:center;font-size:12px;color:#6b7280;">
          第 ${cur}/${totalPages} 页（共 ${sorted.length} 项）
          <button class="btn btn-sm" data-ws-page="${cur-1}" ${cur<=1?'disabled':''} style="font-size:11px;padding:2px 8px;">‹ 上一页</button>
          <button class="btn btn-sm" data-ws-page="${cur+1}" ${cur>=totalPages?'disabled':''} style="font-size:11px;padding:2px 8px;">下一页 ›</button>
        </div>`;
      }
      return h;
    };

    c.innerHTML = `<div class="card">
      <div class="toolbar"><h2>📂 ${escapeHtml(stu?.name||'')} 的网盘</h2><div style="flex:1;"></div>
        <button class="btn btn-sm" id="ws-zip-selected">🗜️ 打包下载所选</button>
        <button class="btn btn-sm" id="ws-del-selected" style="background:#fef2f2;color:#dc2626;">🗑️ 删除所选文件</button>
        <button class="btn btn-sm" id="ws-back">← 返回</button>
      </div>
      <p id="ws-file-count" style="color:#6b7280;">已用 ${ws.used_mb} MB | 文件数：${countFilesRecursive(rootFiles)}</p>
      <div id="ws-breadcrumb" style="padding:8px 0;font-size:13px;">${buildBreadcrumb([])}</div>
      <div id="ws-file-list" style="border:1px solid #e5e7eb;border-radius:8px;max-height:450px;overflow:auto;">${renderListing(findInTree(rootFiles, []))}</div>
    </div>`;
    $('#ws-back').onclick = () => loadAdminTab('workspace');
    // 打包下载所选（多选文件/文件夹）。工具栏常驻，从跨页保留的选中集合读取
    //（原实现只读当前 DOM 的勾选，翻页/切目录后已勾选项丢失）。
    $('#ws-zip-selected').onclick = () => {
      const paths = Array.from(wsSel);
      if (!paths.length) return toast('请先勾选要打包下载的文件或文件夹', 'warn');
      downloadWsZip(paths, '网盘文件');
    };
    // 删除所选文件（勾选的具体文件/文件夹，与网盘管理列表页的"清理媒体文件"——
    // 批量清理 AI 生成的 generated_images/ generated_audio/ 目录——相区分）
    $('#ws-del-selected').onclick = () => {
      const paths = Array.from(wsSel);
      if (!paths.length) return toast('请先勾选要删除的文件或文件夹', 'warn');
      const nameList = paths.map(p => '<div style="font-size:11px;">🗑️ ' + escapeHtml(p) + '</div>').join('');
      confirmDlg(
        `将永久删除所选 <b>${paths.length}</b> 项（文件/文件夹及其全部内容）：<br><br>
         <div style="max-height:200px;overflow:auto;border:1px solid #fee2e2;border-radius:6px;padding:8px;background:#fef2f2;">${nameList}</div>
         <br><span style="color:#dc2626;font-size:12px;">⚠️ 此操作不可恢复，请确认！</span>`,
        async () => {
          try {
            const r = await api(`/admin/workspace/students/${sid}/files`, {
              method: 'DELETE', body: JSON.stringify({ paths }),
            });
            const skipNote = (r.skipped && r.skipped.length) ? `（${r.skipped.length} 项不存在或删除失败）` : '';
            toast(`已删除 ${r.deleted_files} 个文件、${r.deleted_dirs} 个文件夹${skipNote}`);
            // 从选中集合清除已删除的路径，避免残留勾选影响后续操作
            paths.forEach(p => wsSel.delete(p));
            // 修复 P2：删除后局部刷新——原整面板重载（wsViewStudent）会闪
            // "加载中…"并丢失当前目录/滚动位置；改为仅重拉文件树并重渲染
            // 当前目录列表（参照教师资源库 loadDir 的局部刷新写法）
            const ws2 = await api('/admin/workspace/students/' + sid);
            rootFiles.splice(0, rootFiles.length, ...(ws2.files || []));
            const items = findInTree(rootFiles, currentPath);
            $('#ws-breadcrumb').innerHTML = buildBreadcrumb(currentPath);
            // 修复（P3）：删除后局部刷新回传当前页码——原实现不传 page 参数，
            // 翻页到第 2+ 页后删除文件会跳回第 1 页
            $('#ws-file-list').innerHTML = renderListing(items, wsFilePage);
            bindWsEvents();
            const cntEl = $('#ws-file-count');
            if (cntEl) cntEl.textContent = `已用 ${ws2.used_mb} MB | 文件数：${countFilesRecursive(rootFiles)}`;
          } catch (e) { toast(e.message || '删除失败', 'error'); }
        }
      , { html: true });
    };

    // 管理端按需下载学生网盘文件（带 token；window.open 不带头会 401）
    // 下载文件名自动加「姓名_学号_」前缀，便于归档区分。
    const _sanitizeSeg = (s) => String(s || '').replace(/[\\/:*?"<>|]/g, '').trim();
    const _dlPrefix = () => {
      const parts = [_sanitizeSeg(stu?.name), _sanitizeSeg(stu?.student_no)].filter(Boolean);
      return parts.length ? parts.join('_') + '_' : '';
    };
    const downloadWsFile = async (p) => {
      try {
        const dlUrl = `/admin/workspace/students/${sid}/raw?path=${encodeURIComponent(p)}`;
        const resp = await fetch(dlUrl, { headers: { Authorization: `Bearer ${State.token}` } });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const blob = await resp.blob();
        const blobUrl = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = blobUrl; a.download = _dlPrefix() + p.split('/').pop();
        document.body.appendChild(a); a.click();
        setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(blobUrl); }, 1000);
      } catch (e) { toast('下载失败: ' + (e.message || '未知错误'), 'error'); }
    };

    // zip 包名前缀：按「学号_姓名_」拼接
    const _zipPrefix = () => {
      const parts = [_sanitizeSeg(stu?.student_no), _sanitizeSeg(stu?.name)].filter(Boolean);
      return parts.length ? parts.join('_') + '_' : '';
    };
    // 打包下载：paths 为文件/文件夹相对路径数组，zipBaseName 决定包内主名
    const downloadWsZip = async (paths, zipBaseName) => {
      if (!paths || !paths.length) return toast('请先选择要打包的文件或文件夹', 'warn');
      const t = toast('正在打包，请稍候…', 'info');
      try {
        const resp = await fetch(`/admin/workspace/students/${sid}/download-zip`, {
          method: 'POST',
          headers: { Authorization: `Bearer ${State.token}`, 'Content-Type': 'application/json' },
          body: JSON.stringify({ paths }),
        });
        if (!resp.ok) {
          let msg = `HTTP ${resp.status}`;
          try { const j = await resp.json(); if (j.detail) msg = j.detail; } catch {}
          throw new Error(msg);
        }
        const blob = await resp.blob();
        // 修复：防御空 zip（22 字节为无条目 zip 的最小体积）——避免下载"无内容"的压缩文件
        if (blob.size < 23) {
          toast('打包结果为空（所选文件可能已被移动或占用），请刷新后重试', 'warn');
          return;
        }
        const blobUrl = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = blobUrl; a.download = _zipPrefix() + (zipBaseName || 'workspace') + '.zip';
        document.body.appendChild(a); a.click();
        setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(blobUrl); }, 1000);
      } catch (e) { toast('打包下载失败: ' + (e.message || '未知错误'), 'error'); }
    };

    const bindWsEvents = () => {
      // 每个文件行的「下载」按钮：阻止冒泡，避免触发行点击预览
      $('#ws-file-list').querySelectorAll('.ws-dl-btn').forEach(btn => {
        btn.onclick = (e) => { e.stopPropagation(); downloadWsFile(btn.dataset.path); };
      });
      // 文件夹「打包下载」按钮：zip 包名用文件夹名
      $('#ws-file-list').querySelectorAll('.ws-zip-btn').forEach(btn => {
        btn.onclick = (e) => { e.stopPropagation(); downloadWsZip([btn.dataset.path], btn.dataset.name || 'folder'); };
      });
      // 全选 / 取消全选（同步到跨页选中集合）
      // 终审十一批（P3，防御性收敛）：文件列表全选框用独立 id ws-file-check-all，
      // 并把查找限定在 #ws-file-list 容器内。学生网盘详情页当前是整页替换
      // #admin-content（见上方 c.innerHTML 与「← 返回」按钮），与 tabWorkspace
      // 的「全选学生」不会同时在 DOM 中，故原同名写法当时并无实际故障；改名 +
      // 限定容器是为消除字面量重名——若将来把本页改成弹窗（叠加在
      // #modal-root，DOM 顺序在 #admin-content 之后），全局 querySelector 会
      // 命中背景表格那一个，导致本页全选失效并覆盖背景表格的处理器。
      const allCb = $('#ws-file-check-all', $('#ws-file-list'));
      if (allCb) allCb.onclick = (e) => {
        e.stopPropagation();
        $('#ws-file-list').querySelectorAll('.ws-sel-cb').forEach(cb => {
          cb.checked = allCb.checked;
          if (allCb.checked) wsSel.add(cb.dataset.path); else wsSel.delete(cb.dataset.path);
        });
      };
      // 单选同步到跨页选中集合（终审修复 P2-1：原实现无 onchange，翻页/切目录后勾选丢失）
      $('#ws-file-list').querySelectorAll('.ws-sel-cb').forEach(cb => {
        cb.onchange = () => {
          if (cb.checked) wsSel.add(cb.dataset.path); else wsSel.delete(cb.dataset.path);
        };
      });
      $('#ws-file-list').querySelectorAll('.ws-file-row').forEach(row => {
        row.onclick = async () => {
          const p = row.dataset.path, t = row.dataset.type;
          if (t === 'dir') {
            currentPath = p.split('/');
            wsFilePage = 1;  // 修复（P3）：切目录后回到第 1 页，页码状态同步
            const items = findInTree(rootFiles, currentPath);
            $('#ws-breadcrumb').innerHTML = buildBreadcrumb(currentPath);
            $('#ws-file-list').innerHTML = renderListing(items);
            bindWsEvents();
          } else {
            const ext = (p || '').split('.').pop().toLowerCase();
            // PPTist 预览 .pptx
            // PPTist 预览 .pptx — 先获取 Blob 创建 blob URL（PPTist 内部 fetch 无 auth）
            if (ext === 'pptx') {
              try {
                const dlUrl = `/admin/workspace/students/${sid}/raw?path=${encodeURIComponent(p)}`;
                const resp = await fetch(dlUrl, { headers: { Authorization: `Bearer ${State.token}` } });
                if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                const blob = await resp.blob();
                const blobUrl = URL.createObjectURL(blob);
                const viewerId = 'pptist-admin-' + Date.now();
                const filename = p.split('/').pop();
                // 修复：对齐学生端 openPPTistPreview 模式——关闭回调统一清理，
                // 避免 PPTist 就绪前关闭弹窗时 onMsg 监听器永久残留
                let _cleaned = false;
                const onMsg = (e) => {
                  if (e.origin !== window.location.origin) return;
                  if (e.data.source === 'pptist-embed' && e.data.action === 'ready') {
                    // 只移除监听器，不回收 blob（PPTist 可能仍在异步拉取 blob URL）
                    window.removeEventListener('message', onMsg);
                    const iframe = document.getElementById(`${viewerId}-iframe`);
                    if (iframe) {
                      try { iframe.contentWindow.postMessage({ source: 'pptist-host', action: 'loadPPTX', url: blobUrl, filename }, window.location.origin); }
                      catch (err) { console.error('PPTist loadPPTX error:', err); }
                    }
                  }
                };
                window.addEventListener('message', onMsg);
                // 终审修复：onMsg 与监听器挂载移到 modal 打开之前——原实现
                // _cleanup 引用后声明的 onMsg（TDZ），PPTist 就绪消息到达前关闭
                // 弹窗（关闭按钮/Esc/遮罩）触发 ReferenceError，removeEventListener
                // 与 blob URL 回收全部跳过，监听器永久残留
                const _cleanup = () => {
                  if (_cleaned) return; _cleaned = true;
                  window.removeEventListener('message', onMsg);
                  // 审查 P2：延时回收 blob URL——PPTist iframe 异步拉取 blob
                  // 可能尚未完成，立即 revoke 会导致白屏；3 秒后释放
                  setTimeout(() => URL.revokeObjectURL(blobUrl), 3000);
                };
                modal('预览: ' + filename, `
                  <div id="${viewerId}" style="width:100%;height:100%;display:flex;flex-direction:column;">
                    <iframe id="${viewerId}-iframe" src="/pptist/index.html?mode=embed&submode=preview" style="width:100%;height:100%;border:none;border-radius:4px;"></iframe>
                  </div>`, null, {okText:'关闭',hideCancel:true,width:'85vw',height:'85vh',
                  // 终审十八批（P1）：清理挂 opts.onClose——第 3 参是 onConfirm
                  // 仅「关闭」按钮触发，Esc/遮罩关闭不执行（监听器与 blob 泄漏）
                  onClose: _cleanup});
              } catch (e) { toast('PPTX 加载失败: ' + (e.message || '未知错误'), 'error'); }
              return;
            }
            // JitViewer 支持的文档格式 → 通过 admin 端点获取文件后内嵌预览
            const jitExts = ['pdf','docx','xlsx','ofd','txt','md','markdown','csv'];
            // 管理端页面没有像学生端那样在任何入口预载过 JitViewer SDK，
            // 必须在此按需加载（loadJitViewer 幂等），否则 window.JitViewer 恒为
            // undefined，pdf/docx 等全部降级为下载——JitViewer 从未被调用。
            if (jitExts.includes(ext)) await loadJitViewer();
            // 浏览器原生预览格式
            const nativeExts = ['png','jpg','jpeg','gif','svg','webp','bmp','ico','mp3','wav','ogg','flac','aac','mp4','webm','mov','avi','mkv','html','htm'];
            if (jitExts.includes(ext) && window.JitViewer) {
              // 修复（P2）：overlay 与 JitViewer 实例引用提升到 try 外——createViewer
              // 返回 { mount, destroy, ... }，关闭 overlay 时先 destroy 实例（释放内部
              // Vue 应用/轮询定时器）再移除 DOM，原实现仅 remove 导致实例泄漏；
              // catch 分支同样回收已挂载的 overlay
              let overlay = null;
              let jitViewer = null;
              let _jitEscHandler = null;  // 修复（P3）：Esc 关闭监听（打开时挂载，关闭时移除）
              try {
                const pv = await api(`/admin/workspace/students/${sid}/preview-url?path=${encodeURIComponent(p)}`);
                if (!pv.url || pv.mode !== 'jit-viewer') throw new Error('无法生成预览链接');
                const filename = pv.filename || p.split('/').pop();
                const overlayId = 'ws-jit-overlay-' + Date.now();
                // 独立全屏 overlay，不依赖 modal 的 flex 布局
                overlay = document.createElement('div');
                overlay.id = overlayId;
                overlay.style.cssText = 'position:fixed;inset:0;z-index:9999;background:rgba(0,0,0,.5);display:flex;align-items:center;justify-content:center;';
                overlay.innerHTML = `<div style="position:relative;width:85vw;height:85vh;background:#fff;border-radius:8px;box-shadow:0 8px 32px rgba(0,0,0,.2);display:flex;flex-direction:column;overflow:hidden;">
                  <div style="display:flex;align-items:center;justify-content:space-between;padding:10px 16px;border-bottom:1px solid #e5e7eb;flex-shrink:0;">
                    <h3 style="margin:0;font-size:14px;">预览: ${escapeHtml(filename)}</h3>
                    <button id="${overlayId}-close" style="background:none;border:none;font-size:20px;cursor:pointer;color:#6b7280;padding:4px 8px;">✕</button>
                  </div>
                  <div id="${overlayId}-body" style="flex:1;min-height:0;position:relative;"></div>
                </div>`;
                document.body.appendChild(overlay);
                // 关闭入口统一：先销毁 JitViewer 实例（若已创建），再移除 overlay
                const closeJitOverlay = () => {
                  // 修复（P3）：Esc 关闭（与库内 modal() 行为一致）——打开时挂
                  // keydown 监听，此处移除，避免关闭后监听器泄漏
                  if (_jitEscHandler) { document.removeEventListener('keydown', _jitEscHandler); _jitEscHandler = null; }
                  try { if (jitViewer && typeof jitViewer.destroy === 'function') jitViewer.destroy(); } catch (e) {}
                  jitViewer = null;
                  overlay.remove();
                };
                document.getElementById(`${overlayId}-close`).onclick = closeJitOverlay;
                overlay.onclick = (e) => { if (e.target === overlay) closeJitOverlay(); };
                // 修复（P3）：独立 body 级 overlay 无 keydown 监听，仅 ✕/点遮罩可关；
                // 打开时挂载 Esc 监听，关闭时由 closeJitOverlay 移除
                _jitEscHandler = (e) => { if (e.key === 'Escape') closeJitOverlay(); };
                document.addEventListener('keydown', _jitEscHandler);
                // body 容器是固定尺寸的 flex 子元素，DOM 挂载后立即可用
                const bodyEl = document.getElementById(`${overlayId}-body`);
                setTimeout(() => {
                  // 终审十八批（P3）：删除 xls 死分支——本入口由
                  // jitExts.includes(ext) 守卫（不含 xls），旧版 .xls 走不到这里，
                  // 孪生副本系自学生端 5199（该处守卫为 pv.mode==='jit-viewer'，
                  // 后端对 xls 也返回 jit-viewer，故彼处为有效代码）复制而来。
                  // 与 xls 分支对齐的防护保留：50ms 窗口内用户点击关闭后
                  // bodyEl 已分离，直接创建会把 viewer 实例挂载到已分离节点
                  // （实例泄漏 + 白屏）
                  if (!bodyEl.isConnected) return;
                  // 终审二十批（P0）修复：十九批删除 xls 死分支时误删了
                  // `let fileSrc = pv.url;` 声明，而本行仍引用该变量 →
                  // ReferenceError，管理端网盘详情页 md/txt/docx/xlsx 等
                  // JitViewer 预览全部空白（实测事故）。直接内联 pv.url。
                  const viewer = JitViewer.createViewer({ target: bodyEl, file: pv.url, filename, toolbar: true, theme: 'light', width: '100%', height: '100%' });
                  jitViewer = viewer;
                  viewer.mount();
                }, 50);
              } catch (e) {
                // 修复（P2）：overlay 已挂载但后续出错时同样回收，避免全屏遮罩残留阻塞页面
                if (overlay) {
                  // 修复（P3）：同步回收 Esc 监听，避免监听器泄漏
                  if (_jitEscHandler) { document.removeEventListener('keydown', _jitEscHandler); _jitEscHandler = null; }
                  try { overlay.remove(); } catch (err) {}
                }
                toast('预览失败: ' + (e.message || '未知错误'), 'error');
              }
              return;
            }
            if (nativeExts.includes(ext)) {
              // 通过 admin 端点 fetch 为 blob URL（<audio>/<video>/<img> 无法携带 auth header）
              try {
                const dlUrl = `/admin/workspace/students/${sid}/raw?path=${encodeURIComponent(p)}`;
                const resp = await fetch(dlUrl, { headers: { Authorization: `Bearer ${State.token}` } });
                if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                const blob = await resp.blob();
                const blobUrl = URL.createObjectURL(blob);
                if (['mp3','wav','ogg','flac','aac'].includes(ext)) {
                  modal('预览: ' + p, `<div style="display:flex;align-items:center;justify-content:center;height:100%;"><audio controls autoplay style="width:80%;"><source src="${blobUrl}" type="audio/${ext}"></audio></div>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
                } else if (['mp4','webm','mov','avi','mkv'].includes(ext)) {
                  modal('预览: ' + p, `<div style="display:flex;align-items:center;justify-content:center;height:100%;"><video controls autoplay style="max-width:100%;max-height:100%;"><source src="${blobUrl}" type="video/${ext}"></video></div>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
                } else if (['html','htm'].includes(ext)) {
                  // 修复：resp.blob() 已消费 body，此处不能二次 resp.text()（必抛错降级为下载）。
                  // 单独 fetch 文本；sandbox="" 隔离学生 HTML（禁脚本/表单，防管理员会话 XSS）
                  const htmlResp = await fetch(dlUrl, { headers: { Authorization: `Bearer ${State.token}` } });
                  if (!htmlResp.ok) throw new Error(`HTTP ${htmlResp.status}`);
                  const htmlText = await htmlResp.text();
                  const safeDoc = htmlText.replace(/&/g, '&amp;').replace(/"/g, '&quot;');
                  modal('预览: ' + p, `<iframe sandbox="" srcdoc="${safeDoc}" style="width:100%;height:100%;border:none;border-radius:6px;"></iframe>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'75vw',height:'75vh'});
                } else {
                  modal('预览: ' + p, `<div style="text-align:center;display:flex;align-items:center;justify-content:center;height:100%;"><img src="${blobUrl}" style="max-width:100%;max-height:100%;object-fit:contain;" /></div>`, ()=>{}, {okText:'关闭',width:'75vw',height:'75vh'});
                }
                return;
              } catch (e) { /* fallback to download */ }
            }
            // 文本/代码类 → 鉴权拉取内容后只读高亮预览（jitExts 已含 txt/md/csv，此处覆盖其余）
            const textExts = ['py','pyw','js','mjs','cjs','ts','tsx','jsx','java','c','h','cpp','cc','cxx','hpp','hh','cs','go','rs','rb','php','swift','kt','kts','scala','lua','r','sql','json','xml','yaml','yml','toml','ini','cfg','conf','sh','bash','zsh','ps1','bat','cmd','vue','svelte','less','scss','sass','log','text','properties','gradle','dockerfile','makefile','env','gitignore'];
            if (textExts.includes(ext)) {
              try {
                const dlUrl = `/admin/workspace/students/${sid}/raw?path=${encodeURIComponent(p)}`;
                const resp = await fetch(dlUrl, { headers: { Authorization: `Bearer ${State.token}` } });
                if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                const text = await resp.text();
                const filename = p.split('/').pop();
                let body;
                // V4.4.6（性能）：超过 200KB 直接纯文本渲染——highlightAuto 对
                // 大文件（数 MB 日志）同步高亮会卡死页面主线程
                if (window.hljs && text.length <= 200 * 1024) {
                  try { body = hljs.highlightAuto(text).value; }
                  catch { body = escapeHtml(text); }
                } else {
                  body = escapeHtml(text);
                }
                modal('预览: ' + filename, `<pre style="margin:0;height:100%;overflow:auto;background:#282c34;border-radius:6px;padding:14px;box-sizing:border-box;"><code class="hljs" style="font-family:Consolas,'Courier New',monospace;font-size:13px;line-height:1.6;white-space:pre;background:transparent;">${body}</code></pre>`, ()=>{}, {okText:'关闭',hideCancel:true,width:'80vw',height:'80vh'});
                return;
              } catch (e) { toast('预览失败: ' + (e.message || '未知错误'), 'error'); return; }
            }
            // 其他（二进制等）格式 → 鉴权下载（复用 downloadWsFile，window.open 不带 token 会 401）
            downloadWsFile(p);
          }
        };
      });
      $('#ws-breadcrumb').querySelectorAll('[data-nav]').forEach(el => {
        el.onclick = () => {
          currentPath = el.dataset.nav ? el.dataset.nav.split('/') : [];
          wsFilePage = 1;  // 修复（P3）：面包屑导航切目录后回到第 1 页，页码状态同步
          const items = findInTree(rootFiles, currentPath);
          $('#ws-breadcrumb').innerHTML = buildBreadcrumb(currentPath);
          $('#ws-file-list').innerHTML = renderListing(items);
          bindWsEvents();
        };
      });
      // 终审修复 P2-6：大目录分页翻页绑定（数据未变，仅换页重渲染）
      $('#ws-file-list').querySelectorAll('[data-ws-page]').forEach(btn => {
        btn.onclick = () => {
          if (btn.disabled) return;
          const pg = parseInt(btn.dataset.wsPage, 10) || 1;
          wsFilePage = pg;  // 修复（P3）：记录当前页码，供删除后局部刷新回传
          const items = findInTree(rootFiles, currentPath);
          $('#ws-file-list').innerHTML = renderListing(items, pg);
          bindWsEvents();
        };
      });
    };
    bindWsEvents();
  } catch(e) { c.innerHTML = `<p style="color:#ef4444;">${escapeHtml(e.message)}</p>`; }
}
function fmtSize2(b) { if(b<1024) return b+' B'; if(b<1048576) return (b/1024).toFixed(1)+' KB'; return (b/1048576).toFixed(1)+' MB'; }
function fmtTime(t) {
  if (!t) return '-';
  // 终审修复（时区审查 P2）：后端接口输出约定为"服务器本地时间"（naive、无时区
  // 后缀的 ISO 字符串）。new Date(naive) 按浏览器时区解释——浏览器时区与服务器
  // 不一致时整页偏移 8 小时。naive 字符串改按服务器时间原样格式化（与对话记录
  // 等字符串截断显示一致）；epoch 毫秒（如网盘 mtime*1000）与带时区 ISO（绝对
  // 时刻）继续走 new Date 换算，任何浏览器时区均正确。
  if (typeof t === 'string' && !t.endsWith('Z')
      && !/[+-]\d{2}:\d{2}$/.test(t) && !/^\d+$/.test(t)) {
    return t.replace('T', ' ').slice(0, 16);
  }
  const d = new Date(t);
  if (isNaN(d.getTime())) return '-';
  return d.toLocaleString('zh-CN', {year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'});
}

// ============= 协作编程功能 =============

// ── WebSocket 管理 ──

async function _collabWsUrl() {
  // 修复 H4：只使用 60 秒短效 WS 握手票（HMAC），登录 JWT 不进入
  // WebSocket URL（避免进入访问日志/浏览器历史/Referer）。
  // 修复：删除 JWT 直连回退——后端已不再接受 JWT 直连，回退必 4001 失败且泄露 JWT
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const r = await api('/student/collab/ws-ticket', { method: 'POST' });
  if (!r || !r.token) {
    throw new Error('协作握手票获取失败');
  }
  return `${proto}//${location.host}/ws/collab?token=${encodeURIComponent(r.token)}`;
}

async function _getCollabStatus(force = false) {
  const now = Date.now();
  if (!force && State._collabEnabled === false && now - State._collabStatusTs < 5000) {
    return { enabled: false, in_collab: false, room: null };
  }
  // 终审修复 P2-10：请求失败不再静默吞掉——保留上次状态 + 节流 toast 提示
  // （此前 .catch(()=>{}) 吞掉：协作按钮状态可能不准确且无反馈，每次进入
  // 代码模式重复请求）
  try {
    const status = await api('/student/collab/status');
    const wasEnabled = State._collabEnabled;
    State._collabEnabled = !!status.enabled;
    State._collabStatusTs = now;
    if (status.enabled && wasEnabled === false) State._collabRetries = 0;
    if (!status.enabled) collabDisconnect();
    _updateCollabButton();
    return status;
  } catch (e) {
    // 失败：保留上次状态（不写缓存，调用方可按需重试），5 秒节流提示一次
    if (now - (State._collabStatusErrTs || 0) > 5000) {
      State._collabStatusErrTs = now;
      toast('协作状态获取失败，请检查网络后重试', 'warn');
    }
    return { enabled: State._collabEnabled === true, in_collab: false, room: null, error: true };
  }
}

async function collabConnect() {
  if (State._collabEnabled === false) return Promise.resolve(false);
  if (State._collabWs && State._collabWs.readyState === 1) return Promise.resolve(true);
  if (State._collabWs && State._collabWs.readyState === 0 && State._collabConnectPromise) return State._collabConnectPromise;
  if (!State.token || State.role !== 'student') return Promise.resolve(false);

  // 重连次数限制
  if (!State._collabRetries) State._collabRetries = 0;
  if (State._collabRetries >= 5) return Promise.resolve(false); // 最多重试 5 次

  let wsUrl;
  try { wsUrl = await _collabWsUrl(); } catch (e) { return Promise.resolve(false); }
  const ws = new WebSocket(wsUrl);
  let heartbeatTimer = null;
  let settled = false;
  const settle = (ok) => {
    if (settled) return;
    settled = true;
    State._collabConnectPromise = null;
    return ok;
  };

  State._collabWs = ws;
  State._collabConnectPromise = new Promise(resolve => {
    const finish = (ok) => resolve(settle(ok));

    ws.onopen = () => {
      State._collabWs = ws;
      State._collabEnabled = true;
      State._collabRetries = 0; // 连接成功重置计数
      // 心跳
      heartbeatTimer = setInterval(() => {
        if (ws.readyState === 1) ws.send(JSON.stringify({ type: 'heartbeat' }));
      }, 15000);
      // 发送积压消息
      const queue = State._collabMsgQueue || [];
      State._collabMsgQueue = [];
      queue.forEach(m => { try { ws.send(JSON.stringify(m)); } catch {} });
      finish(true);
    };

    ws.onmessage = (e) => {
      try {
        const msg = JSON.parse(e.data);
        _handleCollabMessage(msg);
      } catch {}
    };

    ws.onclose = (ev) => {
      State._collabWs = null;
      if (heartbeatTimer) clearInterval(heartbeatTimer);
      const noRetry = ev.code === 4001 || ev.code === 4003;
      const disabledClose = ev.code === 4003 && String(ev.reason || '').includes('协作功能已关闭');
      if (disabledClose) {
        State._collabEnabled = false;
        State._collabStatusTs = Date.now();
        _updateCollabButton();
      } else if (noRetry) {
        State._collabRetries = 5;
      }
      finish(false);
      // 终审十七批（P3）：异常断线不再静默——原 onclose 仅静默调度重连，界面
      // 仍显示「🤝 协作中」，学生编辑静默进入积压队列看起来像正常协作实际对方
      // 收不到。toast 5 秒节流，协作中断开时明确告知。
      if (!noRetry && !disabledClose && State._collabRoom) {
        const _nowTs = Date.now();
        if (_nowTs - (State._collabDiscToastTs || 0) > 5000) {
          State._collabDiscToastTs = _nowTs;
          toast('⚠ 协作连接已断开，正在自动重连…恢复前对方的修改暂不可见', 'warn');
        }
      }
      // 非主动断开时自动重连（最多 5 次）
      if (!noRetry && State.token && State.role === 'student' && State.currentMode === 'code' && State._collabEnabled !== false) {
        State._collabRetries = (State._collabRetries || 0) + 1;
        if (State._collabRetries <= 5) {
          // 终审修复：指数退避重连（3/6/12/24/30s，封顶 30s）——服务端重启
          // 恢复较慢时固定 3 秒 × 5 次会在 15 秒内全部错过，必须手动刷新才能
          // 恢复协作；退避拉开总窗口到约 75 秒
          const _reDelay = Math.min(3000 * Math.pow(2, State._collabRetries - 1), 30000);
          setTimeout(collabConnect, _reDelay);
        }
      }
    };

    ws.onerror = () => {
      if (heartbeatTimer) { clearInterval(heartbeatTimer); heartbeatTimer = null; }
      if (State._collabWs === ws && ws.readyState === 3) State._collabWs = null;
      finish(false);
    };
  });

  return State._collabConnectPromise;
}

function collabDisconnect() {
  if (State._collabWs) {
    State._collabWs.close();
    State._collabWs = null;
  }
  State._collabConnectPromise = null;
  State._collabRoom = null;
  State._collabPeers = [];
  State._collabPeerFocus = {};
  State._collabClaimedCells = {};
  State._myClaimedCell = null;
  State._cellLockedByPeer = {};
  Object.values(State._cellUpdateTimers || {}).forEach(t => clearTimeout(t));
  State._cellUpdateTimers = {};
  State._cellLastEditTime = {};
  _stopPeriodicSync();
  _hideCollabStatusBar();
  _updateCollabButton();
}

function collabSend(msg) {
  State._collabMsgQueue = State._collabMsgQueue || [];
  if (!State._collabWs || State._collabWs.readyState !== 1) {
    if (State._collabMsgQueue.length < 100) State._collabMsgQueue.push(msg);
    return;
  }
  State._collabWs.send(JSON.stringify(msg));
}

// ── 协作消息处理 ──

function _handleCollabMessage(msg) {
  const t = msg.type;

  if (t === 'online-peers') {
    State._collabPeers = msg.peers || [];
    // 刷新邀请弹窗中的列表
    const listEl = $('#collab-peer-list');
    if (listEl) listEl.innerHTML = _renderPeerList(State._collabPeers);
    return;
  }

  if (t === 'collab-invited') {
    // 收到协作邀请
    showCollabInvitation(msg.from_id, msg.from_name, msg.room_id);
    return;
  }

  if (t === 'collab-started') {
    // 协作已发起
    toast(`已向 ${msg.invited?.length || 0} 位同学发送邀请`);
    return;
  }

  if (t === 'collab-accepted') {
    toast(`${msg.name} 已接受你的协作邀请`);
    return;
  }

  if (t === 'collab-room-state') {
    // 加入房间，同步 cells
    State._collabRoom = {
      room_id: msg.room_id,
      initiator_id: msg.initiator_id,
      initiator_name: msg.initiator_name,
      is_initiator: msg.initiator_id === State.profile?.id,
      participants: msg.participants || [],
      // 终审修复：显式写入 my_id——此前该字段从不被赋值（死字段），
      // collab-editing 分支的 _collabRoom?.my_id 恒 undefined，仅靠
      // || State.profile?.id 兜底才正确
      my_id: State.profile?.id,
    };
    // 同步 cells
    if (msg.cells && msg.cells.length > 0) {
      const nb = State._notebook;
      // Sync any active editor state before overwriting cells
      document.querySelectorAll('.cm-editor').forEach(el => {
        const view = el.cmView;
        if (view && view.state) {
          const cellId = el.closest('[data-cell-id]')?.dataset.cellId;
          const cellIdx = nb.cells.findIndex(c => c.id === cellId);
          if (cellIdx >= 0) nb.cells[cellIdx].source = view.state.doc.toString();
        }
      });
      nb.cells = msg.cells.map(c => ({
        id: c.id,
        type: c.cell_type || c.type || 'code',
        source: c.source || '',
        output: c.output || '',
        selected: true,
      }));
      nbRenderCells();
    }
    _updateCollabButton();
    _showCollabStatusBar();
    toast('已加入协作');
    return;
  }

  if (t === 'collab-join') {
    if (State._collabRoom) {
      // 终审修复：重复 join 消息去重——网络重发/多 worker 广播场景下
      // participants 重复 push 导致状态栏人数虚增
      const _exists = (State._collabRoom.participants || []).some(p => p.student_id === msg.student_id);
      if (!_exists) {
        State._collabRoom.participants.push({ student_id: msg.student_id, name: msg.name });
        _showCollabStatusBar();
        toast(`${msg.name} 加入了协作`);
      }
    }
    return;
  }

  if (t === 'collab-leave') {
    if (State._collabRoom) {
      State._collabRoom.participants = (State._collabRoom.participants || []).filter(p => p.student_id !== msg.student_id);
      delete State._collabPeerFocus[msg.student_id];
      _showCollabStatusBar();
    }
    return;
  }

  if (t === 'collab-end') {
    const reasonMap = {
      initiator: '发起人已终止协作，协作模式已关闭',
      admin: '教师已终止协作，协作模式已关闭',
      'admin-terminate': '教师已终止协作，协作模式已关闭',
      disabled: '教师已关闭协作功能，协作模式已关闭',
      'all-left': '所有成员已退出，协作已结束',
    };
    const reason = reasonMap[msg.reason] || '协作已结束';
    if (msg.reason === 'disabled') {
      State._collabEnabled = false;
      State._collabStatusTs = Date.now();
    }
    // 清理所有协作状态
    State._collabRoom = null;
    State._collabPeerFocus = {};
    State._collabClaimedCells = {};
    State._myClaimedCell = null;
    State._cellLockedByPeer = {};
    // 修复：清理 cell 防抖定时器与最近编辑时间（原仅 collabDisconnect 清理，
    // collab-end 后残留定时器仍会发送脏 cell-update）
    Object.values(State._cellUpdateTimers || {}).forEach(t => clearTimeout(t));
    State._cellUpdateTimers = {};
    State._cellLastEditTime = {};
    _stopPeriodicSync();
    // 清理 UI
    $$('.collab-edit-btn').forEach(el => el.remove());
    $$('.collab-lock-overlay').forEach(el => el.remove());
    $$('.nb-cell').forEach(el => { el.style.opacity = ''; });
    _updateCollabButton();
    _hideCollabStatusBar();
    nbRenderCells();
    if (msg.reason === 'disabled') collabDisconnect();
    toast(reason, 'warn');
    return;
  }

  if (t === 'collab-disabled') {
    State._collabEnabled = false;
    State._collabStatusTs = Date.now();
    State._collabRoom = null;
    State._collabPeerFocus = {};
    State._collabClaimedCells = {};
    State._myClaimedCell = null;
    State._cellLockedByPeer = {};
    _stopPeriodicSync();
    $$('.collab-edit-btn').forEach(el => el.remove());
    $$('.collab-lock-overlay').forEach(el => el.remove());
    $$('.nb-cell').forEach(el => { el.style.opacity = ''; });
    _hideCollabStatusBar();
    collabDisconnect();
    if ($('#nb-cells')) nbRenderCells();
    toast(msg.message || '教师已关闭协作功能', 'warn');
    return;
  }

  if (t === 'collab-error') {
    toast(msg.message || '协作错误', 'error');
    return;
  }

  // ── Cell 同步消息 ──
  if (t === 'cell-update') {
    const nb = State._notebook;
    const cellId = msg.cell_id;
    for (let i = 0; i < nb.cells.length; i++) {
      if (nb.cells[i].id === cellId) {
        nb.cells[i].source = msg.source;
        // 更新 CodeMirror 或 textarea
        _updateCellEditor(i, msg.source);
        break;
      }
    }
    return;
  }

  if (t === 'cell-add') {
    const nb = State._notebook;
    const cell = msg.cell || {};
    const afterId = msg.after_id;
    const newCell = {
      id: cell.id,
      type: cell.cell_type || cell.type || 'code',
      source: cell.source || '',
      output: cell.output || '',
      selected: true,
    };
    if (afterId) {
      const idx = nb.cells.findIndex(c => c.id === afterId);
      nb.cells.splice(idx + 1, 0, newCell);
    } else {
      nb.cells.push(newCell);
    }
    nbRenderCells();
    return;
  }

  if (t === 'cell-delete') {
    const nb = State._notebook;
    nb.cells = nb.cells.filter(c => c.id !== msg.cell_id);
    nbRenderCells();
    // 清理被删除 cell 的防抖定时器和编辑时间记录，防止内存泄漏
    const deletedId = msg.cell_id;
    if (State._cellUpdateTimers?.[deletedId]) {
      clearTimeout(State._cellUpdateTimers[deletedId]);
      delete State._cellUpdateTimers[deletedId];
    }
    if (State._cellLastEditTime?.[deletedId]) {
      delete State._cellLastEditTime[deletedId];
    }
    // 如果被删除的 cell 是当前持有的 cell，释放编辑权
    if (State._myClaimedCell === deletedId) {
      _stopPeriodicSync();
      State._myClaimedCell = null;
    }
    return;
  }

  if (t === 'cell-focus') {
    // 保留兼容，但不再使用 focus 自动检测编辑
    return;
  }

  // 按钮式编辑权控制
  if (t === 'collab-editing') {
    if (!State._collabClaimedCells) State._collabClaimedCells = {};
    if (msg.action === 'claim') {
      State._collabClaimedCells[msg.cell_id] = { from_id: msg.from_id, name: msg.from_name };
      // 如果另一个用户声明了*我*正在编辑的 cell，释放我的声明并停止同步
      if (msg.cell_id === State._myClaimedCell && msg.from_id !== (State._collabRoom?.my_id || '')) {
        State._myClaimedCell = null;
        _stopPeriodicSync();
        toast('另一名同学已接管此单元格的编辑权', 'info');
      }
    } else {
      delete State._collabClaimedCells[msg.cell_id];
    }
    if (State._notebook?.cells?.length) _renderCellEditButtons();
    return;
  }

  // 协作者退出/加入通知
  if (t === 'collab-notify') {
    toast(msg.message || '', 'warn');
    return;
  }
}

// ── 协作 UI ──

function _updateCollabButton() {
  const btn = $('#nb-collab');
  if (!btn) return;
  btn.disabled = false;
  if (State._collabEnabled === false) {
    btn.style.background = '#3a3f47';
    btn.style.color = '#7f848e';
    btn.style.borderColor = '#4a505a';
    btn.textContent = '🤝 已关闭';
  } else if (State._collabRoom) {
    btn.style.background = '#61afef';
    btn.style.color = '#282c34';
    btn.style.borderColor = '#61afef';
    btn.textContent = '🤝 协作中';
  } else {
    btn.style.background = 'transparent';
    btn.style.color = '#61afef';
    btn.style.borderColor = '#4a505a';
    btn.textContent = '🤝 协作';
  }
}

function _showCollabStatusBar() {
  let bar = $('#collab-status-bar');
  if (!bar) {
    bar = document.createElement('div');
    bar.id = 'collab-status-bar';
    const cellsDiv = $('#nb-cells');
    if (cellsDiv) cellsDiv.parentElement.insertBefore(bar, cellsDiv);
  }
  const room = State._collabRoom;
  if (!room) { bar.remove(); return; }
  const participants = room.participants || [];
  const isInit = room.is_initiator;
  bar.style.cssText = 'flex-shrink:0;padding:6px 12px;background:#1a2332;border-bottom:1px solid #2d4a6f;display:flex;align-items:center;gap:8px;font-size:12px;color:#61afef;';
  bar.innerHTML = `
    <span>🤝 协作中 (${participants.length}人)</span>
    ${participants.map(p => `<span style="background:#2d4a6f;padding:1px 8px;border-radius:10px;font-size:11px;">${escapeHtml(p.name)}${p.student_id === room.initiator_id ? '(发起人)' : ''}</span>`).join('')}
    <span style="flex:1;"></span>
    ${isInit
      ? '<button id="collab-end-btn" style="font-size:11px;padding:2px 10px;background:#e06c75;color:#fff;border:none;border-radius:3px;cursor:pointer;">终止协作</button>'
      : '<button id="collab-leave-btn" style="font-size:11px;padding:2px 10px;background:transparent;color:#e5c07b;border:1px solid #e5c07b;border-radius:3px;cursor:pointer;">退出协作</button>'
    }
  `;
  const endBtn = $('#collab-end-btn');
  const leaveBtn = $('#collab-leave-btn');
  if (endBtn) endBtn.onclick = () => {
    confirmDlg('确定终止协作？所有协作者将被断开。', () => {
      collabSend({ type: 'collab-end' });
    });
  };
  if (leaveBtn) leaveBtn.onclick = () => {
    confirmDlg('确定退出协作？', () => {
      collabSend({ type: 'collab-leave' });
      State._collabRoom = null;
      State._collabPeerFocus = {};
      _updateCollabButton();
      _hideCollabStatusBar();
      toast('已退出协作');
    });
  };
}

function _hideCollabStatusBar() {
  const bar = $('#collab-status-bar');
  if (bar) bar.remove();
}

function _renderPeerList(peers) {
  if (!peers.length) return '<p style="color:#6b7280;font-size:12px;padding:8px;">暂无在线同学</p>';
  return peers.map(p => `
    <label style="display:flex;align-items:center;gap:8px;padding:6px 10px;cursor:pointer;border-radius:4px;font-size:13px;" onmouseover="this.style.background='#f3f4f6'" onmouseout="this.style.background=''">
      <input type="checkbox" class="collab-peer-cb" data-peer-id="${escapeHtml(p.student_id)}" style="width:16px;height:16px;accent-color:#61afef;" />
      <span>👤 ${escapeHtml(p.name)}</span>
    </label>
  `).join('');
}

function showCollabModal() {
  // 如果已在协作中，显示状态
  if (State._collabRoom) {
    _showCollabStatusBar();
    return;
  }

  // 终审十七批（P2）：用户主动发起协作时重置重连计数——原唯一复位条件是
  // 轮询中 enabled 从 false→true 的跳变，服务端恢复且协作保持开启时永不
  // 满足；断网/后端重启超过约 75 秒（5 次退避）后点「🤝 协作」永远提示
  // "协作连接不可用"，只能刷新整页。主动操作视为新的连接意图。
  State._collabRetries = 0;

  // 先检查协作是否启用，关闭时不建立 WebSocket。
  _getCollabStatus(true).then(status => {
    if (!status.enabled) {
      toast('教师未开启协作功能', 'warn');
      return;
    }
    if (status.in_collab) {
      State._collabRoom = status.room;
      _updateCollabButton();
      _showCollabStatusBar();
      return;
    }
    // 确保 WebSocket 已连接，再请求在线同学列表。
    collabConnect().then(ok => {
      if (ok) collabSend({ type: 'get-online-peers' });
    });

    modal('🤝 协作编程', `
      <div style="font-size:13px;">
        <p style="color:#6b7280;margin:0 0 12px;">选择在线同学发起协作，对方同意后可共同编辑代码。</p>
        <div style="margin-bottom:12px;">
          <h4 style="margin:0 0 8px;font-size:13px;">当前在线同学（同班、未在协作中）</h4>
          <div id="collab-peer-list" style="max-height:240px;overflow:auto;border:1px solid #e5e7eb;border-radius:6px;padding:4px;">
            ${_renderPeerList(State._collabPeers)}
          </div>
        </div>
      </div>
    `, (body) => {
      const checked = $$('.collab-peer-cb:checked', body);
      const targetIds = checked.map(cb => cb.dataset.peerId);
      if (!targetIds.length) {
        toast('请至少选择一位同学', 'warn');
        return false;
      }
      // 同步当前 cells 并发起协作
      const nb = State._notebook;
      _syncCellsFromEditors();
      const cellsData = nb.cells.map(c => ({
        // 终审修复：crypto 仅安全上下文（https/localhost）暴露——校园局域网
        // http://192.168.x.x 部署下直接访问 crypto.randomUUID 抛 ReferenceError，
        // 协作发起中断且无提示；先判 window.crypto 存在，回退 Math.random
        id: c.id || `cell_${Date.now()}_${(window.crypto && crypto.randomUUID ? crypto.randomUUID().slice(0, 8) : Math.random().toString(36).slice(2, 6))}`,
        cell_type: c.type,
        type: c.type,
        source: c.source || '',
        output: c.output || '',
      }));
      // 给没有 id 的 cell 赋值
      cellsData.forEach((cd, i) => { if (!nb.cells[i].id) nb.cells[i].id = cd.id; });
      const sendStart = async () => {
        const connected = await collabConnect();
        if (!connected) {
          toast('协作连接不可用，请稍后重试', 'error');
          return false;
        }
        collabSend({
          type: 'collab-start',
          cells: cellsData,
          target_ids: targetIds,
        });
        return true;
      };
      return sendStart();
    }, { okText: '申请协作' });
  }).catch(e => toast(e.message, 'error'));
}

function showCollabInvitation(fromId, fromName, roomId) {
  modal('🤝 协作邀请', `
    <div style="text-align:center;padding:16px 0;">
      <div style="font-size:40px;margin-bottom:12px;">🤝</div>
      <p style="font-size:15px;margin:0 0 8px;"><b>${escapeHtml(fromName)}</b> 邀请你加入协作编程</p>
      <p style="color:#6b7280;font-size:13px;margin:0;">同意后可共同编辑代码</p>
    </div>
  `, (body) => {
    collabSend({ type: 'collab-accept', room_id: roomId });
  }, { okText: '同意', hideCancel: false });
  // 拒绝按钮（终审修复：走 _closeModal 标准关闭——此前直接清空 modal-root，
  // 绕过 Esc/遮罩监听器移除与 onClose 清理，每次拒绝泄漏一对监听器；
  // _closeModal 内部已含媒体资源回收）
  const cancelBtn = $('#m-cancel');
  if (cancelBtn) {
    cancelBtn.textContent = '拒绝';
    cancelBtn.onclick = () => {
      collabSend({ type: 'collab-reject', room_id: roomId });
      const root = $('#modal-root');
      if (root._closeModal) { root._closeModal(); } else { _recycleModalMedia(root); root.innerHTML = ''; }
      toast('已拒绝邀请');
    };
  }
}

// ── Cell 同步辅助 ──

function _syncCellsFromEditors() {
  const nb = State._notebook;
  for (let i = 0; i < nb.cells.length; i++) {
    if (nb.cells[i].type === 'code' && window.CodeMirrorNB) {
      nb.cells[i].source = window.CodeMirrorNB.getValue(String(i));
    }
  }
}

function _updateCellEditor(idx, newSource) {
  const nb = State._notebook;
  if (idx < 0 || idx >= nb.cells.length) return;
  const cell = nb.cells[idx];
  // 协作模式光标保护：
  // - 如果该 cell 处于锁定态 → 强制覆盖（用户不能编辑，安全）
  // - 如果该 cell 刚被协作者释放（2s内）→ 强制覆盖（协作者刚同步了内容）
  // - 如果用户正在活跃编辑 → 跳过（保护光标）
  // - 如果用户停止输入 > 1.5s → 允许同步
  if (State._collabRoom && window.CodeMirrorNB) {
    // 修复 P2：锁状态以 cellId 为键——原实现以数组索引为键，cell 增删后索引
    // 漂移，锁判定会落到错误的 cell 上（与 _lockCellForPeer/_unlockCellForPeer 同步修改）
    const lockInfo = (State._cellLockedByPeer || {})[cell.id];
    const isLocked = lockInfo && !lockInfo.releasedAt;
    const justReleased = lockInfo && lockInfo.releasedAt && (Date.now() - lockInfo.releasedAt < 2000);
    const forceUpdate = isLocked || justReleased;
    if (!forceUpdate) {
      const cellEl = $$('.nb-cell')[idx];
      if (cellEl && cellEl.querySelector(':focus-within')) {
        const lastEdit = (State._cellLastEditTime || {})[cell.id] || 0;
        const idleMs = Date.now() - lastEdit;
        if (idleMs < 1500) return; // 用户正在活跃编辑，跳过
      }
    }
    // 远程覆盖完成后清除锁定标记
    if (forceUpdate) _unlockCellForPeer(cell.id);
  }
  if (cell.type === 'code' && window.CodeMirrorNB) {
    try {
      // 修复 H3：内容与当前编辑器一致时直接跳过，避免 setValue 触发 onChange
      // 把同一内容原样发回，两端交替回发形成无限回声循环
      if (window.CodeMirrorNB.getValue(String(idx)) === newSource) return;
      window.CodeMirrorNB.setValue(String(idx), newSource);
    } catch {}
  } else {
    const ta = document.querySelector(`.nb-source[data-idx="${idx}"], .nb-source-fallback[data-idx="${idx}"]`);
    if (ta) {
      if (ta.value === newSource) return;
      ta.value = newSource;
    }
  }
}

function _onCellEdit(cellId, newSource) {
  // 修复 P2：非协作状态直接返回——原实现无条件记录并写入积压队列，教师未开
  // 协作期间编辑过代码，之后进入协作会把历史陈旧内容整队广播（随后被全量
  // 同步覆盖，属脏数据）。State._collabRoom 在收到 collab-room-state 时赋值、
  // 离开/断开时清空，判定时机准确
  if (!State._collabRoom) return;
  // 记录最后编辑时间（用于协作光标保护）
  if (!State._cellLastEditTime) State._cellLastEditTime = {};
  State._cellLastEditTime[cellId] = Date.now();
  // 防抖发送 cell 更新
  if (State._cellUpdateTimers[cellId]) clearTimeout(State._cellUpdateTimers[cellId]);
  State._cellUpdateTimers[cellId] = setTimeout(() => {
    // 修复 P2：防抖窗口内退出协作则不再发送——防止陈旧消息进入积压队列，
    // 下次连接后被整队广播
    if (!State._collabRoom) return;
    // 修复 H3：与上次已发送内容一致时不再发送（配合 _updateCellEditor 的
    // 内容比对，彻底阻断远端更新原样发回的回声循环）
    if ((State._cellLastSentSource || {})[cellId] !== newSource) {
      if (!State._cellLastSentSource) State._cellLastSentSource = {};
      State._cellLastSentSource[cellId] = newSource;
      collabSend({ type: 'cell-update', cell_id: cellId, source: newSource });
    }
  }, 500);
}

function _onCellAdd(cell, afterId) {
  if (!State._collabRoom) return;
  collabSend({ type: 'cell-add', cell: { id: cell.id, cell_type: cell.type, type: cell.type, source: cell.source || '' }, after_id: afterId });
}

function _onCellDelete(cellId) {
  if (!State._collabRoom) return;
  collabSend({ type: 'cell-delete', cell_id: cellId });
}

// ── 按钮式编辑权控制 ──

function _startPeriodicSync() {
  _stopPeriodicSync();
  State._periodicSyncTimer = setInterval(() => {
    if (!State._myClaimedCell || !State._collabRoom) { _stopPeriodicSync(); return; }
    const nb = State._notebook;
    const cell = nb.cells.find(c => c.id === State._myClaimedCell);
    if (!cell) return;
    let src = cell.source;
    if (window.CodeMirrorNB) {
      const idx = nb.cells.indexOf(cell);
      try { src = window.CodeMirrorNB.getValue(String(idx)); } catch {}
    }
    if (src !== cell.source) cell.source = src;
    // V4.4.6（性能）：无变更不重发——此前每 2.5s 全量发送一次（即使内容未动），
    // 与防抖路径共用 _cellLastSentSource 比对
    if ((State._cellLastSentSource || {})[cell.id] === src) return;
    if (!State._cellLastSentSource) State._cellLastSentSource = {};
    State._cellLastSentSource[cell.id] = src;
    collabSend({ type: 'cell-update', cell_id: cell.id, source: src });
  }, 2500);
}
function _stopPeriodicSync() {
  if (State._periodicSyncTimer) { clearInterval(State._periodicSyncTimer); State._periodicSyncTimer = null; }
}

function _onClaimEditCell(cellId) {
  if (!State._collabRoom) return;
  // 释放之前声明的 cell
  if (State._myClaimedCell && State._myClaimedCell !== cellId) {
    collabSend({ type: 'edit-release', cell_id: State._myClaimedCell });
  }
  State._myClaimedCell = cellId;
  if (!State._collabClaimedCells) State._collabClaimedCells = {};
  // 修复 H1：原引用从未赋值的 State._myStudentId（恒为空），服务器回声的
  // from_id 为真实学号 → isMe 恒为 false → 自己的 cell 被锁死、无法释放编辑权。
  // 统一改用登录会话的 profile.id（与 8276 行同口径）
  State._collabClaimedCells[cellId] = {
    from_id: State.profile?.id || '',
    name: State.profile?.name || '我',
  };
  collabSend({ type: 'edit-claim', cell_id: cellId });
  _renderCellEditButtons();
  _startPeriodicSync();
}

function _onReleaseEditCell() {
  if (!State._collabRoom || !State._myClaimedCell) return;
  const cellId = State._myClaimedCell;
  _stopPeriodicSync();  // 停止定时同步
  // 清除防抖定时器和编辑时间记录，防止过时的 cell-update 在释放后发送
  if (State._cellUpdateTimers && State._cellUpdateTimers[cellId]) {
    clearTimeout(State._cellUpdateTimers[cellId]);
    delete State._cellUpdateTimers[cellId];
  }
  if (State._cellLastEditTime && State._cellLastEditTime[cellId]) {
    delete State._cellLastEditTime[cellId];
  }
  // 先做最终同步，再释放锁定
  const nb = State._notebook;
  const cell = nb.cells.find(c => c.id === cellId);
  if (cell) {
    let src = cell.source;
    if (window.CodeMirrorNB) {
      const idx = nb.cells.indexOf(cell);
      try { src = window.CodeMirrorNB.getValue(String(idx)); } catch {}
    }
    cell.source = src;
    collabSend({ type: 'cell-update', cell_id: cell.id, source: src });
  }
  // 最终同步完成后发释放消息
  collabSend({ type: 'edit-release', cell_id: cellId });
  // 立即清除本地声明状态（不等服务器回包），确保按钮立刻变化
  State._myClaimedCell = null;
  if (State._collabClaimedCells) delete State._collabClaimedCells[cellId];
  _renderCellEditButtons();
}

function _lockCellForPeer(cellId) {
  if (!State._cellLockedByPeer) State._cellLockedByPeer = {};
  // 修复 P2：锁状态以 cellId 为键——原实现以数组索引为键，cell 增删后索引
  // 漂移，锁会落到错误的 cell；渲染/判定时按 cellId 在 nb.cells 中定位索引
  State._cellLockedByPeer[cellId] = { since: Date.now() };
  const nb = State._notebook;
  const idx = nb ? nb.cells.findIndex(c => c.id === cellId) : -1;
  const cellEl = idx >= 0 ? $$('.nb-cell')[idx] : null;
  if (!cellEl) return;
  cellEl.style.opacity = '0.7';
  // 遮罩层
  const old = cellEl.querySelector('.collab-lock-overlay');
  if (old) old.remove();
  const overlay = document.createElement('div');
  overlay.className = 'collab-lock-overlay';
  overlay.style.cssText = 'position:absolute;top:0;left:0;right:0;bottom:0;z-index:50;background:rgba(0,0,0,0.04);cursor:not-allowed;';
  overlay.title = '协作者正在编辑此 cell，点击可查看但不可编辑';
  cellEl.style.position = cellEl.style.position || 'relative';
  cellEl.appendChild(overlay);
  // 立即 blur 已聚焦的元素，防止继续输入
  try {
    const focused = cellEl.querySelector(':focus-within');
    if (focused && focused.blur) focused.blur();
    if (document.activeElement && cellEl.contains(document.activeElement)) {
      document.activeElement.blur();
    }
  } catch {}
}

function _unlockCellForPeer(cellId) {
  if (State._cellLockedByPeer) {
    // 修复 P2：同 _lockCellForPeer，锁状态以 cellId 为键
    State._cellLockedByPeer[cellId] = { since: 0, releasedAt: Date.now() }; // 标记为刚释放
  }
  const nb = State._notebook;
  const idx = nb ? nb.cells.findIndex(c => c.id === cellId) : -1;
  const cellEl = idx >= 0 ? $$('.nb-cell')[idx] : null;
  if (!cellEl) return;
  cellEl.style.opacity = '';
  const overlay = cellEl.querySelector('.collab-lock-overlay');
  if (overlay) overlay.remove();
}

function _renderCellEditButtons() {
  // 移除旧的按钮
  $$('.collab-edit-btn').forEach(el => el.remove());
  if (!State._collabRoom) return;
  if (!State._collabClaimedCells) State._collabClaimedCells = {};
  const nb = State._notebook;
  const claimed = State._collabClaimedCells;
  const cellsRoot = $('#nb-cells');
  if (!cellsRoot) return;
  const cellEls = cellsRoot.querySelectorAll('.nb-cell');
  nb.cells.forEach((cell, idx) => {
    const cellEl = cellEls[idx];
    if (!cellEl) return;
    const toolbar = cellEl.querySelector('div'); // cell header toolbar
    if (!toolbar) return;
    const cellId = cell.id;

    const btnArea = toolbar.querySelector('span[style*="flex:1"]');
    const insertBefore = btnArea || toolbar.lastElementChild;
    const btn = document.createElement('button');
    btn.className = 'collab-edit-btn btn btn-sm';

    if (claimed[cellId]) {
      const claimer = claimed[cellId];
      // 修复 H1：myId 统一取登录会话 profile.id（State._myStudentId 从未赋值）
      const myId = State.profile?.id || '';
      const isMe = claimer.from_id === myId;
      if (isMe) {
        // 修复 P2：锁状态已改 cellId 为键，按 cellId 传参（原传 idx）
        _unlockCellForPeer(cell.id);
        cellEl.style.opacity = '';
        btn.style.cssText = 'font-size:10px;padding:2px 8px;background:#059669;color:#fff;border:none;border-radius:3px;margin-left:4px;cursor:pointer;';
        btn.textContent = '✅ 完成';
        btn.title = '点击释放编辑权并同步内容';
        btn.disabled = false;
        btn.onclick = () => _onReleaseEditCell();
      } else {
        _lockCellForPeer(cell.id);
        cellEl.style.opacity = '0.7';
        btn.style.cssText = 'font-size:10px;padding:2px 8px;background:#f59e0b;color:#78350f;border:none;border-radius:3px;margin-left:4px;';
        btn.textContent = `🔒 ${claimer.name || '协作者'}`;
        btn.title = `${claimer.name || '协作者'} 正在编辑，暂时无法修改`;
        btn.disabled = true;
      }
    } else {
      // 修复 P2：同上传参改为 cellId
      _unlockCellForPeer(cell.id);
      cellEl.style.opacity = '';
      btn.style.cssText = 'font-size:10px;padding:2px 8px;background:#3b82f6;color:#fff;border:none;border-radius:3px;margin-left:4px;cursor:pointer;';
      btn.textContent = '✏️ 编辑';
      btn.title = '点击声明编辑权（防止协作者冲突）';
      btn.disabled = false;
      btn.onclick = () => _onClaimEditCell(cellId);
    }
    toolbar.insertBefore(btn, insertBefore?.nextSibling || null);
  });
}

// ── 教师端协作管理标签页 ──

async function tabCollab(c) {
  const myGen = _adminTabGen;
  let settings = null, sessions = null, redisSettings = null;
  // 各 API 独立加载，一个失败不影响其它区域显示。
  // 终审修复（P2-3）：接口失败不再静默降级为"已关闭/未启用"——界面误导
  // 且写按钮仍可点击并真实覆盖配置。现记录错误渲染横幅 + 禁用写操作按钮。
  let loadError = null;
  try { settings = await api('/admin/collab/settings'); } catch (e) { loadError = `全局设置加载失败：${e.message}`; }
  if (_adminTabGen !== myGen) return;
  try { sessions = await api('/admin/collab/sessions'); } catch (e) { sessions = null; }
  if (_adminTabGen !== myGen) return;
  try { redisSettings = await api('/admin/collab/redis-settings'); } catch (e) { if (!loadError) loadError = `Redis 设置加载失败：${e.message}`; }
  if (_adminTabGen !== myGen) return;

  // 加载失败时使用安全占位值渲染（按钮随后禁用）
  settings = settings || { enabled: false, max_collaborators: 5, same_class_only: true };
  redisSettings = redisSettings || { enabled: false };
  const active = sessions?.active || [];
  const recent = sessions?.recent || [];
  const disableWrites = loadError ? ' disabled' : '';

  c.innerHTML = `
    <div class="card">
      <div class="toolbar"><h2>🤝 协作管理</h2></div>

      ${loadError ? `<div style="background:#fef2f2;border:1px solid #fecaca;color:#991b1b;border-radius:8px;padding:10px 14px;margin:0 0 14px;font-size:13px;">⚠️ ${escapeHtml(loadError)} —— 以下为默认展示，全部修改/开关按钮已禁用，请刷新页面重试</div>` : ''}

      <div style="margin-bottom:24px;">
        <h3 style="font-size:14px;margin:0 0 12px;">全局设置</h3>
        <div style="display:flex;align-items:stretch;gap:12px;margin-bottom:14px;">
          <div style="flex:1;border:1px solid ${settings.enabled ? '#86efac' : '#fecaca'};background:${settings.enabled ? '#f0fdf4' : '#fef2f2'};border-radius:8px;padding:12px 14px;">
            <div style="font-size:14px;font-weight:700;color:${settings.enabled ? '#166534' : '#991b1b'};">学生端协作：${settings.enabled ? '已开启' : '已关闭'}</div>
            <div id="collab-combo-status" style="font-size:12px;color:#6b7280;margin-top:6px;line-height:1.6;">
              ${settings.enabled
                ? (redisSettings.enabled
                  ? `✅ 协作已开启 + Redis 已启用 → <strong>支持多 worker</strong>（协作状态通过 Redis Pub/Sub 跨进程共享）。<br>学生可在 Notebook 中发起协作邀请。`
                  : `⚠️ 协作已开启但 Redis 未启用 → <strong>必须单 worker（--workers 1）</strong>。<br>协作状态保存在进程内存中，多 worker 互联会异常。如需多 worker + 协作，请启用下方「Redis 缓存」。`)
                : `协作已关闭，后端 workers 可设为 <strong>4</strong>（默认），无需修改。`}
            </div>
          </div>
          <button class="btn ${settings.enabled ? 'btn-danger' : ''}" id="collab-global-toggle"${disableWrites} style="min-width:150px;">${settings.enabled ? '关闭学生协作' : '开启学生协作'}</button>
        </div>
        <div style="display:flex;flex-direction:column;gap:12px;">
          <div style="display:flex;align-items:center;gap:8px;font-size:13px;">
            <span>最大协作者数：</span>
            <input type="number" id="collab-max" value="${settings.max_collaborators || 5}" min="1" max="20" style="width:60px;padding:4px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;" />
          </div>
          <label style="display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer;">
            <input type="checkbox" id="collab-same-class" ${settings.same_class_only !== false ? 'checked' : ''} style="width:18px;height:18px;accent-color:#4f46e5;" />
            <span>仅限同班协作</span>
          </label>
          <button class="btn" id="collab-save-settings"${disableWrites} style="width:fit-content;">保存协作参数</button>
        </div>
      </div>

      <div style="margin-bottom:24px;" id="collab-redis-section">
        <h3 style="font-size:14px;margin:0 0 12px;">🗄️ Redis 缓存 <span style="font-size:11px;color:#6b7280;font-weight:400;">（${redisSettings.enabled ? '已启用' : '多 worker 部署时建议启用'}）</span></h3>
        <div style="display:flex;align-items:stretch;gap:12px;margin-bottom:14px;">
          <div id="redis-status-card" style="flex:1;border:1px solid ${redisSettings.enabled ? '#86efac' : '#e5e7eb'};background:${redisSettings.enabled ? '#f0fdf4' : '#f9fafb'};border-radius:8px;padding:12px 14px;">
            <div id="redis-status-title" style="font-size:14px;font-weight:700;color:${redisSettings.enabled ? '#166534' : '#6b7280'};">Redis 缓存：${redisSettings.enabled ? '已启用' : '未启用（本地内存缓存）'}</div>
            <div id="redis-status-text" style="font-size:12px;color:#6b7280;margin-top:6px;line-height:1.6;">
              ${redisSettings.enabled
                ? `连接至 ${escapeHtml(redisSettings.host || '127.0.0.1')}:${redisSettings.port || 6379} DB${redisSettings.db || 0}。<br>✅ 业务缓存 + 协作状态均通过 Redis 跨进程共享，<strong>支持多 worker + 协作同时开启</strong>。`
                : `使用进程内本地内存缓存。<br>⚠️ <strong>多 worker 未开 Redis 时</strong>：各 worker 缓存独立可能短暂不一致。<br>⚠️ <strong>开启协作未开 Redis 时</strong>：必须单 worker（--workers 1），协作状态无法跨进程。<br>💡 开启 Redis 可同时解决以上两个限制。`}
            </div>
          </div>
          <button class="btn ${redisSettings.enabled ? 'btn-danger' : ''}" id="redis-toggle"${disableWrites} style="min-width:150px;">${redisSettings.enabled ? '关闭 Redis' : '开启 Redis'}</button>
        </div>
        <div id="redis-config-form" style="display:${redisSettings.enabled ? 'block' : 'none'};border:1px solid #e5e7eb;border-radius:8px;padding:14px;background:#fafafa;">
          <div style="display:flex;gap:12px;flex-wrap:wrap;align-items:flex-end;">
            <div class="form-group" style="flex:2;min-width:160px;">
              <label style="font-size:12px;color:#6b7280;">服务器地址</label>
              <input type="text" id="redis-host" value="${escapeHtml(redisSettings.host || '127.0.0.1')}" placeholder="127.0.0.1" style="width:100%;padding:6px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;" />
            </div>
            <div class="form-group" style="flex:1;min-width:80px;">
              <label style="font-size:12px;color:#6b7280;">端口</label>
              <input type="number" id="redis-port" value="${redisSettings.port || 6379}" min="1" max="65535" style="width:100%;padding:6px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;" />
            </div>
            <div class="form-group" style="flex:1;min-width:70px;">
              <label style="font-size:12px;color:#6b7280;">DB</label>
              <input type="number" id="redis-db" value="${redisSettings.db || 0}" min="0" max="15" style="width:100%;padding:6px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;" />
            </div>
            <div class="form-group" style="flex:2;min-width:140px;">
              <label style="font-size:12px;color:#6b7280;">密码（可选）</label>
              <!-- 修复：后端不再回传明文（返回掩码标记如 __set__）；value 恒为空不回显，
                   已设置密码时用 placeholder 提示，保存时输入框留空=不修改（省略 password 字段） -->
              <input type="password" id="redis-password" value="" placeholder="${redisSettings.password ? '已设置（留空表示不修改）' : '留空表示无密码'}" style="width:100%;padding:6px 8px;border:1px solid #d1d5db;border-radius:4px;font-size:13px;" />
            </div>
            <div style="display:flex;gap:8px;padding-bottom:2px;">
              <button class="btn btn-sm" id="redis-test-conn"${disableWrites} style="white-space:nowrap;">🔍 测试连接</button>
              <button class="btn btn-sm" id="redis-save-settings"${disableWrites} style="white-space:nowrap;">💾 保存配置</button>
            </div>
          </div>
          <div id="redis-test-result" style="margin-top:10px;font-size:12px;display:none;"></div>
        </div>
      </div>

      <div style="margin-bottom:24px;">
        <h3 style="font-size:14px;margin:0 0 12px;">当前活跃协作 (${active.length})</h3>
        ${active.length ? `
          <div style="display:flex;gap:8px;margin-bottom:12px;">
            <button class="btn btn-danger btn-sm" id="collab-terminate-all"${disableWrites}>全部终止</button>
          </div>
          <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead><tr style="background:#f3f4f6;">
              <th style="padding:8px;text-align:left;border-bottom:1px solid #e5e7eb;">发起人</th>
              <th style="padding:8px;text-align:left;border-bottom:1px solid #e5e7eb;">参与者</th>
              <th style="padding:8px;text-align:left;border-bottom:1px solid #e5e7eb;">创建时间</th>
              <th style="padding:8px;text-align:left;border-bottom:1px solid #e5e7eb;">操作</th>
            </tr></thead>
            <tbody>
              ${active.map(s => `
                <tr>
                  <td style="padding:8px;border-bottom:1px solid #f3f4f6;">${escapeHtml(s.initiator_name)}${s.participants?.length > 1 ? '' : ' (等待中)'}</td>
                  <td style="padding:8px;border-bottom:1px solid #f3f4f6;">${(s.participants||[]).map(p => escapeHtml(p.name)).join(', ') || '-'}</td>
                  <td style="padding:8px;border-bottom:1px solid #f3f4f6;">${fmtTime(s.created_at)}</td>
                  <td style="padding:8px;border-bottom:1px solid #f3f4f6;"><button class="btn btn-danger btn-sm" data-terminate="${escapeHtml(s.room_id)}">终止</button></td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        ` : '<p style="color:#6b7280;font-size:13px;">当前没有活跃的协作会话</p>'}
      </div>

      <div>
        <h3 style="font-size:14px;margin:0 0 12px;">最近已结束</h3>
        ${recent.length ? `
          <div style="display:flex;gap:8px;margin-bottom:12px;">
            <button class="btn btn-danger btn-sm" id="collab-clear-history"${disableWrites}>清除历史记录</button>
          </div>
          <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead><tr style="background:#f3f4f6;">
              <th style="padding:8px;text-align:left;border-bottom:1px solid #e5e7eb;">发起人</th>
              <th style="padding:8px;text-align:left;border-bottom:1px solid #e5e7eb;">结束时间</th>
              <th style="padding:8px;text-align:left;border-bottom:1px solid #e5e7eb;">结束原因</th>
            </tr></thead>
            <tbody>
              ${recent.map(s => `
                <tr>
                  <td style="padding:8px;border-bottom:1px solid #f3f4f6;">${escapeHtml(s.initiator_name || '')}</td>
                  <td style="padding:8px;border-bottom:1px solid #f3f4f6;">${fmtTime(s.ended_at)}</td>
                  <td style="padding:8px;border-bottom:1px solid #f3f4f6;">${s.end_reason === 'initiator' ? '发起人终止' : (s.end_reason === 'admin' || s.end_reason === 'admin-terminate') ? '管理员终止' : s.end_reason === 'disabled' ? '关闭协作' : s.end_reason || '-'}</td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        ` : '<p style="color:#6b7280;font-size:13px;">暂无历史记录</p>'}
      </div>
    </div>`;

  // 全局启停
  $('#collab-global-toggle').onclick = () => {
    const nextEnabled = !settings.enabled;
    const doToggle = async () => {
      try {
        const r = await api('/admin/collab/settings', {
          method: 'PUT',
          body: JSON.stringify({ enabled: nextEnabled }),
        });
        if (nextEnabled) {
          toast('学生协作已开启');
        } else {
          toast(`学生协作已关闭，已终止 ${r.terminated || 0} 个活跃协作`);
        }
        loadAdminTab('collab');
      } catch (e) { toast(e.message, 'error'); }
    };
    if (settings.enabled) {
      confirmDlg(`确定关闭学生端协作？当前有 ${active.length} 个活跃协作，关闭后会立即终止。`, doToggle);
    } else {
      doToggle();
    }
  };

  // 保存参数
  $('#collab-save-settings').onclick = async () => {
    try {
      await api('/admin/collab/settings', {
        method: 'PUT',
        body: JSON.stringify({
          max_collaborators: parseInt($('#collab-max').value) || 5,
          same_class_only: $('#collab-same-class').checked,
        }),
      });
      toast('协作参数已保存');
    } catch (e) { toast(e.message, 'error'); }
  };

  // 终止全部
  const terminateAllBtn = $('#collab-terminate-all');
  if (terminateAllBtn) terminateAllBtn.onclick = () => {
    confirmDlg('确定终止所有活跃协作？', async () => {
      try {
        const r = await api('/admin/collab/terminate-all', { method: 'POST' });
        toast(`已终止 ${r.terminated} 个协作`);
        loadAdminTab('collab');
      } catch (e) { toast(e.message, 'error'); }
    });
  };

  // 单个终止
  $$('[data-terminate]').forEach(btn => {
    btn.onclick = () => {
      confirmDlg('确定终止此协作？', async () => {
        try {
          await api('/admin/collab/terminate', { method: 'POST', body: JSON.stringify({ room_id: btn.dataset.terminate }) });
          toast('已终止');
          loadAdminTab('collab');
        } catch (e) { toast(e.message, 'error'); }
      });
    };
  });

  // 清除历史记录
  const clearHistoryBtn = $('#collab-clear-history');
  if (clearHistoryBtn) clearHistoryBtn.onclick = () => {
    confirmDlg('确定清除所有已结束的协作历史记录？此操作不可恢复。', async () => {
      try {
        const r = await api('/admin/collab/clear-history', { method: 'POST' });
        toast(`已清除 ${r.deleted} 条记录`);
        loadAdminTab('collab');
      } catch (e) { toast(e.message, 'error'); }
    });
  };

  // ── Redis 配置 ──

  // 开关 Redis（原地更新，不触发整页重载）
  $('#redis-toggle').onclick = async () => {
    const nextEnabled = !redisSettings.enabled;
    try {
      const r = await api('/admin/collab/redis-settings', {
        method: 'PUT',
        body: JSON.stringify({ enabled: nextEnabled }),
      });
      redisSettings = r.settings;
      toast(nextEnabled ? 'Redis 已启用，缓存已切换到 Redis' : 'Redis 已关闭，缓存已切回本地内存');
      // 原地更新开关按钮和配置表单
      const btn = $('#redis-toggle');
      if (btn) {
        btn.textContent = redisSettings.enabled ? '关闭 Redis' : '开启 Redis';
        btn.className = 'btn' + (redisSettings.enabled ? ' btn-danger' : '');
      }
      const form = $('#redis-config-form');
      if (form) form.style.display = redisSettings.enabled ? 'block' : 'none';
      // 更新状态卡片外观
      const card = $('#redis-status-card');
      if (card) {
        card.style.borderColor = redisSettings.enabled ? '#86efac' : '#e5e7eb';
        card.style.background = redisSettings.enabled ? '#f0fdf4' : '#f9fafb';
      }
      const titleEl2 = $('#redis-status-title');
      if (titleEl2) {
        titleEl2.style.color = redisSettings.enabled ? '#166534' : '#6b7280';
        titleEl2.textContent = 'Redis 缓存：' + (redisSettings.enabled ? '已启用' : '未启用（本地内存缓存）');
      }
      // 更新状态描述
      const statusEl = $('#redis-status-text');
      if (statusEl) {
        statusEl.innerHTML = redisSettings.enabled
          ? `连接至 ${escapeHtml(redisSettings.host || '127.0.0.1')}:${redisSettings.port || 6379} DB${redisSettings.db || 0}。<br>✅ 业务缓存 + 协作状态均通过 Redis 跨进程共享，<strong>支持多 worker + 协作同时开启</strong>。`
          : `使用进程内本地内存缓存。<br>⚠️ <strong>多 worker 未开 Redis 时</strong>：各 worker 缓存独立可能短暂不一致。<br>⚠️ <strong>开启协作未开 Redis 时</strong>：必须单 worker（--workers 1），协作状态无法跨进程。<br>💡 开启 Redis 可同时解决以上两个限制。`;
      }
      // 更新标题
      const titleEl = document.querySelector('#collab-redis-section h3');
      if (titleEl) titleEl.innerHTML = `🗄️ Redis 缓存 <span style="font-size:11px;color:#6b7280;font-weight:400;">（${redisSettings.enabled ? '已启用' : '多 worker 部署时建议启用'}）</span>`;
      // 同时更新上方协作状态提示中对 Redis 状态的引用
      const comboEl = document.querySelector('#collab-combo-status');
      if (comboEl && settings) {
        comboEl.innerHTML = settings.enabled
          ? (redisSettings.enabled
            ? `✅ 协作已开启 + Redis 已启用 → <strong>支持多 worker</strong>（协作状态通过 Redis Pub/Sub 跨进程共享）。<br>学生可在 Notebook 中发起协作邀请。`
            : `⚠️ 协作已开启但 Redis 未启用 → <strong>必须单 worker（--workers 1）</strong>。<br>协作状态保存在进程内存中，多 worker 互联会异常。如需多 worker + 协作，请启用下方「Redis 缓存」。`)
          : `协作已关闭，后端 workers 可设为 <strong>4</strong>（默认），无需修改。`;
      }
    } catch (e) { toast(e.message, 'error'); }
  };

  // 保存 Redis 配置
  $('#redis-save-settings').onclick = async () => {
    const host = $('#redis-host')?.value?.trim() || '127.0.0.1';
    const port = parseInt($('#redis-port')?.value) || 6379;
    const db = parseInt($('#redis-db')?.value) || 0;
    const body = { host, port, db };
    // 修复：密码不回显明文，输入框为空=沿用已保存密码 → 请求体省略 password 字段（后端"空值=不修改"约定）
    const pwdInput = $('#redis-password')?.value || '';
    if (pwdInput) body.password = pwdInput;
    if (!host) return toast('请输入 Redis 服务器地址', 'warn');
    try {
      await api('/admin/collab/redis-settings', {
        method: 'PUT',
        body: JSON.stringify(body),
      });
      toast('Redis 配置已保存');
      loadAdminTab('collab');
    } catch (e) { toast(e.message, 'error'); }
  };

  // 测试 Redis 连接
  $('#redis-test-conn').onclick = async () => {
    const host = $('#redis-host')?.value?.trim() || '127.0.0.1';
    const port = parseInt($('#redis-port')?.value) || 6379;
    const db = parseInt($('#redis-db')?.value) || 0;
    // 修复：同上——输入框为空时不携带 password（未设置密码 / 需重输已保存密码才能验证）
    const pwdInput = $('#redis-password')?.value || '';
    const testBody = { host, port, db };
    if (pwdInput) testBody.password = pwdInput;
    const btn = $('#redis-test-conn');
    const resultEl = $('#redis-test-result');
    btn.disabled = true; btn.textContent = '测试中…';
    if (resultEl) { resultEl.style.display = 'block'; resultEl.innerHTML = '<span style="color:#6b7280;">⏳ 正在测试连接…</span>'; }
    try {
      const r = await api('/admin/collab/redis-test', {
        method: 'POST',
        body: JSON.stringify(testBody),
      });
      if (resultEl) resultEl.innerHTML = `<span style="color:#16a34a;">✅ 连接成功！Redis ${escapeHtml(r.redis_version)}，运行 ${r.uptime_days} 天，内存占用 ${escapeHtml(r.used_memory_human)}</span>`;
    } catch (e) {
      if (resultEl) resultEl.innerHTML = `<span style="color:#ef4444;">❌ ${escapeHtml(e.message)}</span>`;
    } finally { btn.disabled = false; btn.textContent = '🔍 测试连接'; }
  };
}

// V4.4.5：页面卸载（刷新/关闭标签页）时主动中止进行中的 SSE 请求并断开
// 协作 WebSocket——刷新时进行中请求虽会随浏览器断连，但主动 abort 使服务端
// 立即感知（后端的 detect_disconnect 兜底不再需要等待超时），减少残留任务。
// 仅 pagehide（真正卸载）触发；visibilitychange（切后台不卸载）不断开。
window.addEventListener('pagehide', () => {
  if (State.pendingAbort) {
    try { State.pendingAbort(); } catch (e) {}
    State.pendingAbort = null;
  }
  collabDisconnect();
});

// ============= 启动 =============
render();