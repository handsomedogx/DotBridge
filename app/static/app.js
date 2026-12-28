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
  screen_changed: '界面或显示器布局变化', focus_changed: '焦点或窗口位置改变',
  disconnected: '连接中断', capture_failed: '捕获失败，请等待重新同步',
  login_required: '会话已结束，请重新登录', invalid_password: '访问口令有误',
  csrf: '会话校验失败，请刷新页面', origin: '请求来源不匹配',
  invalid_input: '请检查动作参数或按键名称', locked: '设备正由其他会话控制',
  no_control: '请先获取控制权', stale_frame: '画面已变化，请核对当前画面',
  duplicate_action: '重复动作已拒绝', invalid_region: '区域必须位于桌面内',
  invalid_point: '坐标不在可用显示器内', desktop_unavailable: '桌面不可用，请检查 Windows 会话',
  action_failed: '动作未完整执行，请核对实时画面', rate_limit: '尝试次数过多，请稍后再试',
  session_limit: '当前会话过多，请退出未使用的会话'
};

let csrf = '', lease = 'free', leaseEnd = 0, frame = null, streaming = false, uncertain = false;
let zoom = 1, pending = false, revision = 0;
let direct = true, deviceScreen = null;
const mine = () => lease === 'mine' && remaining(leaseEnd) > 0;
function currentCanvas() {
  if (!mine() || !streaming || !frame || !live.valid(frame.frame_id)) return false;
  const canvas = $('screen'), {width, height, region, screen} = frame;
  return canvas.width === width && canvas.height === height &&
    width === screen.width && height === screen.height &&
    ['x','y','width','height'].every(k => screen[k] === region[k]);
}
const valid = () => !uncertain && currentCanvas();
const diagnosticsPanel = typeof ConnectionDiagnostics === 'function' && $('diagnostics') ?
  new ConnectionDiagnostics() : null;
const live = new LiveScreen($('screen'), $('pointerCanvas'), {
  api, onFrame, onState, onDiagnostics: data => diagnosticsPanel?.update(data)
});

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

const turnExpiryFormat = new Intl.DateTimeFormat('zh-CN', {dateStyle:'short', timeStyle:'medium', hour12:false});
function turnStatus(enabled, expiresAt) {
  if (Number.isFinite(expiresAt) && expiresAt > 0) {
    const deadline = expiresAt * 1000;
    return deadline <= Date.now() ? 'TURN 已过期' :
      'TURN 凭据到期时间（本地） ' + turnExpiryFormat.format(deadline);
  }
  return typeof enabled === 'boolean' ? (enabled ? '已配置 TURN' : '未配置 TURN') : '';
}

function streamMetrics({state, fps, bps, rtt, route, totalBytes, candidates, protocol,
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
  $('streamRoute').textContent = compat ? '兼容 ' + route : mode ?
    [mode, transport?.toUpperCase()].filter(Boolean).join(' ') :
    state === 'connecting' ? '协商中' : '路径未知';
  $('streamDelay').textContent = 'RTT ' + streamDelay(rtt);
  $('streamFps').textContent = (Number.isFinite(fps) ? fps.toFixed(1) : '—') + ' fps';
  $('streamRate').textContent = '↑ ' + streamBytes(bps) + (Number.isFinite(bps) ? '/s' : '');
  $('streamTotal').textContent = '累计 ' + streamBytes(totalBytes);
  const path = compat ? [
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
    '↑ 为桌面上行速率，累计为本次连接收到的字节数',
    '统计画面通道的二进制数据，含指针与健康状态，不含协议开销或操作命令'
  ].filter(Boolean).join('\n');
}

function onState(metrics) {
  if (!streaming) return;
  const {state} = metrics;
  const title = {
    connecting:'正在同步', live:'捕获正常', static:'静止 · 已同步',
    stale:'画面过期 · 捕获异常或失步', offline:'连接中断'
  };
  const status = $('captureState');
  if (status.dataset.state !== state) {
    status.textContent = title[state] || title.offline;
    status.dataset.state = state;
    if (frame?.tree && (state === 'stale' || state === 'offline')) discardTree();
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
  return requestJson(path, opts, timeout);
}

function clearFrame() {
  stopScreen();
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
  $('confirmFrame').disabled = pending || !valid();
  $('lookupAction').disabled = pending;
  $('logout').disabled = pending;
  $('openHD').disabled = pending || !mine();
  $('boxZoom').disabled = pending || !valid();
  $('openWindows').disabled = pending || !mine();
  $('readClipboard').disabled = pending || !mine();
  $('elementFill')?.toggleAttribute('disabled', pending || !valid());
  $('elementHD')?.toggleAttribute('disabled', pending || !mine());
  $('executeCommand').disabled = pending || !valid() || !commandReady;
  $('hdRead').disabled = pending || !mine();
  $('aiMode').disabled = $('manualMode').disabled = pending;
  $('picture').setAttribute('aria-disabled', String(pending || !valid()));
  viewport.setAttribute('aria-busy', String(pending));
  $('frameNotice').hidden = !frame || valid();
  $('frameNotice').textContent = uncertain ? '请确认上次操作结果后恢复操作' :
    frame?.controllable === false ? '前台窗口不可验证 · 暂停输入' :
    '画面未同步 · 暂停输入';
  $('prompt').textContent = mine() ?
    [diagnosticsPanel?.stage || '正在等待完整画面', diagnosticsPanel?.failure && '请查看「连接诊断」'].filter(Boolean).join(' · ') :
    '获取控制权后自动连接';
  if ($('diagnostics')?.open) diagnosticsPanel?.controls();
  for (const button of all('.tab button')) {
    button.disabled = pending || !valid() || (button.closest('#mouse') && !point()) ||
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
  $('physical').textContent = direct ? '双击请用坐标按钮或 JSON 指令' : '点击画面选点，或输入画面坐标';
  feedback(direct ? '预览可直接单击、右击和滚动' : '在预览选点，再点按钮执行');
  render();
}
$('manualMode').onclick = () => setMode(false);
$('aiMode').onclick = () => setMode(true);

function connected(online) {
  $('online').textContent = online ? '在线' : '连接中断';
  $('online').classList.toggle('error', !online);
}

async function status(initial = false) {
  const version = revision;
  const {device, control, csrf: token} = await api('status');
  if (version !== revision) return;
  csrf = token;
  connected(true);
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
  const reason = error instanceof TypeError ? '连接中断，请检查服务状态' : error.message;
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
  const changed = !frame || meta.session_id !== frame.session_id ||
    ['x','y','width','height'].some(k => meta.screen[k] !== frame.screen[k]);
  const sameWindow = !changed && !!meta.window_id && meta.window_id === frame.window_id;
  if (changed) {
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
  if (previous && previous.frame_id !== frame.frame_id) {
    // A manual point was chosen against the old pixels, never silently rebind it.
    $('x').value = $('y').value = $('toX').value = $('toY').value = '';
    $('marker').hidden = true;
    $('physical').textContent = '在当前画面上选点，或输入画面坐标';
  }
  $('version').textContent = '帧 ' + frame.frame_id.split('.').at(-1);
  $('version').title = $('frameId').textContent = frame.frame_id;
  $('imageSize').textContent = frame.image_bytes.toLocaleString('en-US') + ' B';
  if (changed) sizePicture();
  if ($('command').value) checkCommand();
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

function selectPoint() {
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
  press = p && {p, id:frame.frame_id, rect:canvasRect(), left:event.clientX, top:event.clientY, started:performance.now()};
});
$('screen').addEventListener('pointercancel', () => { press = null; });

function stablePress() {
  if (!press || press.id !== frame.frame_id) return false;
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
    return send({type:'drag', ...press.p, to_x:p.x, to_y:p.y, duration_ms});
  }
  if (direct) return send({type:'click', ...p, button:'left', count:1});
  $('x').value = p.x;
  $('y').value = p.y;
  tab('mouse');
  selectPoint();
};
$('screen').oncontextmenu = event => {
  if (!direct && !selecting) return;
  event.preventDefault();
  const p = imagePoint(event);
  if (p && stablePress() && event.button === 2) send({type:'click', ...p, button:'right', count:1});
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
$('x').oninput = $('y').oninput = selectPoint;
$('toX').oninput = $('toY').oninput = render;
$('hoverPoint').onclick = () => send({type:'move', ...point()});
$('dragPoint').onclick = () => send({type:'drag', ...point(), ...destination()});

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
        result.frame_id ? '回图 ' + result.frame_id : '', reason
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

function send(action) {
  if (pending || !valid()) return;
  if (!$('waitMs').checkValidity()) {
    $('settings').showModal();
    $('waitMs').reportValidity();
    return;
  }
  const actions = Array.isArray(action) ? action : [action];
  if (actions.some(step => 'x' in step) && !canvasRect()) {
    feedback('画面比例异常，已取消操作', 'error');
    return;
  }
  const action_id = crypto.randomUUID();
  const frame_id = frame.frame_id;
  const wait_ms = $('waitMs').valueAsNumber;
  run(async current => {
    const start = performance.now();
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
    if (actions.some(a => a.type === 'text' || a.action === 'set_value')) {
      $('text').value = $('command').value = '';
      checkCommand();
    }
    if (!current()) return;
    const reason = messages[result.reason] || '请检查当前画面';
    if (result.status === 'unknown') {
      uncertain = true;
      feedback('执行结果未知，不会重发，请核对实时画面', 'error');
    }
    else if (result.status === 'paused') feedback('已暂停 · ' + reason + '，已执行 ' + result.completed + ' 步', 'error');
    else if (result.reason) feedback(reason, 'error');
    else feedback('已发送，请核对实时画面', 'good');
  });
}

for (const button of all('[data-click]')) button.onclick = () => {
  const kind = button.dataset.click;
  send({type:'click', ...point(), button: kind === 'right' ? 'right' : 'left', count: kind === 'double' ? 2 : 1});
};
for (const button of all('[data-scroll]')) button.onclick = () => {
  if (!$('steps').reportValidity() || !$('steps').value) return;
  send({type:'scroll', ...point(), axis:button.dataset.axis || 'vertical',
    steps: $('steps').valueAsNumber * Number(button.dataset.scroll)});
};
const keys = chord => send({type: 'key', keys: chord.toLowerCase().split('+').map(k => k.trim())});
for (const button of all('[data-key]')) button.onclick = () => keys(button.dataset.key);
$('sendKeys').onclick = () => keys($('keys').value);
$('sendText').onclick = () => send({type: 'text', text: $('text').value});

// Metadata polling never refreshes the lease or the desktop.
setInterval(render, 500);
setInterval(() => {
  if (csrf && !pending) status().catch(error => { connected(false); report(error); });
}, 5000);
document.addEventListener('DOMContentLoaded', () => {
  status(true).catch(error => { if (error.status !== 401) report(error); });
});
window.addEventListener('pagehide', clearFrame);
window.addEventListener('pageshow', event => {
  if (event.persisted) location.reload();
});
