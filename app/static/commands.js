'use strict';

// The server applies the same restrictions to all callers, including API clients.
const commandFields = {
  click: ['x', 'y', 'button', 'count'], scroll: ['x', 'y', 'steps'],
  key: ['keys'], text: ['text'], launch: ['app']
};
const modifierNames = new Set(['ctrl', 'alt', 'shift']);
const batchKeys = new Set([...'0123456789', 'add', 'subtract', 'multiply', 'divide', 'decimal']);
const keyNames = new Set([
  ...batchKeys, ...'abcdefghijklmnopqrstuvwxyz', ...Array.from({length:12}, (_, i) => 'f' + (i + 1)),
  'backspace', 'tab', 'enter', 'esc', 'space', 'pageup', 'pagedown', 'end', 'home',
  'left', 'up', 'right', 'down', 'insert', 'delete'
]);

function checkStep(a, prefix, batch) {
  const fail = (field, reason) => { throw new Error(prefix + field + ' · ' + reason); };
  if (!a || typeof a.type !== 'string' || !Object.hasOwn(commandFields, a.type)) {
    fail('type', '允许 click、scroll、key、text、launch');
  }
  if (batch && a.type !== 'key') fail('type', '批量动作只允许 key');
  for (const field of Object.keys(a)) {
    if (field !== 'type' && !commandFields[a.type].includes(field)) {
      fail(/^[a-zA-Z_][a-zA-Z_0-9]{0,31}$/.test(field) ? field : '未知字段', '不允许此参数');
    }
  }
  if (a.type === 'click' || a.type === 'scroll') {
    for (const axis of ['x', 'y']) {
      if (!Number.isInteger(a[axis])) fail(axis, '必填，请使用整数');
      if (!frame) fail(axis, '请先获取截图以检查坐标');
      const max = (axis === 'x' ? frame.width : frame.height) - 1;
      if (a[axis] < 0 || a[axis] > max) fail(axis, '图片坐标范围为 0–' + max);
    }
    if ('count' in a && ![1,2].includes(a.count)) fail('count', '单击填 1，双击填 2');
    if ('button' in a && !['left','right','middle'].includes(a.button)) fail('button', '允许 left、right、middle');
    if (a.type === 'scroll' && (!Number.isInteger(a.steps) || !a.steps || Math.abs(a.steps) > 20)) {
      fail('steps', '请使用 −20 到 20 的非零整数');
    }
  }
  if (a.type === 'launch' && !['calculator','notepad'].includes(a.app)) fail('app', '允许 calculator 或 notepad');
  if (a.type === 'text') {
    if (typeof a.text !== 'string' || !a.text || [...a.text].length > 2000) fail('text', '请输入 1–2000 个字符');
    if (/[\u0000-\u0008\u000b\u000c\u000e-\u001f\ud800-\udfff]/u.test(a.text)) fail('text', '含有无效字符');
  }
  if (a.type === 'key') {
    if (!Array.isArray(a.keys) || !a.keys.length || a.keys.length > 4) fail('keys', '需要含 1–4 个键名的数组');
    if (batch && a.keys.length !== 1) fail('keys', '批量动作每步只允许一个键');
    a.keys.forEach((key, i) => {
      const field = 'keys[' + i + ']';
      if (batch && !batchKeys.has(key)) fail(field, '批量动作只允许单个数字或运算键');
      if (a.keys.indexOf(key) !== i) fail(field, '键名重复');
      if (i === a.keys.length - 1) {
        if (!keyNames.has(key)) fail(field, '末位需要受支持的小写主键名');
      } else if (!modifierNames.has(key)) fail(field, '主键前只允许 ctrl、alt、shift');
    });
  }
}

let commandReady = false;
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
  const label = $('validation');
  label.className = '';
  if (!$('command').value.trim()) label.textContent = '可批量发送 2–8 个数字或运算键';
  else {
    try {
      const steps = parseCommand();
      label.textContent = steps.length === 1 ? labels[steps[0].type] : steps.length + ' 个按键 · 逐步校验';
      commandReady = true;
    } catch (error) {
      label.textContent = error.message;
      label.className = 'error';
    }
  }
  $('command').setAttribute('aria-invalid', String(!commandReady && !!$('command').value.trim()));
  $('executeCommand').disabled = pending || !valid() || !commandReady;
}
$('command').oninput = checkCommand;
$('executeCommand').onclick = () => {
  try { send(parseCommand()); } catch (error) { report(error); }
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
    checkCommand();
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
  $('exampleList').replaceChildren(
    makeExample('单击', {type:'click', x, y},
      'x、y 为截图左上角起算的整数像素坐标，起点为 (0, 0)。button 默认为 left，可改为 right 或 middle。'),
    makeExample('双击', {type:'click', x, y, count:2},
      'count 为 1 表示单击，2 表示双击。双击只需提交一次命令。'),
    makeExample('键盘', {type:'key', keys:['ctrl','a']},
      'keys 使用小写键名。可先列出不重复的 ctrl、alt、shift，最后放主键，如 a、enter、tab 或 f1。'),
    makeExample('文字', {type:'text', text:'你好，小豆'},
      'text 为 1–2000 个字符的字符串，将发送到当前焦点窗口。换行写作 \\n。'),
    makeExample('批量按键', [...'157'].map(key => ({type:'key', keys:[key]})),
      '数组含 2–8 个 key 动作，每步只含一个键。允许数字 0–9 及 add、subtract、multiply、divide、decimal。焦点或界面变化会暂停。')
  );
  $('examples').showModal();
  $('examples').scrollTop = 0;
};
$('closeExamples').onclick = () => $('examples').close();
$('exampleStop').onclick = () => { $('examples').close(); control('stop'); };
