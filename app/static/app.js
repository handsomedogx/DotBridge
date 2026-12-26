'use strict';

const $ = id => document.getElementById(id);
const all = selector => document.querySelectorAll(selector);
const remaining = deadline => Math.max(0, Math.ceil((deadline - performance.now()) / 1000));
const isRemote = location.protocol === 'https:';
$('connection').textContent = isRemote ? 'HTTPS 连接' : '本机连接';

const labels = {
  login: '登录控制台', logout: '退出登录', acquire: '获取控制权', release: '释放控制',
  stop: '停止控制', expired: '控制到期', screen: '获取截图', click: '鼠标点击',
  scroll: '鼠标滚动', key: '发送按键', text: '发送文字', launch: '启动应用',
  observe: '高清观察', batch: '批量按键', action: '执行动作'
};
const messages = {
  in_progress: '已有动作正在执行，请等待回执', stopped: '控制已停止',
  screen_changed: '界面或显示器布局变化', focus_changed: '焦点或窗口位置改变',
  disconnected: '连接中断', capture_failed: '动作已发送，回图失败，请手动截图',
  login_required: '会话已结束，请重新登录', invalid_password: '访问口令有误',
  csrf: '会话校验失败，请刷新页面', origin: '请求来源不匹配',
  invalid_input: '请检查动作参数或按键名称', locked: '设备正由其他会话控制',
  no_control: '请先获取控制权', stale_frame: '画面已失效，请重新获取截图',
  duplicate_action: '重复动作已拒绝', invalid_region: '区域必须位于桌面内',
  invalid_point: '坐标不在可用显示器内', desktop_unavailable: '桌面不可用，请检查 Windows 会话',
  action_failed: '动作未完整执行，请获取新截图确认', rate_limit: '尝试次数过多，请稍后再试',
  session_limit: '当前会话过多，请退出未使用的会话'
};

let csrf = '', lease = 'free', leaseEnd = 0, frame = null, frameEnd = 0;
let zoom = 1, pending = false, revision = 0;
let direct = false, deviceScreen = null;
const mine = () => lease === 'mine' && remaining(leaseEnd) > 0;
const valid = () => mine() && frame && remaining(frameEnd) > 0;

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
  return requestJson(path, opts, path === 'execute' ? 20000 : 12000);
}

function clearFrame() {
  clearObservation();
  $('command').value = '';
  checkCommand();
  for (const id of ['actionId','frameId','dimensions','actual','bounds','imageSize']) $(id).textContent = '—';
  $('timing').textContent = '耗时 —';
  $('bytes').textContent = '传输 —';
  $('outcome').textContent = '等待操作';
  frame = null;
  frameEnd = 0;
  $('picture').hidden = true;
  $('empty').hidden = false;
  $('screen').removeAttribute('src');
  $('details').textContent = '尚无截图';
  $('details').removeAttribute('title');
  $('expires').textContent = '';
  $('x').value = $('y').value = '';
  $('marker').hidden = true;
  $('physical').textContent = '点击截图选点，或输入图片坐标';
  zoom = 1;
  $('fit').textContent = '100%';
}

function signOut() {
  csrf = '';
  revision++;
  clearFrame();
  if (document.fullscreenElement) document.exitFullscreen();
  $('logs').replaceChildren();
  $('keys').value = $('text').value = $('password').value = '';
  $('password').type = 'password';
  $('reveal').textContent = '显示';
  $('reveal').ariaLabel = '显示口令';
  $('console').hidden = $('logout').hidden = true;
  $('modes').hidden = true;
  setMode(false);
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
  $('capture').disabled = pending || !mine();
  $('logout').disabled = pending;
  $('openHD').disabled = pending || !mine();
  $('executeCommand').disabled = pending || !valid() || !commandReady;
  $('hdRead').disabled = pending || !mine();
  $('aiMode').disabled = $('manualMode').disabled = pending;
  $('picture').setAttribute('aria-disabled', String(pending || !valid()));
  viewport.setAttribute('aria-busy', String(pending));
  $('frameNotice').hidden = !frame || (!pending && valid());
  $('frameNotice').textContent = pending ? '处理中 · 旧画面不可操作' : '画面已失效 · 请获取截图';
  $('prompt').textContent = mine() ? '点击「获取截图」查看当前桌面' : '先获取控制权，再获取当前桌面截图';
  if (frame) {
    $('expires').textContent = valid() ? '有效 ' + remaining(frameEnd) + ' 秒' : '已失效';
    $('expires').classList.toggle('error', !valid());
  }
  for (const button of all('.tab button')) {
    button.disabled = pending || !valid() || (button.closest('#mouse') && !point());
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
  direct = enabled;
  $('aiMode').setAttribute('aria-pressed', String(direct));
  $('manualMode').setAttribute('aria-pressed', String(!direct));
  $('console').classList.toggle('direct', direct);
  $('aiPanel').hidden = !direct;
  $('gestureMode').textContent = direct ? '直接操作' : '点选坐标';
  $('screen').alt = direct ? '当前 Windows 桌面截图，可直接单击、右击或滚动' : '当前 Windows 桌面截图，点击选择坐标';
  $('physical').textContent = direct ? '双击请用坐标按钮或 JSON 指令' : '点击截图选点，或输入图片坐标';
  feedback(direct ? '预览可直接单击、右击和滚动' : '在预览选点，再点按钮执行');
  render();
}
$('manualMode').onclick = () => setMode(false);
$('aiMode').onclick = () => setMode(true);
$('autoRefresh').onchange = () => { $('autoNote').textContent = $('autoRefresh').checked ? '按需回图' : '手动刷新'; };

function connected(online) {
  $('online').textContent = online ? '在线' : '连接中断';
  $('online').classList.toggle('error', !online);
}

async function status(initial = false) {
  const version = revision;
  const {device, control, csrf: token, frame_id} = await api('status');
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
    $('console').hidden = $('logout').hidden = $('modes').hidden = false;
    for (const [id, key] of Object.entries({rx:'x', ry:'y', rw:'width', rh:'height'})) $(id).value = s[key];
    feedback(control.state === 'mine' ? '请先获取截图' : '获取控制权后即可截图');
  }
  if (frame && frame.frame_id !== frame_id) frameEnd = 0;
  updateLease(control);
  if (initial) await logs();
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
    li.append(time, labels[entry.event] || entry.event, result);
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
  const version = ++revision;
  pending = true;
  render();
  try {
    await task(() => version === revision);
    if (version === revision && csrf) logs().catch(error => {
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
    frameEnd = 0;
  }
  run(async current => {
    const data = await api('control/' + command, {});
    if (!current()) return;
    updateLease(data);
    feedback(command === 'acquire' ? (valid() ? '控制已续期' : '控制已获取，请获取截图') :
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
$('area').onchange = () => { $('region').hidden = $('area').value !== 'region'; };

const viewport = $('viewport');
function sizePicture() {
  if (!frame) return;
  const scale = Math.min(viewport.offsetWidth / frame.width, (viewport.offsetHeight - 2) / frame.height);
  $('picture').style.width = Math.max(1, Math.floor(frame.width * scale * zoom)) + 'px';
  $('fit').textContent = Math.round(zoom * 100) + '%';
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

async function installFrame(data, current, keepZoom = false) {
  const {image, ...meta} = data;
  const next = new Image();
  next.src = image;
  await next.decode();
  if (!current() || !mine()) return;
  if (next.naturalWidth !== meta.width || next.naturalHeight !== meta.height || !meta.frame_id) {
    throw new Error('截图尺寸异常，请重新截图');
  }
  // Decode away from the current <img>. An undecoded image never replaces it.
  frame = meta;
  frameEnd = performance.now() + frame.seconds * 1000 - (frame.deliveryMs || 0);
  $('screen').src = image;
  $('x').max = frame.width - 1;
  $('y').max = frame.height - 1;
  $('x').value = $('y').value = '';
  $('marker').hidden = true;
  $('physical').textContent = direct ? '双击请用坐标按钮或 JSON 指令' : '点击截图选点，或输入图片坐标';
  $('picture').hidden = false;
  $('empty').hidden = true;
  const r = frame.region;
  $('details').textContent = frame.width + ' × ' + frame.height + ' · ' + (frame.mode === 'raw' ? 'PNG' : 'JPEG');
  $('frameId').textContent = frame.frame_id;
  $('dimensions').textContent = frame.screen.width + ' × ' + frame.screen.height + ' / ' + frame.width + ' × ' + frame.height;
  $('bounds').textContent = '(' + r.x + ', ' + r.y + ')　' + r.width + ' × ' + r.height;
  $('imageSize').textContent = frame.image_bytes.toLocaleString('en-US') + ' B';
  if (!keepZoom) { zoom = 1; sizePicture(); }
  checkCommand();
}

$('capture').onclick = () => run(async current => {
  const options = {mode: $('mode').value};
  if ($('area').value === 'region') {
    options.region = {x: $('rx').valueAsNumber, y: $('ry').valueAsNumber,
      width: $('rw').valueAsNumber, height: $('rh').valueAsNumber};
  }
  frameEnd = 0;
  feedback('正在获取截图…');
  const data = await api('screen', options);
  if (!current()) return;
  updateLease(data.control);
  await installFrame({...data, deliveryMs: data.transfer.ms}, current);
  if (!current() || !mine()) return;
  $('actionId').textContent = $('actual').textContent = '—';
  $('outcome').textContent = '已截图';
  metrics(data.transfer, data.elapsed_ms);
  feedback('截图已更新，请选择动作', 'good');
});

function point() {
  const x = $('x').valueAsNumber, y = $('y').valueAsNumber;
  if (!frame || !Number.isInteger(x) || !Number.isInteger(y) ||
      x < 0 || y < 0 || x >= frame.width || y >= frame.height) return null;
  return {x, y};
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
  } else $('physical').textContent = '请填写有效的图片坐标';
  render();
}

function imagePoint(event) {
  if (!valid() || pending) return null;
  const box = event.target.getBoundingClientRect();
  const x = Math.floor((event.clientX - box.left) * frame.width / box.width);
  const y = Math.floor((event.clientY - box.top) * frame.height / box.height);
  if (!(x >= 0 && x < frame.width && y >= 0 && y < frame.height)) return null;
  return {x,y};
}

// Browser multi-click sequences emit multiple clicks. Only the first is a
// single-click request. A remote double click is always an explicit count=2.
$('screen').onclick = event => {
  if (event.detail > 1 || event.button !== 0) return;
  const p = imagePoint(event);
  if (!p) return;
  if (direct) return send({type:'click', ...p, button:'left', count:1});
  $('x').value = p.x;
  $('y').value = p.y;
  tab('mouse');
  selectPoint();
};
$('screen').oncontextmenu = event => {
  if (!direct) return;
  event.preventDefault();
  const p = imagePoint(event);
  if (p && event.button === 2) send({type:'click', ...p, button:'right', count:1});
};
$('screen').addEventListener('wheel', event => {
  if (!direct || event.ctrlKey || !event.deltaY) return;
  event.preventDefault();
  const p = imagePoint(event);
  if (!p || !$('steps').reportValidity() || !$('steps').value) return;
  send({type:'scroll', ...p, steps:-Math.sign(event.deltaY) * $('steps').valueAsNumber});
}, {passive:false});
$('x').oninput = $('y').oninput = selectPoint;

function send(action) {
  if (pending || !valid() || !$('waitMs').reportValidity()) return;
  const actions = Array.isArray(action) ? action : [action];
  const action_id = crypto.randomUUID();
  const frame_id = frame.frame_id;
  const refresh = $('autoRefresh').checked;
  const wait_ms = $('waitMs').valueAsNumber;
  frameEnd = 0;
  run(async current => {
    const start = performance.now();
    $('actionId').textContent = action_id;
    $('outcome').textContent = '正在执行';
    $('actual').textContent = $('bytes').textContent = $('timing').textContent = '—';
    feedback(refresh ? '执行中，等待新画面…' : '执行中…');
    let result;
    try {
      result = await api('execute', {action_id, frame_id, actions, wait_ms, refresh});
      if (!current()) return;
      if (result.action_id !== action_id || !['sent','paused','unknown'].includes(result.status)) {
        throw new ApiError('回执不匹配', 0, true);
      }
    } catch (error) {
      if (error.status === 401) throw error;
      if (!current()) return;
      $('timing').textContent = '等待 ' + Math.round(performance.now() - start) + ' ms';
      $('outcome').textContent = error.uncertain ? '执行结果未知' : '请求被拒绝';
      if (error.uncertain) {
        feedback(error.message + '，执行结果未知。不会重发，请重新截图核对。', 'error');
        return;
      }
      throw error;
    }
    updateLease(result.control);
    if (!mine()) return;
    metrics(result.transfer, result.elapsed_ms);
    $('outcome').textContent = ({sent:'已发送',paused:'已暂停',unknown:'执行结果未知'})[result.status] +
      ' · ' + result.completed + '/' + result.total;
    $('actual').textContent = result.physical ? '(' + result.physical.join(', ') + ')' : '无坐标';
    if (actions[0].type === 'text') {
      $('text').value = $('command').value = '';
      checkCommand();
    }
    if (result.frame) {
      try {
        await installFrame({...result.frame, deliveryMs: Math.max(0, result.transfer.ms - result.elapsed_ms)}, current, true);
      }
      catch { feedback('已收到动作回执，回图解码失败，请重新截图核对', 'error'); return; }
    }
    if (!current()) return;
    const reason = messages[result.reason] || '请检查当前画面';
    if (result.status === 'unknown') feedback('执行结果未知，不会重发，请截图核对', 'error');
    else if (result.status === 'paused') feedback('已暂停 · ' + reason + '，已执行 ' + result.completed + ' 步', 'error');
    else if (result.reason) feedback(reason, 'error');
    else feedback(result.frame ? '已发送，画面已更新' : '已发送，请手动获取新截图', 'good');
  });
}

let commandReady = false;
function parseCommand() {
  let value;
  try { value = JSON.parse($('command').value); }
  catch { throw new Error('请检查 JSON 格式'); }
  const actions = Array.isArray(value) ? value : [value];
  if (!actions.length || actions.length > 8) throw new Error('允许 1–8 个动作');
  const fields = {
    click: ['x','y','button','count'], scroll:['x','y','steps'],
    key:['keys'], text:['text'], launch:['app']
  };
  for (const a of actions) {
    if (!a || typeof a.type !== 'string' || !Object.hasOwn(fields, a.type)) throw new Error('不支持此动作类型');
    if (Object.keys(a).some(k => k !== 'type' && !fields[a.type].includes(k))) throw new Error('包含不允许的参数');
    if (actions.length > 1 && (a.type !== 'key' || !Array.isArray(a.keys) || a.keys.length !== 1 ||
        typeof a.keys[0] !== 'string' || !/^(?:[0-9]|multiply|divide|add|subtract|decimal)$/.test(a.keys[0]))) {
      throw new Error('批量仅允许数字或运算单键');
    }
    if (['click','scroll'].includes(a.type) && (!Number.isInteger(a.x) || !Number.isInteger(a.y) ||
        a.x < 0 || a.y < 0 || !frame || a.x >= frame.width || a.y >= frame.height)) throw new Error('图片坐标越界或无画面');
    if (a.type === 'click' && (('count' in a && ![1,2].includes(a.count)) ||
        ('button' in a && !['left','middle','right'].includes(a.button)))) throw new Error('点击参数无效');
    if (a.type === 'scroll' && (!Number.isInteger(a.steps) || !a.steps || Math.abs(a.steps) > 20)) throw new Error('滚动格数无效');
    if (a.type === 'key' && (!Array.isArray(a.keys) || !a.keys.length || a.keys.length > 4 ||
        a.keys.some(k => typeof k !== 'string'))) throw new Error('按键参数无效');
    if (a.type === 'launch' && !['calculator','notepad'].includes(a.app)) throw new Error('应用不在白名单中');
    if (a.type === 'text' && (typeof a.text !== 'string' || !a.text || a.text.length > 2000)) throw new Error('文字参数无效');
  }
  return actions;
}

function checkCommand() {
  commandReady = false;
  const label = $('validation');
  label.className = '';
  if (!$('command').value.trim()) label.textContent = '可批量发送 2–8 个数字或运算键';
  else {
    try {
      const steps = parseCommand();
      label.textContent = steps.length === 1 ? labels[steps[0].type] : steps.length + ' 个按键 · 逐步校验';
      commandReady = true;
    } catch (error) { label.textContent = error.message; label.className = 'error'; }
  }
  $('executeCommand').disabled = pending || !valid() || !commandReady;
}
$('command').oninput = checkCommand;
$('example').onclick = () => {
  $('command').value = JSON.stringify({type:'click', x: Math.floor((frame?.width || 1600) / 2),
    y: Math.floor((frame?.height || 900) / 2), count:1});
  checkCommand();
};
$('executeCommand').onclick = () => {
  try { send(parseCommand()); } catch (error) { report(error); }
};
for (const button of all('[data-click]')) button.onclick = () => {
  const kind = button.dataset.click;
  send({type:'click', ...point(), button: kind === 'right' ? 'right' : 'left', count: kind === 'double' ? 2 : 1});
};
for (const button of all('[data-scroll]')) button.onclick = () => {
  if (!$('steps').reportValidity() || !$('steps').value) return;
  send({type:'scroll', ...point(), steps: $('steps').valueAsNumber * Number(button.dataset.scroll)});
};
const keys = chord => send({type: 'key', keys: chord.toLowerCase().split('+').map(k => k.trim())});
for (const button of all('[data-key]')) button.onclick = () => keys(button.dataset.key);
$('sendKeys').onclick = () => keys($('keys').value);
$('sendText').onclick = () => send({type: 'text', text: $('text').value});
for (const button of all('[data-app]')) button.onclick = () => send({type: 'launch', app: button.dataset.app});

// Metadata polling never refreshes the lease or the desktop.
setInterval(render, 500);
setInterval(() => {
  if (csrf && !pending) status().catch(error => { connected(false); report(error); });
}, 5000);
document.addEventListener('DOMContentLoaded', () => {
  status(true).catch(error => { if (error.status !== 401) report(error); });
});
