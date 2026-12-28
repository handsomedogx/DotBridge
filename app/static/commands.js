'use strict';

// The server applies the same restrictions to all callers, including API clients.
const commandFields = {
  click: ['x', 'y', 'button', 'count'], scroll: ['x', 'y', 'steps', 'axis'],
  move: ['x', 'y'], drag: ['x', 'y', 'to_x', 'to_y', 'button', 'duration_ms'],
  key: ['keys'], text: ['text'], element: ['element_id', 'action', 'value'], window: ['window_id']
};
const modifierNames = new Set(['ctrl', 'alt', 'shift']);
const keyNames = new Set([
  ...'0123456789abcdefghijklmnopqrstuvwxyz', ...Array.from({length:12}, (_, i) => 'f' + (i + 1)),
  'add', 'subtract', 'multiply', 'divide', 'decimal', 'pause', 'capslock','printscreen','numlock','scrolllock',
  'browser_back', 'browser_forward', 'browser_refresh', 'browser_stop',
  'semicolon','equal','comma','minus','period','slash','backtick','bracketleft','backslash','bracketright','quote',
  'backspace', 'tab', 'enter', 'esc', 'space', 'pageup', 'pagedown', 'end', 'home',
  'left', 'up', 'right', 'down', 'insert', 'delete'
]);

function checkStep(a, prefix, batch) {
  const fail = (field, reason) => { throw new Error(prefix + field + ' · ' + reason); };
  if (!a || typeof a.type !== 'string' || !Object.hasOwn(commandFields, a.type)) {
    fail('type', '允许 click、move、drag、scroll、key、text、element、window');
  }
  if (batch && a.type === 'window') fail('type', '窗口切换必须单独执行');
  for (const field of Object.keys(a)) {
    if (field !== 'type' && field !== 'expect' && !commandFields[a.type].includes(field)) {
      fail(/^[a-zA-Z_][a-zA-Z_0-9]{0,31}$/.test(field) ? field : '未知字段', '不允许此参数');
    }
  }
  if ('expect' in a) {
    if (!a.expect || typeof a.expect !== 'object' || Array.isArray(a.expect) || !Object.keys(a.expect).length) {
      fail('expect','请填写 text 或 window 条件');
    }
    for (const [field, value] of Object.entries(a.expect)) {
      if (!['text','window'].includes(field)) fail('expect','只允许 text 和 window 条件');
      if (typeof value !== 'string' || !value.trim()) fail('expect.' + field, '请输入非空字符串');
      if ([...value].length > (field === 'text' ? 256 : 128)) fail('expect.' + field, '预期文本过长');
    }
  }
  if (['click','scroll','drag','move'].includes(a.type)) {
    for (const axis of a.type === 'drag' ? ['x','y','to_x','to_y'] : ['x','y']) {
      if (!Number.isInteger(a[axis])) fail(axis, '必填，请使用整数');
      if (!frame) fail(axis, '请等待画面同步以检查坐标');
      const max = (axis.endsWith('x') ? frame.width : frame.height) - 1;
      if (a[axis] < 0 || a[axis] > max) fail(axis, '画面坐标范围为 0–' + max);
    }
    if ('count' in a && ![1,2].includes(a.count)) fail('count', '单击填 1，双击填 2');
    if ('button' in a && !['left','right','middle'].includes(a.button)) fail('button', '允许 left、right、middle');
    if (a.type === 'drag' && a.button === 'middle') fail('button', '拖动仅允许 left 或 right');
    if ('duration_ms' in a && (!Number.isInteger(a.duration_ms) || a.duration_ms < 50 || a.duration_ms > 1000)) {
      fail('duration_ms', '请使用 50–1000 的整数');
    }
    if ('axis' in a && !['vertical','horizontal'].includes(a.axis)) fail('axis', '允许 vertical 或 horizontal');
    if (a.type === 'scroll' && (!Number.isInteger(a.steps) || !a.steps || Math.abs(a.steps) > 20)) {
      fail('steps', '请使用 −20 到 20 的非零整数');
    }
  }
  if (a.type === 'window' && (typeof a.window_id !== 'string' || !a.window_id)) fail('window_id', '请从窗口列表选择目标');
  if (a.type === 'element') {
    const node = frame?.tree?.nodes?.find(n => n.id === a.element_id);
    if (!node) fail('element_id', '请从当前画面的控件树中选择');
    if (!node.actions?.includes(a.action)) fail('action', '该控件不支持此动作');
    if ('value' in a && a.action !== 'set_value') fail('value', '仅 set_value 接受此字段');
  }
  if (a.type === 'text' || a.action === 'set_value') {
    const field = a.type === 'text' ? 'text' : 'value';
    const value = a[field];
    if (typeof value !== 'string' || (!value && field === 'text') || [...value].length > 2000) fail(field, '请输入最多 2000 个字符的字符串');
    if (/[\u0000-\u0008\u000b\u000c\u000e-\u001f\ud800-\udfff]/u.test(value)) fail(field, '含有无效字符');
  }
  if (a.type === 'key') {
    if (!Array.isArray(a.keys) || !a.keys.length || a.keys.length > 4) fail('keys', '需要含 1–4 个键名的数组');
    a.keys.forEach((key, i) => {
      const field = 'keys[' + i + ']';
      if (a.keys.indexOf(key) !== i) fail(field, '键名重复');
      if (i === a.keys.length - 1) {
        if (!keyNames.has(key)) fail(field, '末位需要受支持的小写主键名');
      } else if (!modifierNames.has(key)) fail(field, '主键前只允许 ctrl、alt、shift');
    });
  }
}

let commandReady = false, commandFrame = null, windowCommand = false;
function bindCommand(basis = observationRef()) {
  commandFrame = basis;
  clearRejection();
  checkCommand();
}
function parseCommand() {
  let value;
  try { value = JSON.parse($('command').value); }
  catch (error) {
    // SyntaxError messages can include excerpts of private input. Keep only the position.
    const position = error.message.match(/position (\d+)/i);
    const where = position ? '（第 ' + (Number(position[1]) + 1) + ' 个字符附近）' : '';
    throw new Error('JSON 格式错误' + where + '，请检查双引号、逗号和括号');
  }
  const array = Array.isArray(value);
  const actions = array ? value : [value];
  if (!actions.length || actions.length > 8) throw new Error('actions · 允许 1–8 个动作');
  actions.forEach((a, i) => checkStep(a, array ? 'actions[' + i + '].' : '', actions.length > 1));
  return actions;
}

function checkCommand() {
  if (!csrf && $('examples').open) $('examples').close();
  commandReady = false;
  windowCommand = false;
  $('confirmFrame').hidden = true;
  const label = $('validation');
  label.className = '';
  if (!$('command').value.trim()) label.textContent = '可填入单个动作或最多 8 步的数组';
  else {
    try {
      const steps = parseCommand();
      windowCommand = steps.length === 1 && steps[0].type === 'window';
      label.textContent = steps.length === 1 ? labels[steps[0].type] : steps.length + ' 个动作 · 逐步校验';
      if (commandFrame?.partial) {
        label.textContent = '已部分执行，请用剩余步骤替换原命令';
      } else if (windowCommand && (commandFrame?.generation !== generation || commandFrame?.rejected === 'window_changed')) {
        label.textContent = '请从窗口列表重新选择';
      } else if (steps.some(step => step.type === 'element') &&
                 ['element_changed','element_occluded'].includes(commandFrame?.rejected)) {
        label.textContent = '请刷新控件树并重新选择';
      } else if (needsReview(commandFrame)) {
        label.textContent = commandFrame?.rejected ? '请核对目标' : '操作依据已失效';
        $('confirmFrame').hidden = false;
        $('confirmFrame').disabled = pending || !valid(windowCommand);
      } else {
        commandReady = true;
        label.textContent += ' · 依据帧 ' + commandFrame.id.split('.').at(-1);
      }
    } catch (error) {
      label.textContent = error.message;
      label.className = 'error';
    }
  }
  $('command').setAttribute('aria-invalid', String(!commandReady && !!$('command').value.trim()));
  $('executeCommand').disabled = pending || !valid(windowCommand) || !commandReady;
}
// Keep the original observation while a command is typed. In particular, a
// changing caret or a focus switch between keystrokes must not retarget text.
$('command').onbeforeinput = event => {
  const input = event.target;
  if (!input.value || (input.selectionStart === 0 && input.selectionEnd === input.value.length)) {
    commandFrame = observationRef();
  }
};
$('command').oninput = () => {
  if (!$('command').value) commandFrame = null;
  else commandFrame ??= observationRef();
  clearRejection();
  checkCommand();
};
$('confirmFrame').onclick = () => {
  if (pending || !valid(windowCommand)) return;
  bindCommand();
  feedback('已核对当前目标，请再次执行命令');
};
$('executeCommand').onclick = () => {
  try { if (commandReady) send(parseCommand(), commandFrame); } catch (error) { report(error); }
};

function makeExample(name, value, note) {
  const article = document.createElement('article');
  const row = document.createElement('div');
  const title = document.createElement('h3');
  const code = document.createElement('code');
  const help = document.createElement('p');
  const copy = document.createElement('button');
  const fill = document.createElement('button');
  row.className = 'row';
  title.className = 'spacer';
  title.textContent = name;
  code.textContent = JSON.stringify(value);
  help.textContent = note;
  copy.textContent = '复制 JSON';
  copy.ariaLabel = '复制' + name + '示例';
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(code.textContent);
      copy.textContent = '已复制';
      $('copyStatus').textContent = '已复制' + name + '示例';
      setTimeout(() => { copy.textContent = '复制 JSON'; }, 1600);
    } catch {
      window.getSelection().selectAllChildren(code);
      copy.textContent = '按 Ctrl+C 复制';
      $('copyStatus').textContent = '无法直接复制，已选中示例，请按 Ctrl+C';
    }
  };
  fill.textContent = '填入';
  fill.ariaLabel = '填入' + name + '示例';
  fill.className = 'accent';
  fill.onclick = () => {
    $('command').value = code.textContent;
    bindCommand();
    $('examples').close();
    $('command').focus();
  };
  row.append(title, copy, fill);
  article.append(row, code, help);
  return article;
}

$('example').onclick = () => {
  const x = Math.floor((frame?.width || 1600) / 2);
  const y = Math.floor((frame?.height || 900) / 2);
  $('copyStatus').textContent = '填入后请检查参数，再点「执行命令」。';
  const node = frame?.tree?.nodes?.find(n => n.actions?.length && !n.state?.password);
  const action = node?.actions[0] || 'invoke';
  const target = {type:'element', element_id:node?.id || '当前控件 ID', action};
  if (action === 'set_value') target.value = '你好';
  $('exampleList').replaceChildren(
    makeExample('元素操作', target,
      'element_id 必须来自当前画面的控件树。控件详情会列出可用动作，set_value 还需填写 value。'),
    makeExample('单击', {type:'click', x, y},
      'x、y 为画面左上角起算的整数像素坐标，起点为 (0, 0)。button 默认为 left，可改为 right 或 middle。'),
    makeExample('双击', {type:'click', x, y, count:2},
      'count 为 1 表示单击，2 表示双击。双击只需提交一次命令。'),
    makeExample('键盘', {type:'key', keys:['ctrl','a']},
      'keys 使用小写键名。可先列出不重复的 ctrl、alt、shift，最后放主键，如 a、enter、tab 或 f1。'),
    makeExample('文字', {type:'text', text:'你好，小豆'},
      'text 为 1–2000 个字符的字符串，将发送到当前焦点窗口。换行写作 \\n。'),
    makeExample('批量按键', [...'157'].map(key => ({type:'key', keys:[key]})),
      '数组最多 8 步，可混合动作。意外的焦点或界面变化会暂停执行。'),
    makeExample('移动悬停', {type:'move',x,y}, '移动到画面坐标，不按下鼠标。'),
    makeExample('拖拽', {type:'drag', x, y, to_x:Math.floor(x/2), to_y:y, duration_ms:300, button:'left'},
      '起点和终点均在同一张图片内。duration_ms 为 50–1000 毫秒，按钮可用 left 或 right。'),
    makeExample('水平滚动', {type:'scroll',x,y,axis:'horizontal',steps:3},
      'axis 可用 horizontal 或 vertical。steps 的绝对值为 1–20，正数向右或向上。'),
    makeExample('切换窗口', {type:'window',window_id:'窗口列表中的 ID'},
      '先打开窗口列表获取 ID。窗口切换必须单独执行。'),
    makeExample('预期界面', {type:'key',keys:['enter'],expect:{text:'搜索结果'}},
      '动作后核对当前窗口中的可见文本。请把条件改为真实界面应出现的内容。')
  );
  $('examples').showModal();
  $('examples').scrollTop = 0;
};
$('closeExamples').onclick = () => $('examples').close();
$('exampleStop').onclick = () => { $('examples').close(); control('stop'); };
