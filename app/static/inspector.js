'use strict';

// Keep remote UI strings as text. No remote URL is navigated or loaded as an asset.
let infoMode = false;
let selectedNode = null;
let nodeIndex = new Map();
const operationTitles = {
  invoke:'调用', click:'点击', focus:'聚焦', toggle:'切换', select:'选中',
  expand:'展开', collapse:'收起', set_value:'设置值'
};
const stateTitles = {
  focused:'已聚焦', selected:'已选择', checked:'已勾选', expanded:'已展开',
  readonly:'只读', read_only:'只读', password:'密码', required:'必填'
};
const nodeText = node => node.state?.password ? '受保护内容' :
  [...new Set([node.name,node.text].filter(Boolean))].join('\n');
const nodeState = node => [
  node.state?.enabled === false ? '禁用' : '可用',
  ...Object.entries(node.state || {}).filter(([key,v]) => v && key !== 'enabled')
    .map(([key,v]) => stateTitles[key] || key + '=' + v)
].join(' · ');
const boundsText = rect => rect ? '(' + rect.x + ', ' + rect.y + ') ' + rect.width + ' × ' + rect.height : '无坐标';
function element(tag, text, className = '') {
  const item = document.createElement(tag);
  item.textContent = text;
  item.className = className;
  return item;
}
function fillCommand(action, basis) {
  $('command').value = JSON.stringify(action);
  bindCommand(basis);
  $('command').focus({preventScroll:true});
  feedback('命令已填入，核对参数后执行');
}
function clearCopy() {
  $('readClipboard').hidden = true;
  delete $('readClipboard').dataset.id;
  $('clipboardText').textContent = '';
}
// A UIA read is tied to the foreground window in this stream. An unrelated
// pixel update (clock, blinking caret) need not invalidate its identifiers.
let treeUntil = 0;
function discardTree() {
  treeUntil = 0;
  if (frame) frame.tree = null;
  $('treeState').removeAttribute('title');
  renderInspector(null);
  checkCommand();
}
function expireTree() {
  if (treeUntil && performance.now() >= treeUntil) {
    discardTree();
    $('treeState').textContent = '已过期';
  }
}
function showTree(open) {
  $('inspector').hidden = !open;
  $('readTree').setAttribute('aria-expanded', String(open));
  $('readTree').lastChild.textContent = open ? '刷新控件树' : '读取控件树';
}
$('closeTree').onclick = () => showTree(false);
$('readTree').onclick = () => {
  if (!valid() || pending || !direct) return;
  const source = frame;
  showTree(true);
  discardTree();
  $('treeState').textContent = '读取中';
  run(async current => {
    try {
      const result = await api('tree', {frame_id:source.frame_id});
      if (!current()) return;
      updateLease(result.control);
      const at = new Date(result.captured_at);
      const ttl = result.seconds * 1000 - result.transfer.ms;
      if (!valid() || result.frame_id !== source.frame_id || frame.session_id !== source.session_id ||
          !result.window_id || frame.window_id !== result.window_id ||
          source.window_id !== frame.window_id || !(ttl > 0) || !Number.isFinite(at.valueOf())) {
        throw new ApiError('窗口已变化或读取超时，请重新读取控件树');
      }
      treeUntil = performance.now() + ttl;
      frame.tree = {...result.tree, captured:at, source:result.frame_id};
      renderInspector();
      checkCommand();
      feedback('控件树读取于 ' + at.toLocaleTimeString());
    } catch (error) {
      if (current() && mine()) $('treeState').textContent = '读取失败';
      throw error;
    }
  });
};
function clearInspector() {
  showTree(false);
  treeUntil = 0;
  $('treeState').removeAttribute('title');
  clearCopy();
  infoMode = false;
  for (const id of ['windowsDialog','clipboardDialog']) if ($(id).open) $(id).close();
  $('windowList').replaceChildren();
  $('treeSearch').value = '';
  $('treeFilter').value = $('infoFilter').value = 'all';
  renderInspector(null);
}

function highlight(bounds) {
  const overlay = $('elementHighlight');
  overlay.hidden = true;
  const r = frame?.region;
  if (!bounds || !r || frame.tree?.source !== frame.frame_id || !Number.isFinite(bounds.width) || !Number.isFinite(bounds.height)) return;
  const left = Math.max(bounds.x - r.x, 0);
  const top = Math.max(bounds.y - r.y, 0);
  const right = Math.min(bounds.x + bounds.width - r.x, r.width);
  const bottom = Math.min(bounds.y + bounds.height - r.y, r.height);
  if (left >= right || top >= bottom) return;
  overlay.style.left = (100*left/r.width) + '%';
  overlay.style.top = (100*top/r.height) + '%';
  overlay.style.width = (100*(right-left)/r.width) + '%';
  overlay.style.height = (100*(bottom-top)/r.height) + '%';
  overlay.hidden = false;
}
function subject(node) {
  const type = (node.type + ' ' + node.role).toLowerCase();
  if (/image|graphic|\bimg\b|图片|图像/.test(type)) return 'image';
  if (node.url || /hyperlink|\blink\b|链接/.test(type)) return 'link';
  return 'text';
}
function associatedLink(node) {
  if (subject(node) !== 'image' || node.state?.password) return '';
  let parent = nodeIndex.get(node.parent);
  for (let depth = 0; parent && depth < 64; depth++) {
    if (parent.state?.password) return '';
    if ((parent.type === 'Hyperlink' || parent.role === 'link') && parent.url) return parent.url;
    parent = nodeIndex.get(parent.parent);
  }
  return '';
}
function infoLabel(node) {
  const category = subject(node);
  if (category === 'image') return '图片';
  if (node.role === 'heading' || node.type === 'Header') return '标题';
  if (/[¥￥$€£]\s*\d|\d\s*(?:元|美元|港币)/u.test(nodeText(node))) return '价格候选';
  return category === 'link' ? '链接' : '文字';
}
function selectNode(node, row) {
  const detail = $('nodeDetail');
  const previous = document.querySelector('.inspectItem[aria-pressed=true]');
  if (previous) previous.setAttribute('aria-pressed','false');
  detail.replaceChildren();
  const hide = !node || selectedNode === node;
  selectedNode = hide ? null : node;
  detail.hidden = hide;
  highlight(selectedNode?.bounds);
  if (hide) return;
  row.setAttribute('aria-pressed','true');
  const heading = element('div', '', 'row');
  const close = element('button','收起详情','plain');
  close.onclick = () => selectNode(null);
  heading.append(element('strong', [node.type, node.role].filter(Boolean).join(' · ')),element('code', node.id, 'spacer'),close);
  detail.append(heading);
  const value = nodeText(node);
  if (value) detail.append(element('p', value, 'selectable'));
  if (node.url && !node.state?.password) detail.append(element('p',node.url,'url selectable'));
  const related = associatedLink(node);
  if (related) detail.append(element('p','关联链接 ' + related,'url selectable'));
  detail.append(element('p', nodeState(node) + ' · ' + boundsText(node.bounds)));
  const bar = element('div','','row nodeActions');
  if (node.actions?.length && node.state?.enabled !== false && !node.state?.password) {
    const select = document.createElement('select');
    select.id = 'elementAction';
    select.ariaLabel = '元素动作';
    for (const action of node.actions) {
      select.add(new Option((operationTitles[action] || '执行') + ' · ' + action, action));
    }
    // Prefer the native provider's action for links and buttons.
    if (node.actions.includes('invoke')) select.value = 'invoke';
    const fill = element('button','填入命令','accent');
    fill.id = 'elementFill';
    fill.disabled = pending || !valid();
    fill.onclick = () => {
      const action = {type:'element',element_id:node.id,action:select.value};
      if (select.value === 'set_value') action.value = '';
      fillCommand(action, observationRef(frame.tree.source));
    };
    bar.append(select,fill);
  } else bar.append(element('span','仅可观察','muted'));
  if (node.bounds?.width > 0 && node.bounds?.height > 0) {
    const observe = element('button','查看原图');
    observe.id = 'elementHD';
    observe.disabled = pending || !mine();
    observe.onclick = () => observeBounds(node.bounds);
    bar.append(observe);
  }
  detail.append(bar);
  row.scrollIntoView({block:'nearest'});
}

function makeRow(node, depth) {
  const item = document.createElement('li');
  const row = element('button','','inspectItem');
  row.setAttribute('aria-pressed','false');
  item.dataset.elementId = node.id;
  if (node.parent != null) item.dataset.parentId = node.parent;
  row.classList.toggle('focused', !!node.state?.focused);
  const value = nodeText(node);
  const type = String(node.type || '控件');
  const preview = value || (node.state?.password ? '' : node.url) || type;
  const details = [type, node.role, preview, node.id, boundsText(node.bounds), nodeState(node),
    (node.actions || []).join(', ')].filter(Boolean).join(' · ');
  row.title = details;
  row.ariaLabel = details;
  if (infoMode) {
    row.append(element('small', infoLabel(node)));
    row.append(element('span', preview));
    if (node.url && !node.state?.password) row.append(element('code',node.url,'url'));
    const related = associatedLink(node);
    if (related) row.append(element('code','关联链接 ' + related,'url'));
  } else {
    row.style.setProperty('--level', Math.min(depth,6));
    const kind = element('small', type);
    row.append(kind, element('span',preview,'itemName'),element('code',node.id));
  }
  row.onclick = () => selectNode(node,row);
  row.onmouseenter = () => highlight(node.bounds);
  row.onmouseleave = () => highlight(selectedNode?.bounds);
  item.append(row);
  return item;
}

function documentSummary(content, filter, query) {
  if (!content || !['all','article','price','heading'].includes(filter)) return null;
  const summary = element('li','','documentSummary');
  const matches = text => typeof text === 'string' && text && text.toLowerCase().includes(query);
  if (filter !== 'price' && matches(content.title)) summary.append(element('h3',content.title));
  if (filter === 'heading') {
    for (const heading of (content.headings || []).filter(matches)) {
      if (heading !== content.title) summary.append(element('p',heading));
    }
  }
  if (filter === 'all' || filter === 'article') {
    if (matches(content.url)) summary.append(element('p',content.url,'url'));
    for (const paragraph of (content.paragraphs || []).filter(matches)) {
      summary.append(element('p',paragraph));
    }
  }
  if (filter === 'all' || filter === 'price') {
    const prices = (content.prices || []).filter(matches);
    if (prices.length) summary.append(element('p','价格候选　' + prices.join('　·　'),'prices'));
  }
  return summary.childElementCount ? summary : null;
}

function markSnapshot() {
  if (!frame?.tree || frame.tree.source === frame.frame_id) return;
  if (frame.tree.status === 'ok') $('treeState').textContent = '采集快照';
  $('treeState').classList.remove('synced');
  highlight(null);
}

function renderInspector(tree = frame?.tree) {
  selectNode(null);
  const allNodes = tree?.nodes || [];
  nodeIndex = new Map(allNodes.map(node => [node.id,node]));
  const status = {ok:'已同步',partial:'部分可见',unavailable:'不可用'};
  $('treeState').textContent = tree ? status[tree.status] || '未读取' : '未读取';
  if (tree?.captured) $('treeState').title = tree.captured.toLocaleString();
  $('treeState').classList.toggle('synced', tree?.status === 'ok');
  if (tree) markSnapshot();
  $('treeTab').setAttribute('aria-pressed',String(!infoMode));
  $('infoTab').setAttribute('aria-pressed',String(infoMode));
  const stamp = tree?.captured ? tree.captured.toLocaleTimeString() + ' · ' : '';
  $('windowTitle').title = $('windowTitle').textContent = stamp + (tree?.window || '当前窗口');
  $('treeFilter').hidden = infoMode;
  $('infoFilter').hidden = !infoMode;
  $('treeList').replaceChildren();
  $('infoList').replaceChildren();
  $('treeList').hidden = $('infoList').hidden = true;
  const filter = $(infoMode ? 'infoFilter' : 'treeFilter').value;
  const query = $('treeSearch').value.toLowerCase().trim();
  const summary = infoMode && documentSummary(tree?.content, filter, query);
  const documentNode = infoMode && allNodes.find(n => n.type === 'Document');
  const documentIds = new Set();
  if (documentNode) {
    documentIds.add(documentNode.id);
    for (const n of allNodes) if (documentIds.has(n.parent)) documentIds.add(n.id);
  }
  const nodes = allNodes.filter(n => {
    if (documentIds.size > 1 && !documentIds.has(n.id)) return false;
    if (summary && n === documentNode) return false;
    if (summary && filter === 'all' && subject(n) === 'text' && tree.content.paragraphs?.length) return false;
    if (summary && filter === 'heading' && tree.content.headings?.length) return false;
    if (infoMode && (filter === 'article' || (filter === 'price' && summary))) return false;
    if (infoMode && (n.state?.password || (subject(n) === 'text' && !nodeText(n).trim()))) return false;
    if (infoMode && filter !== 'all') {
      if (filter === 'price' && infoLabel(n) !== '价格候选') return false;
      if (filter === 'heading' && infoLabel(n) !== '标题') return false;
      if (!['price','heading'].includes(filter) && subject(n) !== filter) return false;
    }
    if (filter === 'action' && !n.actions?.length) return false;
    if (filter === 'focused' && !n.state?.focused) return false;
    return !query || [nodeText(n),n.type,n.role,n.id,n.state?.password ? '' : n.url,associatedLink(n)].join(' ').toLowerCase().includes(query);
  });
  $('treeCount').textContent = infoMode ? nodes.length + (summary?.childElementCount || 0) + ' 条可见内容' :
    nodes.length + ' / ' + allNodes.length + ' 个控件';
  $('treeHint').textContent = nodes.length ? '选择查看详情' : 'Windows UI Automation';
  $('inspectorEmpty').hidden = !!nodes.length || !!summary;
  if (!nodes.length && !summary) {
    const [title, hint] = !tree ? ['尚未读取','读取当前窗口的可见控件和内容'] :
      allNodes.length ? ['没有匹配项','请调整搜索或筛选条件'] :
      ['暂无可见控件','可使用屏幕预览或框选放大核对内容'];
    $('inspectorEmpty').querySelector('strong').textContent = title;
    $('inspectorEmpty').querySelector('p').textContent = hint;
    return;
  }
  const levels = new Map();
  for (const node of allNodes) levels.set(node.id, (levels.get(node.parent) ?? -1) + 1);
  const list = $(infoMode ? 'infoList' : 'treeList');
  list.replaceChildren(...nodes.map(n => makeRow(n, levels.get(n.id))));
  if (summary) list.prepend(summary);
  list.hidden = false;
}
$('treeTab').onclick = () => { infoMode = false; renderInspector(); };
$('infoTab').onclick = () => { infoMode = true; renderInspector(); };
$('treeSearch').oninput = $('treeFilter').onchange = $('infoFilter').onchange = () => renderInspector();

for (const button of all('[data-close]')) button.onclick = () => button.closest('dialog').close();
for (const button of all('[data-stop]')) button.onclick = () => {
  button.closest('dialog').close();
  control('stop');
};
$('openLogs').onclick = () => { $('activity').showModal(); logs().catch(report); };
$('openSettings').onclick = () => { initializeWait(); $('settings').showModal(); };
$('windowsDialog').onclose = () => $('windowList').replaceChildren();
$('openWindows').onclick = () => run(async current => {
  const basis = observationRef();
  $('windowsDialog').showModal();
  $('windowHint').textContent = '正在读取窗口列表…';
  try {
    const {windows} = await api('windows');
    if (!current() || !$('windowsDialog').open || !mine()) return;
    $('windowHint').textContent = windows.length ? (valid(true) ? '选择目标窗口填入命令，确认后点击执行。' : '请等待画面同步后再切换窗口。') : '暂无可切换窗口';
    $('windowList').replaceChildren(...windows.map(w => {
      const li = document.createElement('li');
      const choose = element('button','','pickWindow');
      choose.append(element('strong', w.title || '无标题'),element('code',w.window_id),
        element('span', w.active ? '当前窗口' : w.minimized ? '最小化' : '选择'));
      choose.onclick = () => {
        $('windowsDialog').close();
        setMode(true);
        fillCommand({type:'window',window_id:w.window_id},basis);
      };
      li.append(choose);
      return li;
    }));
  } catch (error) {
    if (current()) $('windowHint').textContent = error.message;
    throw error;
  }
});
$('clipboardDialog').onclose = () => { $('clipboardText').textContent = ''; };
$('readClipboard').onclick = () => run(async current => {
  const action_id = $('readClipboard').dataset.id;
  if (!action_id || !mine()) return;
  clearCopy();
  $('clipboardDialog').showModal();
  $('clipboardText').textContent = '正在读取本次复制的文本…';
  try {
    const result = await api('clipboard',{action_id});
    if (current() && mine() && $('clipboardDialog').open) $('clipboardText').textContent = result.text || '本次复制没有文本';
  } catch (error) {
    if (current()) $('clipboardText').textContent = error.message;
    throw error;
  }
});
