'use strict';

const $ = id => document.getElementById(id);
const all = selector => document.querySelectorAll(selector);
const remaining = deadline => Math.max(0, Math.ceil((deadline - performance.now()) / 1000));
const isRemote = location.protocol === 'https:';
$('connection').textContent = isRemote ? 'HTTPS 连接' : '本机连接';

const labels = {
  login: '登录控制台', logout: '退出登录', acquire: '获取控制权', release: '释放控制',
  stop: '停止控制', expired: '控制到期', screen: '获取截图', tree:'读取控件树', click: '鼠标点击',
  scroll: '鼠标滚动', key: '发送按键', text: '发送文字', move:'移动悬停', drag:'拖拽',
  observe: '高清观察', batch: '批量操作', action: '执行动作', element:'元素操作',
  window:'窗口切换', windows:'窗口列表', clipboard:'读取本次复制'
};
const messages = {
  element_changed:'控件已失效，请重新读取控件树', element_unavailable:'控件不可用',
  window_changed:'目标窗口已变化，请重新选择', unsupported_element_action:'当前控件不支持该操作',
  stale_window:'窗口已变更，请重新选择', window_unavailable:'窗口不可用',
  clipboard_unavailable:'没有可读取的复制内容', clipboard_changed:'剪贴板已变化，已取消读取',
  expectation_failed:'未检测到预期的界面变化', unsupported_action:'控件不支持此动作',
  action_not_found: '当前会话没有此回执，执行结果未知',
  interrupted: '回执处理被中断，执行结果未知',
  in_progress: '已有动作正在执行，请等待回执', stopped: '控制已停止',
  screen_changed: '分辨率、显示器布局或缩放已变化', focus_changed: '前台窗口或输入焦点已改变',
  target_changed: '操作目标区域已变化', target_occluded: '操作目标已被遮挡',
  element_occluded: '目标控件已被遮挡，请重新读取控件树',
  history_missing: '观察帧差分记录已缺失，请核对当前画面',
  capture_stale: '屏幕捕获已过期，请等待重新同步',
  disconnected: '连接中断', capture_failed: '捕获失败，请等待重新同步',
  login_required: '会话已结束，请重新登录', invalid_password: '访问口令有误',
  csrf: '会话校验失败，请刷新页面', origin: '请求来源不匹配',
  invalid_input: '请检查动作参数或按键名称', locked: '设备正由其他会话控制',
  no_control: '请先获取控制权', stale_frame: '画面已过期或失步，请等待同步后核对',
  duplicate_action: '重复动作已拒绝', invalid_region: '区域必须位于桌面内',
  invalid_point: '坐标不在可用显示器内', desktop_unavailable: '桌面不可用，请检查 Windows 会话',
  action_failed: '动作未完整执行，请核对实时画面', rate_limit: '尝试次数过多，请稍后再试',
  session_limit: '当前会话过多，请退出未使用的会话'
};

let csrf = '', lease = 'free', leaseEnd = 0, frame = null, streaming = false, uncertain = false;
let zoom = 1, pending = false, revision = 0;
let direct = true, deviceScreen = null;
const mine = () => lease === 'mine' && remaining(leaseEnd) > 0;
function currentCanvas(windowOnly = false) {
  if (!mine() || !streaming || !frame || !live.valid(frame.frame_id, windowOnly)) return false;
  const canvas = $('screen'), {width, height, region, screen} = frame;
  return canvas.width === width && canvas.height === height &&
    width === screen.width && height === screen.height &&
    ['x','y','width','height'].every(k => screen[k] === region[k]);
}
const valid = (windowOnly = false) => !uncertain && currentCanvas(windowOnly);
// Keep only a version and continuity marker, never the old pixel buffer or UIA tree.
let generation = 0;
const observationRef = (id = frame?.frame_id) => ({id, generation});
const needsReview = ref => !ref?.id || ref.generation !== generation || !!ref.rejected;
let manual = {};

function initializeWait() {
  const field = $('waitMs');
  if (!field.value.trim() && !field.validity.badInput) field.value = '150';
}
initializeWait();
$('settings').addEventListener('close', initializeWait);
window.addEventListener('pageshow', initializeWait);
const diagnosticsPanel = typeof ConnectionDiagnostics === 'function' && $('diagnostics') ?
  new ConnectionDiagnostics() : null;
const live = new LiveScreen($('screen'), $('pointerCanvas'), {
  api, onFrame, onState, onDiagnostics: data => diagnosticsPanel?.update(data)
});

const profileNames = {ai:'AI 节流',balanced:'平衡',smooth:'流畅'};
let limits = {ai:{fps:8,mbps:2},balanced:{fps:15,mbps:4},smooth:{fps:30,mbps:8}};
function configureDisplay(adaptive, profiles, defaultMode) {
  live.adaptive = adaptive === true && typeof live.setProfile === 'function';
  $('profilePicker').hidden = !live.adaptive;
  if (!live.adaptive) return;
  if (profiles) limits = profiles;
  if (defaultMode && defaultMode !== live.profile) live.setProfile(defaultMode);
  for (const option of $('streamProfile').options) {
    const selected = limits[option.value];
    if (!selected || !Number.isFinite(selected.mbps) || !Number.isFinite(selected.fps)) continue;
    const label = profileNames[option.value] + ' · ' + selected.mbps + ' Mbps';
    if (option.textContent !== label) option.textContent = label;
    option.title = '目标 ' + selected.fps + ' fps，实际速率取决于画面与网络';
  }
  $('streamProfile').value = live.profile;
  showBudget();
}

function showBudget() {
  const profile = limits[live.profile];
  $('diagBudget').textContent = !live.adaptive || !profile ? '原版画面协议' :
    profileNames[live.profile] + ' · 目标 ' + profile.fps + ' fps / ' + profile.mbps + ' Mbps';
  $('streamProfile').title = $('diagBudget').textContent + '。更改模式会重新连接画面';
}

$('streamProfile').onchange = () => {
  if (!live.adaptive || !canChangeConnection()) return;
  press = null;
  stopSelection();
  live.setProfile($('streamProfile').value);
  showBudget();
  render();
};

$('syncLatest').onclick = () => {
  if (!mine() || pending || (streaming && !live.canSync?.())) return;
  press = null;
  stopSelection();
  if (!streaming) startScreen();
  else live.reset(live.link,true);
  render();
};

const compatToggle = $('compatMode');
const isCompatMode = value => value === 'compat' || value === 'https';
const canChangeConnection = () => !!csrf && !pending && (!streaming || mine()) &&
  typeof live.setMode === 'function';

function changeConnection(value) {
  if (!canChangeConnection() || (isCompatMode(value) && !live.supportsCompat)) return;
  // Cancel a pending local gesture before replacing the image session. The
  // receipt and any uncertainty about a prior action must survive reconnects.
  press = null;
  stopSelection();
  live.setMode(value);
  render();
}

if (compatToggle && live.supportsCompat) {
  compatToggle.hidden = false;
  compatToggle.onclick = () => changeConnection(isCompatMode(live.mode) ? 'auto' : 'compat');
  for (const option of $('connectionMode').options) {
    if (!isCompatMode(option.value)) continue;
    option.hidden = option.disabled = false;
    if (!isRemote) option.textContent = option.textContent.replace('WSS','WS').replace('HTTPS','HTTP');
  }
}

// Apply server defaults once per login or reload. Status polling must not
// silently undo a user's chosen transport or switch profiles mid-stream.
function configureConnection({portable, rtc_enabled, recover}) {
  live.portable = portable === true;
  live.rtcEnabled = rtc_enabled !== false;
  live.recover = recover !== false;
  if (compatToggle) compatToggle.hidden = !live.supportsCompat || !live.rtcEnabled;
  for (const option of $('connectionMode').options) {
    if (!isCompatMode(option.value)) {
      option.hidden = option.disabled = !live.rtcEnabled;
    }
    if (live.portable && option.value === 'compat') {
      option.textContent = isRemote ? '自动 · WSS / HTTPS' : '自动 · WS / HTTP';
    }
    if (live.portable && option.value === 'auto') option.textContent = 'WebRTC 优先';
  }
  if (live.portable || !live.rtcEnabled) live.setMode('compat');
}

function streamBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return '—';
  const units = ['B','KiB','MiB','GiB','TiB'];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) { bytes /= 1024; unit++; }
  return bytes.toFixed(unit === 0 ? 0 : bytes < 10 ? 2 : 1) + ' ' + units[unit];
}

function streamDelay(ms) {
  return Number.isFinite(ms) && ms >= 0 ? (ms < 1 ? '<1' : Math.round(ms)) + ' ms' : '—';
}

function frameDuration(ms) {
  if (!Number.isFinite(ms) || ms < 0) return '—';
  if (ms < 1000) return streamDelay(ms);
  if (ms < 60000) return (ms/1000).toFixed(1) + ' s';
  return Math.floor(ms/60000) + ' 分 ' + Math.floor(ms/1000%60) + ' 秒';
}

function setReading(id, value, style = '') {
  const el = $(id);
  if (el.textContent !== value) el.textContent = value;
  if (el.className !== style) el.className = style;
}

function qualityMetrics(data) {
  const {state, open, responding, captureHealthy, healthy, congested, delayed, lagging, lossless, metrics:m={}} = data;
  const idle = state==='idle' || state==='offline';
  const count = value => Number.isSafeInteger(value) && value >= 0 ? value.toLocaleString('zh-CN') : '—';
  const rate = value => Number.isFinite(value) && value >= 0 ? value.toFixed(1)+' fps' : '—';
  const captureIssue = captureHealthy === false;
  const slow = !!congested && !captureIssue;
  const stale = state==='stale';
  const recovering = state==='recovering';
  const channel = state==='idle' ? '未开启' : state==='offline' ? '已断开' :
    !open ? '协商中' : !responding ? '探测中' : data.route==='—' ? '已连接' : data.route;
  const capture = captureHealthy == null ? '待确认' : captureIssue ? '采集异常' : '正常';
  const freshness = idle ? '无画面' : state==='connecting' ? '等待首帧' :
    recovering ? '失步恢复中' :
    stale ? '已过期' : state==='static' ? '静止 · 已同步' :
    m.repairing ? '清晰恢复中' : lagging ? '更新滞后' : delayed ? '正在更新' : '已同步';
  const title = state==='idle' ? '未连接' : state==='offline' ? '画面通道断开' :
    recovering ? '失步恢复中' :
    captureIssue && stale ? '捕获异常 · 画面过期' : stale && !responding ? '画面探测超时' :
    stale ? '画面过期 · 等待同步' : slow ? '画面链路拥堵' : lagging ? '画面更新滞后' : state==='connecting' ? '正在同步' :
    state==='static' ? '静止 · 已同步' : m.repairing ? '清晰恢复中' : '画面正在更新';
  const status = $('captureState');
  status.dataset.delayed = String((slow || lagging) && !stale);
  setReading('diagChannel',channel,responding ? 'good' : state==='offline' ? 'error' : '');
  setReading('diagCapture',capture,captureIssue ? 'error' : captureHealthy ? 'good' : '');
  setReading('diagFresh',freshness,stale ? 'error' : recovering || slow || delayed ? 'delayed' : healthy ? 'good' : '');
  setReading('diagUp',streamBytes(data.bps)+(Number.isFinite(data.bps)?'/s':''));
  setReading('diagBytes',streamBytes(data.totalBytes));
  setReading('diagCaptureFps',rate(m.capture_fps));
  setReading('diagReceiveFps',rate(data.fps));
  setReading('diagAge',frameDuration(data.ageMs),stale ? 'error' : '');
  setReading('diagEncode',streamDelay(data.encodeMs ?? m.encode_ms));
  setReading('diagQueue',count(m.queue_bytes) + (Number.isFinite(m.queue_bytes)?' B':''),slow?'delayed':'');
  setReading('diagUnacked',count(m.unacked));
  setReading('diagSkip',count(m.merged)+' / '+count(m.skipped));
  const codec = String(data.codec || m.codec || '').toLowerCase();
  setReading('diagCodec',({png:'PNG',webp:'WebP',h264:'H.264'})[codec] || '—');
  setReading('diagScale',Number.isFinite(m.scale) ? '编码比例 ' + Math.round(m.scale*100) + '%' : '');
  setReading('diagQuality',lossless === true ? '无损' : lossless === false ?
    (Number.isFinite(m.quality) ? '有损 · 质量 ' + m.quality : '有损') : '');
  setReading('diagPressure',captureIssue ? '采集异常' : slow ? '链路拥堵' :
    responding && m.congested === false ? '链路正常' : '',captureIssue ? 'error' : slow ? 'delayed' : '');
  return title;
}

const turnExpiryFormat = new Intl.DateTimeFormat('zh-CN', {dateStyle:'short', timeStyle:'medium', hour12:false});
function turnStatus(enabled, expiresAt) {
  if (Number.isFinite(expiresAt) && expiresAt > 0) {
    const deadline = expiresAt * 1000;
    return deadline <= Date.now() ? 'TURN 已过期' :
      'TURN 凭据到期时间（本地） ' + turnExpiryFormat.format(deadline);
  }
  return typeof enabled === 'boolean' ? (enabled ? '已配置 TURN' : '未配置 TURN') : '';
}

function streamMetrics({state, fps, bps, rtt, route, totalBytes, candidates, protocol, ageMs,
                        relayProtocol, iceRtt, turnEnabled, turnExpiresAt}) {
  const stats = $('streamStats');
  stats.hidden = state === 'offline';
  if (stats.hidden) {
    for (const item of stats.children) item.textContent = '';
    stats.removeAttribute('title');
    return;
  }
  // Compatibility connections never have an ICE pair. For WebRTC, show
  // only the selected path, never infer a route from the configured servers.
  const compat = ['WSS','WS','HTTPS','HTTP'].includes(route);
  const knownPair = candidates?.length === 2 && candidates.every(Boolean);
  const mode = !knownPair ? '' : route === 'TURN' ? 'TURN 中继' : route === '直连' ? '直连' : '';
  const transport = route === 'TURN' ? relayProtocol : protocol;
  $('streamRoute').textContent = compat ? (live.portable ? route : '兼容 ' + route) : mode ?
    [mode, transport?.toUpperCase()].filter(Boolean).join(' ') :
    state === 'connecting' ? '协商中' : '路径未知';
  $('streamDelay').textContent = 'RTT ' + streamDelay(rtt);
  $('streamFps').textContent = (Number.isFinite(fps) ? fps.toFixed(1) : '—') + ' fps';
  $('streamAge').textContent = '帧龄 ' + frameDuration(ageMs);
  $('streamRate').textContent = '↑ ' + streamBytes(bps) + (Number.isFinite(bps) ? '/s' : '');
  $('streamTotal').textContent = '累计 ' + streamBytes(totalBytes);
  const path = compat || live.rtcEnabled === false ? [
    ['WSS','HTTPS'].includes(route) ? '二进制差分画面经 Cloudflare Tunnel 传输' : '二进制差分画面经本机连接传输',
    ['HTTPS','HTTP'].includes(route) ? 'RTT 为请求耗时扣除服务端等待时间的估值，含数据下载' : 'RTT 为画面通道探测往返时间'
  ] : [
    'ICE 候选（浏览器 / 桌面） ' + (candidates?.map(type => type || '—').join(' / ') || '—'),
    protocol && 'ICE 传输 ' + protocol.toUpperCase(),
    mode && route === 'TURN' && relayProtocol && '浏览器至 TURN ' + relayProtocol.toUpperCase(),
    turnStatus(turnEnabled, turnExpiresAt),
    'RTT 为画面通道探测往返时间，ICE 往返 ' + streamDelay(iceRtt)
  ];
  stats.title = [
    ...path,
    '帧龄从采集时刻估算，静止且同步时无需重复传图',
    '↑ 为桌面上行速率，累计为本次连接收到的字节数',
    '统计画面通道的二进制数据，含指针与健康状态，不含协议开销或操作命令'
  ].filter(Boolean).join('\n');
}

function onState(metrics) {
  if (!streaming) return;
  const {state} = metrics;
  const title = qualityMetrics(metrics);
  const status = $('captureState');
  setReading('captureState',title);
  if (status.dataset.state !== state) {
    status.dataset.state = state;
    if (state==='recovering') {
      press = null;
      stopSelection();
    }
    if (frame?.tree && ['recovering','stale','offline'].includes(state)) discardTree();
  }
  streamMetrics(metrics);
  render();
}
function startScreen() {
  if (!mine() || streaming) return;
  streaming = true;
  live.start();
}
function stopScreen() {
  streaming = false;
  live.stop();
  $('captureState').textContent = '未连接';
  $('captureState').dataset.state = 'idle';
  streamMetrics({state:'offline'});
  qualityMetrics({state:'idle'});
  $('version').textContent = '';
}

function feedback(text, cls = '') {
  $('feedback').textContent = text;
  $('feedback').className = cls;
}

async function api(path, body) {
  const opts = { cache: 'no-store', mode: 'same-origin', credentials: 'same-origin', redirect: 'error' };
  if (body !== undefined) {
    opts.method = 'POST';
    opts.headers = { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf };
    opts.body = JSON.stringify(body);
  }
  const timeout = path === 'execute' ? 20000 : path.startsWith('actions/') ? 5000 : 12000;
  const isControl = path !== 'login' && path !== 'logout' && !path.startsWith('live/');
  try {
    const response = await requestJson(path, opts, timeout);
    if (csrf && isControl) connected(true);
    return response;
  } catch (error) {
    if (csrf && isControl && (!error.status || error.status >= 500)) connected(false);
    throw error;
  }
}

function clearFrame() {
  stopScreen();
  generation++;
  manual = {};
  clearRejection();
  uncertain = false;
  press = null;
  clearObservation();
  clearInspector();
  showChecks();
  $('command').value = '';
  checkCommand();
  for (const id of ['actionId','basisId','frameId','dimensions','actual','bounds','imageSize']) $(id).textContent = '—';
  $('timing').textContent = '耗时 —';
  $('bytes').textContent = '传输 —';
  $('outcome').textContent = '等待操作';
  frame = null;
  $('picture').hidden = true;
  $('empty').hidden = false;
  for (const id of ['screen','pointerCanvas']) $(id).width = 0;
  $('details').textContent = '未收到画面';
  $('details').removeAttribute('title');
  $('x').value = $('y').value = $('toX').value = $('toY').value = '';
  $('marker').hidden = true;
  $('physical').textContent = '点击画面选点，或输入画面坐标';
  zoom = 1;
  $('fit').textContent = '适应';
}

function signOut() {
  csrf = '';
  revision++;
  clearFrame();
  live.clearDiagnostics?.();
  diagnosticsPanel?.reset();
  $('lookupId').value = $('lookupStatus').textContent = '';
  toggleLookup(false);
  if (document.fullscreenElement) document.exitFullscreen();
  $('logs').replaceChildren();
  $('keys').value = $('text').value = $('password').value = '';
  $('password').type = 'password';
  $('reveal').textContent = '显示';
  $('reveal').ariaLabel = '显示口令';
  $('console').hidden = $('logout').hidden = $('tools').hidden = $('modes').hidden = true;
  for (const dialog of all('dialog[open]')) dialog.close();
  setMode(true);
  $('welcome').hidden = false;
  $('loginError').textContent = '';
  feedback('');
  lease = 'free';
}

function render() {
  if (!csrf) return;
  if (lease !== 'free' && !remaining(leaseEnd)) {
    lease = 'free';
    clearFrame();
    $('keys').value = $('text').value = '';
    feedback('控制已到期，请重新获取控制权');
  }
  $('lease').textContent = lease === 'free' ? '控制空闲' :
    (mine() ? '独占控制 · ' : '其他会话控制 · ') + remaining(leaseEnd) + ' 秒';
  $('acquire').textContent = mine() ? '续期控制' : '获取控制权';
  $('acquire').disabled = pending || lease === 'busy';
  $('release').disabled = !mine();
  $('streamProfile').disabled = !canChangeConnection();
  const syncing = !!(live.link?.queuedSync || live.link?.reset || live.link?.awaitingBase);
  $('syncLatest').disabled = pending || !mine() || (streaming && !live.canSync?.());
  $('syncLatest').setAttribute('aria-busy', String(syncing));
  if (compatToggle && !compatToggle.hidden) {
    const selected = isCompatMode(live.mode);
    compatToggle.disabled = !canChangeConnection();
    compatToggle.setAttribute('aria-pressed', String(selected));
    compatToggle.title = selected ? '切换回自动连接' :
      (isRemote ? '通过 Cloudflare Tunnel 连接，优先 WSS，必要时改用 HTTPS' :
        '通过本机连接，优先 WS，必要时改用 HTTP');
  }
  expireTree();
  $('readTree').disabled = pending || !valid() || !direct;
  $('resumeInput').hidden = !uncertain;
  $('resumeInput').disabled = pending || !currentCanvas();
  $('confirmFrame').disabled = pending || !valid(windowCommand);
  const tabId = document.querySelector('.tab:not([hidden])')?.id;
  $('confirmManual').hidden = !manual[tabId] || !needsReview(manual[tabId]);
  $('confirmManual').disabled = pending || !valid();
  $('lookupAction').disabled = pending;
  $('logout').disabled = pending;
  $('openHD').disabled = pending || !mine();
  $('boxZoom').disabled = pending || !valid();
  $('openWindows').disabled = pending || !mine();
  $('readClipboard').disabled = pending || !mine();
  $('elementFill')?.toggleAttribute('disabled', pending || !valid());
  $('elementHD')?.toggleAttribute('disabled', pending || !mine());
  $('executeCommand').disabled = pending || !valid(windowCommand) || !commandReady;
  $('hdRead').disabled = pending || !mine();
  $('aiMode').disabled = $('manualMode').disabled = pending;
  $('picture').setAttribute('aria-disabled', String(pending || !valid()));
  viewport.setAttribute('aria-busy', String(pending || syncing));
  $('frameNotice').hidden = !frame || valid();
  $('frameNotice').textContent = uncertain ? '请确认上次操作结果后恢复操作' :
    syncing ? (live.link.awaitingBase ? '全帧已绘制 · 正在确认' : '正在同步最新画面 · 暂停输入') :
    frame?.controllable === false && currentCanvas(true) ? '前台不可验证 · 仅可切换窗口' :
    '画面未同步 · 暂停输入';
  $('prompt').textContent = mine() ?
    [diagnosticsPanel?.stage || '正在等待完整画面', diagnosticsPanel?.failure && '请查看「连接诊断」'].filter(Boolean).join(' · ') :
    '获取控制权后自动连接';
  if ($('diagnostics')?.open) diagnosticsPanel?.controls();
  for (const button of all('.tab button')) {
    const basis = manual[button.closest('.tab').id];
    button.disabled = pending || !valid() || (button.closest('#mouse') && !point()) ||
      (!button.hasAttribute('data-key') && basis && needsReview(basis)) ||
      (button.id === 'dragPoint' && !destination());
  }
  $('larger').disabled = !frame || zoom >= 4;
  $('smaller').disabled = !frame || zoom <= 1;
  $('fit').disabled = !frame;
}

function updateLease(control) {
  if (lease === 'mine' && control.state !== 'mine') {
    clearFrame();
    $('text').value = $('keys').value = '';
    feedback('控制已结束');
  }
  lease = control.state;
  leaseEnd = performance.now() + control.seconds * 1000;
  render();
}

function setMode(enabled) {
  stopSelection();
  direct = enabled;
  $('aiMode').setAttribute('aria-pressed', String(direct));
  $('manualMode').setAttribute('aria-pressed', String(!direct));
  $('console').classList.toggle('direct', direct);
  $('aiPanel').hidden = !direct;
  $('manualPanel').hidden = direct;
  $('inspector').hidden = !direct || $('readTree').getAttribute('aria-expanded') !== 'true';
  $('readTree').hidden = !direct;
  $('gestureMode').textContent = direct ? '直接操作' : '点选坐标';
  $('screen').ariaLabel = direct ? '实时 Windows 桌面，可直接单击、右击、拖拽或滚动' : '实时 Windows 桌面，点击选择坐标';
  if (!point()) $('physical').textContent = direct ? '双击请用坐标按钮或 JSON 指令' : '点击画面选点，或输入画面坐标';
  feedback(direct ? '预览可直接单击、右击和滚动' : '在预览选点，再点按钮执行');
  render();
}
$('manualMode').onclick = () => setMode(false);
$('aiMode').onclick = () => setMode(true);

function connected(online) {
  $('online').textContent = online ? '控制在线' : '控制请求异常';
  $('online').classList.toggle('error', !online);
  setReading('diagControl',online ? '已连接' : '请求失败',online ? 'good' : 'error');
}

async function status(initial = false) {
  const version = revision;
  const data = await api('status');
  const {device, control, csrf: token, adaptive, profiles, sync_protocol} = data;
  if (version !== revision) return;
  csrf = token;
  connected(true);
  live.syncProtocol = sync_protocol;
  $('syncLatest').hidden = !(sync_protocol===1 && typeof live.canSync==='function');
  if (initial) configureConnection(data);
  configureDisplay(adaptive,profiles,initial && data.default_mode);
  $('machine').textContent = device.name;
  const {screen: s, monitors} = device;
  deviceScreen = s;
  $('spec').textContent = [device.os, s.width + ' × ' + s.height,
    monitors.length + ' 个显示器', monitors.map(m => m.dpi_x).join(' / ') + ' DPI'].join('　·　');
  $('spec').title = monitors.map(m => (m.primary ? '主屏 ' : '副屏 ') +
    m.width + ' × ' + m.height + ' (' + m.x + ', ' + m.y + ') ' + m.dpi_x + ' DPI').join('\n');
  if (initial) {
    $('welcome').hidden = true;
    $('console').hidden = $('logout').hidden = $('modes').hidden = $('tools').hidden = false;
    feedback(control.state === 'mine' ? '已恢复控制权' : '获取控制权后自动连接');
  }
  updateLease(control);
  if (initial) startScreen();
}

let logVersion = 0;
async function logs() {
  const version = ++logVersion;
  const {logs: entries} = await api('logs');
  if (!csrf || version !== logVersion) return;
  $('logs').replaceChildren(...entries.map(entry => {
    const li = document.createElement('li');
    const time = document.createElement('time');
    const result = document.createElement('span');
    time.textContent = entry.time;
    result.textContent = entry.outcome === 'ok' ? '成功' : entry.outcome === 'paused' ? '暂停' : '失败';
    if (entry.outcome !== 'ok') result.className = 'error';
    const details = document.createElement('small');
    details.textContent = [
      entry.elapsed_ms != null ? entry.elapsed_ms + ' ms' : '',
      entry.image_bytes != null ? entry.image_bytes.toLocaleString('en-US') + ' B' : '',
      messages[entry.reason] || entry.reason
    ].filter(Boolean).join(' · ');
    li.append(time, labels[entry.event] || entry.event, details, result);
    return li;
  }));
}

function report(error) {
  const reason = error instanceof TypeError ? '控制请求失败，请检查服务状态' : error.message;
  if (csrf) feedback(reason, 'error');
  else $('loginError').textContent = reason;
}

// A stop can supersede an in-flight request. Never resurrect an older response.
async function run(task, interrupt = false) {
  if (pending && !interrupt) return;
  stopSelection();
  const version = ++revision;
  pending = true;
  render();
  try {
    await task(() => version === revision);
    if (version === revision && csrf && $('activity').open) logs().catch(error => {
      if (version === revision && error.status !== 401) connected(false);
    });
  } catch (error) {
    if (version === revision || !csrf) report(error);
  } finally {
    if (version === revision || !csrf) pending = false;
    render();
  }
}

$('reveal').onclick = () => {
  const show = $('password').type === 'password';
  $('password').type = show ? 'text' : 'password';
  $('reveal').textContent = show ? '隐藏' : '显示';
  $('reveal').ariaLabel = $('reveal').textContent + '口令';
};
$('login').onsubmit = async event => {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true;
  $('loginError').textContent = '';
  try {
    const data = await api('login', {password: $('password').value});
    $('password').value = '';
    csrf = data.csrf;
    await status(true);
  } catch (error) {
    signOut();
    report(error);
  } finally {
    button.disabled = false;
  }
};
$('logout').onclick = () => run(async () => { await api('logout', {}); signOut(); });
$('refreshLog').onclick = () => logs().catch(report);
function control(command) {
  if (command === 'stop' || command === 'release') {
    clearFrame();
  }
  run(async current => {
    const data = await api('control/' + command, {});
    if (!current()) return;
    updateLease(data);
    if (command === 'acquire') startScreen();
    feedback(command === 'acquire' ? (valid() ? '控制已续期' : '已获取控制权') :
      (command === 'stop' ? '已停止所有会话的控制' : '已释放控制权'), 'good');
  }, command === 'stop' || command === 'release');
}
$('acquire').onclick = () => control('acquire');
$('release').onclick = () => control('release');
$('emergency').onclick = $('fullStop').onclick = () => control('stop');

function tab(id) {
  for (const view of all('.tab')) view.hidden = view.id !== id;
  for (const button of all('[data-tab]')) button.setAttribute('aria-pressed', button.dataset.tab === id);
  render();
}
for (const button of all('[data-tab]')) button.onclick = () => tab(button.dataset.tab);

const viewport = $('viewport');
function sizePicture() {
  if (!frame) return;
  const scale = Math.min(viewport.offsetWidth / frame.width, (viewport.offsetHeight - 2) / frame.height);
  const pixels = Math.max(1, Math.floor(frame.width * scale * zoom));
  $('picture').style.width = pixels + 'px';
  $('fit').textContent = Math.round(100 * pixels / frame.width) + '%';
  const selected = point();
  viewport.scrollLeft = viewport.scrollWidth * (selected ? (selected.x + 0.5) / frame.width : .5) - viewport.clientWidth / 2;
  viewport.scrollTop = viewport.scrollHeight * (selected ? (selected.y + 0.5) / frame.height : .5) - viewport.clientHeight / 2;
}
new ResizeObserver(sizePicture).observe(viewport);
$('larger').onclick = () => { zoom = Math.min(zoom * 1.5, 4); sizePicture(); };
$('smaller').onclick = () => { zoom = Math.max(zoom / 1.5, 1); sizePicture(); };
$('fit').onclick = () => { zoom = 1; sizePicture(); };
$('fullscreen').onclick = () => {
  if (document.fullscreenElement) document.exitFullscreen();
  else $('preview').requestFullscreen().catch(report);
};
document.onfullscreenchange = () => {
  $('fullscreen').lastChild.textContent = document.fullscreenElement ? '退出全屏' : '全屏';
};

function metrics(transfer, elapsed) {
  $('timing').textContent = '服务端 ' + elapsed + ' ms · 往返 ' + transfer.ms + ' ms';
  $('bytes').textContent = '响应 ' + transfer.bytes.toLocaleString('en-US') + ' B';
}

function onFrame(meta) {
  if (!streaming || !mine()) return;
  const changed = !frame || meta.session_id !== frame.session_id || meta.epoch !== frame.epoch ||
    meta.mapping_id !== frame.mapping_id ||
    ['x','y','width','height'].some(k => meta.screen[k] !== frame.screen[k]);
  const sameWindow = !changed && !!meta.window_id && meta.window_id === frame.window_id;
  if (changed) {
    generation++;
    press = null;
    clearRejection();
    stopSelection();
    deviceScreen = meta.screen;
    zoom = 1;
    $('x').max = $('toX').max = meta.width - 1;
    $('y').max = $('toY').max = meta.height - 1;
    $('picture').hidden = false;
    $('empty').hidden = true;
    const r = meta.region;
    $('details').textContent = meta.width + ' × ' + meta.height;
    $('dimensions').textContent = meta.screen.width + ' × ' + meta.screen.height + ' / ' + $('details').textContent;
    $('bounds').textContent = '(' + r.x + ', ' + r.y + ')　' + r.width + ' × ' + r.height;
  }
  const previous = frame;
  frame = {...meta, tree:sameWindow ? previous.tree : null};
  if (!sameWindow) discardTree();
  else if (previous.tree && previous.tree.source === previous.frame_id) markSnapshot();
  if (previous && changed) {
    $('marker').hidden = true;
    $('physical').textContent = '会话、显示比例、布局或同步状态已变化，请重新核对目标';
  }
  $('version').textContent = '帧 ' + frame.frame_id.split('.').at(-1);
  $('version').title = $('frameId').textContent = frame.frame_id;
  $('imageSize').textContent = frame.image_bytes.toLocaleString('en-US') + ' B';
  if (changed) sizePicture();
  // Ordinary patches have no effect on command syntax or its source. Tree
  // invalidation and stream changes go through discardTree() above.
  render();
}

function point() {
  const x = $('x').valueAsNumber, y = $('y').valueAsNumber;
  if (!frame || !Number.isInteger(x) || !Number.isInteger(y) ||
      x < 0 || y < 0 || x >= frame.width || y >= frame.height) return null;
  return {x, y};
}

function destination() {
  const to_x = $('toX').valueAsNumber, to_y = $('toY').valueAsNumber;
  return frame && Number.isInteger(to_x) && Number.isInteger(to_y) &&
    to_x >= 0 && to_y >= 0 && to_x < frame.width && to_y < frame.height ? {to_x,to_y} : null;
}

function selectPoint(basis = observationRef()) {
  clearRejection();
  manual.mouse = basis;
  const p = point();
  $('marker').hidden = !p;
  if (p) {
    const u = (p.x + .5) / frame.width, v = (p.y + .5) / frame.height;
    $('marker').style.left = (u * 100) + '%';
    $('marker').style.top = (v * 100) + '%';
    const r = frame.region;
    const x = r.x + Math.floor((p.x + .5) * r.width / frame.width);
    const y = r.y + Math.floor((p.y + .5) * r.height / frame.height);
    $('physical').textContent = '物理坐标　X ' + x + '　Y ' + y;
  } else $('physical').textContent = '请填写有效的画面坐标';
  render();
}

function canvasRect() {
  const canvas = $('screen'), box = canvas.getBoundingClientRect();
  // Only the normal, uniformly scaled presentation has a valid pixel mapping.
  if (!box.width || !box.height || getComputedStyle(canvas).transform !== 'none' ||
      Math.abs(box.height - box.width * frame.height / frame.width) > 1) return null;
  return box;
}
function imagePoint(event) {
  if (!valid() || pending || selecting) return null;
  const box = canvasRect();
  if (!box) return null;
  const x = Math.floor((event.clientX - box.left) * frame.width / box.width);
  const y = Math.floor((event.clientY - box.top) * frame.height / box.height);
  if (!(x >= 0 && x < frame.width && y >= 0 && y < frame.height)) return null;
  return {x,y};
}

let press = null;
$('screen').addEventListener('pointerdown', event => {
  const p = imagePoint(event);
  press = p && {p, basis:observationRef(), rect:canvasRect(), left:event.clientX, top:event.clientY, started:performance.now()};
});
$('screen').addEventListener('pointercancel', () => { press = null; });

function stablePress() {
  if (!press || needsReview(press.basis)) return false;
  const rect = canvasRect();
  return rect && ['left','top','width','height'].every(key => rect[key] === press.rect[key]);
}

// Browser multi-click sequences emit multiple clicks. Only the first is a
// single-click request. A remote double click is always an explicit count=2.
$('screen').onclick = event => {
  if (event.detail > 1 || event.button !== 0) return;
  const p = imagePoint(event);
  if (!p || !stablePress()) return;
  if (direct && Math.hypot(press.left - event.clientX, press.top - event.clientY) > 4) {
    const duration_ms = Math.min(1000, Math.max(50, Math.round(performance.now() - press.started)));
    return send({type:'drag', ...press.p, to_x:p.x, to_y:p.y, duration_ms}, press.basis);
  }
  if (direct) return send({type:'click', ...p, button:'left', count:1}, press.basis);
  $('x').value = p.x;
  $('y').value = p.y;
  tab('mouse');
  selectPoint(press.basis);
};
$('screen').oncontextmenu = event => {
  if (!direct && !selecting) return;
  event.preventDefault();
  const p = imagePoint(event);
  if (p && stablePress() && event.button === 2) send({type:'click', ...p, button:'right', count:1}, press.basis);
};
$('screen').addEventListener('wheel', event => {
  if (!direct || selecting || event.ctrlKey || (!event.deltaY && !event.deltaX)) return;
  event.preventDefault();
  const p = imagePoint(event);
  if (!p || !$('steps').reportValidity() || !$('steps').value) return;
  const horizontal = event.shiftKey || Math.abs(event.deltaX) > Math.abs(event.deltaY);
  const sign = horizontal ? Math.sign(event.deltaX || event.deltaY) : -Math.sign(event.deltaY);
  send({type:'scroll', ...p, axis:horizontal?'horizontal':'vertical', steps:sign * $('steps').valueAsNumber});
}, {passive:false});
$('x').oninput = $('y').oninput = () => selectPoint();
$('toX').oninput = $('toY').oninput = render;
$('hoverPoint').onclick = () => send({type:'move', ...point()}, manual.mouse);
$('dragPoint').onclick = () => send({type:'drag', ...point(), ...destination()}, manual.mouse);
for (const [id, name] of [['keys','keyboard'],['text','typing']]) {
  $(id).oninput = () => {
    if (!$(id).value) delete manual[name];
    else manual[name] ??= observationRef();
    render();
  };
}
$('confirmManual').onclick = () => {
  if (!valid() || pending) return;
  const name = document.querySelector('.tab:not([hidden])').id;
  manual[name] = observationRef();
  clearRejection();
  if (name === 'mouse') selectPoint(manual.mouse);
  render();
  feedback('已核对当前目标，请再次选择操作');
};

function toggleLookup(show) {
  $('lookup').hidden = !show;
  $('showLookup').setAttribute('aria-expanded', String(show));
}

const outcomeNames = {sent:'已发送', paused:'已暂停', unknown:'执行结果未知', pending:'执行中'};
function showChecks(result = {}) {
  $('sentStatus').textContent = result.sent === true ? '动作已发送' : result.sent === false ? '动作未发送' :
    result.sent === null ? '发送未知' : '发送 —';
  $('goalStatus').textContent = result.goal === 'matched' ? '符合预期' : result.goal === 'mismatch' ? '预期不符' : '目标未核实';
  $('sentStatus').className = result.sent === true ? 'confirmed' : result.sent === false ? 'error' : '';
  $('goalStatus').className = result.goal === 'matched' ? 'confirmed' : result.goal === 'mismatch' ? 'error' : '';
}
function showOutcome(result) {
  showChecks(result);
  $('outcome').textContent = outcomeNames[result.status] + ' · ' + result.completed + '/' + result.total;
  $('actual').textContent = result.physical ? '(' + result.physical.join(', ') + ')' : '无坐标';
}

// The only automatic follow-up to an uncertain POST is a session-scoped GET.
// A missing receipt cannot prove that Windows never received the input.
async function lookupAction(id, current, cause = '') {
  const prefix = cause ? cause + ' · ' : '';
  const output = $('lookupStatus');
  for (const delay of cause ? [0, 350, 900] : [0]) {
    if (delay) await new Promise(resolve => setTimeout(resolve, delay));
    if (!current()) return;
    output.textContent = '正在查询原动作…';
    try {
      const result = await api('actions/' + id);
      if (!current()) return;
      if (result.action_id !== id || !Object.hasOwn(outcomeNames, result.status)) {
        throw new ApiError('回执不匹配');
      }
      if (result.status === 'pending' && cause && delay !== 900) continue;
      const reason = messages[result.reason] || '';
      output.textContent = [
        outcomeNames[result.status], result.completed + '/' + result.total + ' 步',
        result.status === 'pending' ? '' : result.elapsed_ms + ' ms',
        result.physical ? '坐标 (' + result.physical.join(', ') + ')' : '',
        result.frame_id ? '操作依据 ' + result.frame_id : '', reason,
        result.target ? '目标区域 ' + boundsText(result.target) : '',
        result.change ? '变化区域 ' + boundsText(result.change) : ''
      ].filter(Boolean).join(' · ');
      if ($('actionId').textContent === id) showOutcome(result);
      const next = result.status === 'pending' ? '稍后可再次查询' : '请核对实时画面';
      feedback(prefix + '回查原动作' + outcomeNames[result.status] + '，未重发。' + next,
        result.status === 'sent' ? 'good' : 'error');
      return;
    } catch (error) {
      if (error.status === 401) throw error;
      if (!current()) return;
      if (cause && error.status === 404 && delay !== 900) continue;
      output.textContent = error.message;
      feedback(prefix + '查询未确认，执行结果未知。不会重发，请稍后查询或核对实时画面。', 'error');
      return;
    }
  }
}

$('showLookup').onclick = () => toggleLookup($('lookup').hidden);
$('lookupId').oninput = () => { $('lookupStatus').textContent = ''; };
$('lookupForm').onsubmit = event => {
  event.preventDefault();
  const id = $('lookupId').value.trim().toLowerCase();
  if (!/^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/.test(id)) {
    $('lookupStatus').textContent = 'action_id · 请输入完整的 UUID';
    return;
  }
  run(current => lookupAction(id, current));
};
$('resumeInput').onclick = () => {
  if (pending || !currentCanvas()) return;
  uncertain = false;
  $('command').value = '';
  checkCommand();
  render();
  feedback('已恢复操作，原命令不会重发');
};

function clearRejection() {
  $('rejectedTarget').hidden = $('rejectedChange').hidden = true;
  $('refusalNotice').textContent = '';
}

function markRegion(id, bounds) {
  const {x, y, width:w, height:h} = bounds || {};
  if (![x,y,w,h].every(Number.isSafeInteger) || w < 1 || h < 1) return '';
  const r = frame.region, box = $(id);
  const left = Math.max(x - r.x, 0), top = Math.max(y - r.y, 0);
  const right = Math.min(x - r.x + w, r.width), bottom = Math.min(y - r.y + h, r.height);
  if (left < right && top < bottom) {
    box.style.left = 100 * left / r.width + '%';
    box.style.top = 100 * top / r.height + '%';
    box.style.width = 100 * (right - left) / r.width + '%';
    box.style.height = 100 * (bottom - top) / r.height + '%';
    box.hidden = false;
  }
  return '(' + x + ', ' + y + ') ' + w + ' × ' + h;
}

const refusalReasons = new Set(['target_changed','target_occluded','focus_changed','screen_changed',
  'history_missing','stale_frame','capture_stale','window_changed','element_changed','element_occluded']);
function showRefusal(result, basis) {
  if (!refusalReasons.has(result.reason)) return false;
  basis.rejected = result.reason;
  basis.partial = result.completed > 0;
  const parts = [basis.partial ? '已暂停，已执行 ' + result.completed + ' 步' : '未执行', messages[result.reason]];
  if (frame && basis.generation === generation) {
    const target = markRegion('rejectedTarget',result.target);
    const change = markRegion('rejectedChange',result.change);
    const kind = {drag_start:'拖拽起点', drag_end:'拖拽终点', drag_path:'拖拽路径',
      element:'控件', window:'窗口'}[result.target?.kind];
    if (target) parts.push((kind || '目标') + '区域 ' + target);
    if (change) parts.push('变化区域 ' + change);
  }
  if (basis === commandFrame) checkCommand();
  if (basis.partial) parts.push('请只提交未执行的步骤');
  else if (!['window_changed','element_changed','element_occluded'].includes(result.reason)) {
    parts.push(basis === commandFrame || Object.values(manual).includes(basis) ?
      '请核对目标再确认' : '请在当前画面重新操作');
  }
  $('refusalNotice').textContent = parts.join(' · ');
  feedback($('refusalNotice').textContent,'error');
  return true;
}

function send(action, basis = observationRef()) {
  const actions = Array.isArray(action) ? action : [action];
  const windowOnly = actions.length === 1 && actions[0].type === 'window';
  if (pending || !valid(windowOnly)) return;
  if (needsReview(basis)) return feedback('操作依据已失效，请重新核对目标','error');
  initializeWait();
  if (!$('waitMs').checkValidity()) {
    $('settings').showModal();
    $('waitMs').reportValidity();
    return;
  }
  if (actions.some(step => 'x' in step) && !canvasRect()) {
    feedback('画面比例异常，已取消操作', 'error');
    return;
  }
  const action_id = crypto.randomUUID();
  const frame_id = basis.id;
  const wait_ms = Number($('waitMs').value);
  run(async current => {
    if (live.waitForObservation) {
      await live.waitForObservation(frame_id);
      if (!current()) return;
      if (!valid(windowOnly) || needsReview(basis) ||
          (actions.some(step => 'x' in step) && !canvasRect())) {
        return feedback('操作未发送，画面已变化或失步，请重新核对目标','error');
      }
    }
    const start = performance.now();
    clearRejection();
    $('actionId').textContent = action_id;
    $('basisId').textContent = frame_id;
    $('lookupId').value = action_id;
    $('lookupStatus').textContent = '';
    $('outcome').textContent = '正在执行';
    showChecks();
    clearCopy();
    $('actual').textContent = $('bytes').textContent = $('timing').textContent = '—';
    feedback('正在等待动作回执…');
    let result;
    try {
      result = await api('execute', {action_id, frame_id, actions, wait_ms, refresh:false});
      if (!current()) return;
      if (result.action_id !== action_id || !['sent','paused','unknown'].includes(result.status)) {
        throw new ApiError('回执不匹配', 0, true);
      }
    } catch (error) {
      if (error.status === 401) throw error;
      if (!current()) return;
      $('timing').textContent = '等待 ' + Math.round(performance.now() - start) + ' ms';
      $('outcome').textContent = error.uncertain ? '执行结果未知' : '请求被拒绝';
      showChecks({sent:error.uncertain ? null : false});
      if (error.uncertain) {
        uncertain = true;
        toggleLookup(true);
        feedback(error.message + '，执行结果未知，正在查询原动作…', 'error');
        await lookupAction(action_id, current, error.message);
        return;
      }
      if (showRefusal(error, basis)) return;
      throw error;
    }
    updateLease(result.control);
    if (!mine()) return;
    metrics(result.transfer, result.elapsed_ms);
    showOutcome(result);
    if (result.status === 'sent' && actions.at(-1).keys?.join('+') === 'ctrl+c') {
      $('readClipboard').dataset.id = result.action_id;
      $('readClipboard').hidden = false;
    }
    if (result.status === 'sent' && actions.some(a => a.type === 'text' || a.action === 'set_value')) {
      if (basis === commandFrame) {
        $('command').value = '';
        checkCommand();
      }
      if (basis === manual.typing) {
        $('text').value = '';
        delete manual.typing;
      }
    }
    if (!current()) return;
    const reason = messages[result.reason] || '请检查当前画面';
    if (result.status === 'unknown') {
      uncertain = true;
      toggleLookup(true);
      await lookupAction(action_id,current,'执行结果未知');
    }
    else if (result.status === 'paused') {
      if (!showRefusal(result,basis)) feedback('已暂停 · ' + reason + '，已执行 ' + result.completed + ' 步', 'error');
    }
    else if (result.reason) feedback(reason, 'error');
    else feedback('已发送，请核对实时画面', 'good');
  });
}

for (const button of all('[data-click]')) button.onclick = () => {
  const kind = button.dataset.click;
  send({type:'click', ...point(), button: kind === 'right' ? 'right' : 'left', count: kind === 'double' ? 2 : 1}, manual.mouse);
};
for (const button of all('[data-scroll]')) button.onclick = () => {
  if (!$('steps').reportValidity() || !$('steps').value) return;
  send({type:'scroll', ...point(), axis:button.dataset.axis || 'vertical',
    steps: $('steps').valueAsNumber * Number(button.dataset.scroll)}, manual.mouse);
};
const keys = (chord, basis) => send({type:'key', keys:chord.toLowerCase().split('+').map(k => k.trim())}, basis);
for (const button of all('[data-key]')) {
  let basis;
  button.onpointerdown = () => { basis = observationRef(); };
  button.onpointercancel = () => { basis = null; };
  button.onclick = event => {
    keys(button.dataset.key, event.detail ? basis : observationRef());
    basis = null;
  };
}
$('sendKeys').onclick = () => keys($('keys').value, manual.keyboard);
$('sendText').onclick = () => send({type:'text', text:$('text').value}, manual.typing);

// Metadata polling never refreshes the lease or the desktop.
setInterval(render, 500);
setInterval(() => {
  if (csrf && !pending) status().catch(() => { if (csrf) connected(false); });
}, 5000);
document.addEventListener('DOMContentLoaded', () => {
  status(true).catch(error => { if (error.status !== 401) report(error); });
});
window.addEventListener('pagehide', clearFrame);
window.addEventListener('pageshow', event => {
  if (event.persisted) location.reload();
});

// Editing a pending batch can be activity even before any command reaches
// the server. Consume each activity once. Probes and screen updates do not count.
let leaseActivity = null;
function noteLeaseActivity(event) {
  const link = live.link;
  if (event.isTrusted && !document.hidden && mine() && link?.confirmedFrame && live.healthy(link)) {
    leaseActivity = {id:link.id, epoch:link.frame.epoch, at:performance.now()};
  }
}
for (const name of ['pointerdown','keydown','wheel','input']) {
  document.addEventListener(name, noteLeaseActivity, {capture:true, passive:true});
}
document.addEventListener('visibilitychange', () => { leaseActivity = null; });

async function renewActiveLease() {
  const activity = leaseActivity, link = live.link;
  leaseActivity = null;
  if (!activity || !link || activity.id !== link.id || activity.epoch !== link.frame?.epoch ||
      performance.now()-activity.at > 15000 || document.hidden || pending || !csrf ||
      !mine() || !link.confirmedFrame || !live.healthy(link)) return;
  const version = revision;
  try {
    const control = await api('control/renew', {frame_id:link.confirmedFrame});
    if (version === revision && link === live.link && mine()) updateLease(control);
  } catch {
    // Never retry a stale renewal. Only explicit acquisition can take control.
  }
}
setInterval(renewActiveLease, 15000);
