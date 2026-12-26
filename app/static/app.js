'use strict';

const $ = id => document.getElementById(id);
const all = selector => document.querySelectorAll(selector);
const remaining = deadline => Math.max(0, Math.ceil((deadline - performance.now()) / 1000));
const isRemote = location.protocol === 'https:';
$('connection').textContent = isRemote ? 'HTTPS 连接' : '本机连接';

const labels = {
  login: '登录控制台', logout: '退出登录', acquire: '获取控制权', release: '释放控制',
  stop: '停止控制', expired: '控制到期', screen: '获取截图', click: '鼠标点击',
  scroll: '鼠标滚动', key: '发送按键', text: '发送文字', launch: '启动应用'
};
const messages = {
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
  const res = await fetch('/api/' + path, opts);
  const data = await res.json();
  if (res.ok) return data;
  if (res.status === 401 && path !== 'login') signOut();
  if (data.detail === 'stale_frame' || data.detail === 'action_failed') frameEnd = 0;
  throw new Error(messages[data.detail] || '请求失败，请检查连接');
}

function clearFrame() {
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
  $('release').disabled = pending || !mine();
  $('capture').disabled = pending || !mine();
  $('logout').disabled = pending;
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
  $('spec').textContent = [device.os, s.width + ' × ' + s.height,
    monitors.length + ' 个显示器', monitors.map(m => m.dpi_x).join(' / ') + ' DPI'].join('　·　');
  $('spec').title = monitors.map(m => (m.primary ? '主屏 ' : '副屏 ') +
    m.width + ' × ' + m.height + ' (' + m.x + ', ' + m.y + ') ' + m.dpi_x + ' DPI').join('\n');
  if (initial) {
    $('welcome').hidden = true;
    $('console').hidden = $('logout').hidden = false;
    for (const [id, key] of Object.entries({rx:'x', ry:'y', rw:'width', rh:'height'})) $(id).value = s[key];
    feedback(control.state === 'mine' ? '请先获取截图' : '获取控制权后即可截图');
  }
  if (frame && frame.frame_id !== frame_id) frameEnd = 0;
  updateLease(control);
  if (initial) await logs();
}

async function logs() {
  const {logs: entries} = await api('logs');
  if (!csrf) return;
  $('logs').replaceChildren(...entries.map(entry => {
    const li = document.createElement('li');
    const time = document.createElement('time');
    const result = document.createElement('span');
    time.textContent = entry.time;
    result.textContent = entry.outcome === 'ok' ? '成功' : '失败';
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
    if (version === revision && csrf) await logs();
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
  run(async current => {
    const data = await api('control/' + command, {});
    if (!current()) return;
    updateLease(data);
    feedback(command === 'acquire' ? (valid() ? '控制已续期' : '控制已获取，请获取截图') :
      (command === 'stop' ? '已停止所有会话的控制' : '已释放控制权'), 'good');
  }, command === 'stop');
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

$('capture').onclick = () => run(async current => {
  const options = {mode: $('mode').value};
  if ($('area').value === 'region') {
    options.region = {x: $('rx').valueAsNumber, y: $('ry').valueAsNumber,
      width: $('rw').valueAsNumber, height: $('rh').valueAsNumber};
  }
  clearFrame();
  feedback('正在获取截图…');
  const data = await api('screen', options);
  if (!current()) return;
  const {image, ...meta} = data;
  $('screen').src = image;
  await $('screen').decode();
  if (!current()) return;
  frame = meta;
  frameEnd = performance.now() + frame.seconds * 1000;
  $('x').max = frame.width - 1;
  $('y').max = frame.height - 1;
  $('picture').hidden = false;
  $('empty').hidden = true;
  const r = frame.region;
  $('details').textContent = frame.width + ' × ' + frame.height + ' · ' + frame.frame_id.slice(0, 7);
  $('details').title = '帧 ' + frame.frame_id + '　范围 (' + r.x + ', ' + r.y + ') ' + r.width + ' × ' + r.height;
  sizePicture();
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

$('screen').onclick = event => {
  if (!frame) return;
  const box = event.target.getBoundingClientRect();
  $('x').value = Math.floor((event.clientX - box.left) * frame.width / box.width);
  $('y').value = Math.floor((event.clientY - box.top) * frame.height / box.height);
  tab('mouse');
  selectPoint();
};
$('x').oninput = $('y').oninput = selectPoint;

function send(action) {
  if (!valid()) return;
  run(async current => {
    const result = await api('action', {action_id: crypto.randomUUID(), frame_id: frame.frame_id, ...action});
    if (!current()) return;
    if (action.type === 'text') $('text').value = '';
    const at = result.physical ? ' (' + result.physical.join(', ') + ')' : '';
    feedback('已发送' + at + '，请重新截图确认', 'good');
  });
}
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

// Poll only lease and device metadata. Captures always require an explicit click.
setInterval(render, 500);
setInterval(() => {
  if (csrf && !pending) status().catch(error => { connected(false); report(error); });
}, 5000);
status(true).catch(error => { if (error.message !== messages.login_required) report(error); });
