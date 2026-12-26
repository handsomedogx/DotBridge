'use strict';

// Observation frames are read-only and have a separate lifetime from the action image.
let observation = null;
let observationZoom = 1;
let observeVersion = 0;
let selecting = false;
let dragStart = null;
let consumed = false;
function clearObservation() {
  stopSelection();
  observeVersion++;
  if ($('hd').open) $('hd').close();
  observation = null;
  $('hdImage').hidden = true;
  releaseImage($('hdImage'));
  $('hdInfo').textContent = '等待截图';
  $('hdMeta').textContent = '';
}
function fillBounds(r) {
  for (const [id, key] of Object.entries({hx:'x', hy:'y', hw:'width', hh:'height'})) $(id).value = r[key];
}
function displayHD(ratio) {
  if (!observation) return;
  observationZoom = ratio;
  $('hdImage').style.width = Math.max(1, observation.width * ratio) + 'px';
  $('hdInfo').textContent = '原图 ' + observation.width + ' × ' + observation.height +
    '　·　' + Math.round(ratio * 100) + '%';
}
function fitHD() {
  if (observation) displayHD(Math.min($('hdView').clientWidth / observation.width,
    $('hdView').clientHeight / observation.height, 1));
}
function readHD() {
  const region = {x:$('hx').valueAsNumber,y:$('hy').valueAsNumber,
    width:$('hw').valueAsNumber,height:$('hh').valueAsNumber};
  const version = ++observeVersion;
  run(async current => {
    $('hdInfo').textContent = '正在获取原图…';
    try {
      const data = await api('observe', {mode:'raw',region});
      if (!current() || !mine()) return;
      updateLease(data.control);
      if (!await loadImage(data, $('hdImage'), () => current() && observeVersion === version, data.transfer)) return;
      observation = data;
      const meta = data;
      $('hdImage').hidden = false;
      $('hdMeta').textContent = 'frame_id ' + meta.frame_id + ' · 原屏 ' + meta.screen.width + ' × ' + meta.screen.height +
        ' · 区域 (' + region.x + ', ' + region.y + ') ' + meta.width + ' × ' + meta.height +
        ' · ' + meta.transfer.ms + ' ms · 响应 ' + meta.transfer.bytes.toLocaleString('en-US') + ' B';
      displayHD(1);
    } catch (error) {
      if (current()) $('hdInfo').textContent = error.message + '，未更新';
      throw error;
    }
  });
}
function observeBounds(region) {
  if (!mine() || pending) return;
  const s = deviceScreen;
  const x = Math.max(s.x, Math.floor(region.x));
  const y = Math.max(s.y, Math.floor(region.y));
  const right = Math.min(s.x + s.width, Math.ceil(region.x + region.width));
  const bottom = Math.min(s.y + s.height, Math.ceil(region.y + region.height));
  if (!(right > x && bottom > y)) return feedback('观察区域超出桌面', 'error');
  fillBounds({x,y,width:right-x,height:bottom-y});
  $('hd').showModal();
  readHD();
}
$('openHD').onclick = () => observeBounds(frame?.region || deviceScreen);
$('hd').oncancel = clearObservation;
$('closeHD').onclick = clearObservation;
$('hdStop').onclick = () => { clearObservation(); control('stop'); };
$('hdRead').onclick = readHD;
$('hdEntire').onclick = () => { fillBounds(deviceScreen); readHD(); };
$('hdFit').onclick = fitHD;
$('hdScale').onclick = () => displayHD(1);
$('hdMinus').onclick = () => displayHD(Math.max(.1, observationZoom / 1.5));
$('hdPlus').onclick = () => displayHD(Math.min(8, observationZoom * 1.5));

// This gesture is local only. Pointer capture lets a drag end outside the image.
function stopSelection() {
  if (dragStart && $('screen').hasPointerCapture(dragStart.id)) $('screen').releasePointerCapture(dragStart.id);
  selecting = false;
  dragStart = null;
  $('selection').hidden = true;
  $('boxZoom').setAttribute('aria-pressed','false');
  $('picture').classList.remove('selecting');
}
$('boxZoom').onclick = () => {
  if (selecting) {
    stopSelection();
    feedback('已退出框选');
    return;
  }
  if (!mine() || !frame || pending) return;
  selecting = true;
  $('boxZoom').setAttribute('aria-pressed','true');
  $('picture').classList.add('selecting');
  feedback('在预览图中拖动框选高清区域，按 Esc 取消');
};
function relativePoint(event) {
  const rect = $('screen').getBoundingClientRect();
  return {
    x: Math.max(0,Math.min(1,(event.clientX - rect.left) / rect.width)),
    y: Math.max(0,Math.min(1,(event.clientY - rect.top) / rect.height))
  };
}
$('screen').onpointerdown = event => {
  consumed = false;
  if (!selecting || event.button !== 0 || dragStart) return;
  event.preventDefault();
  consumed = true;
  dragStart = {...relativePoint(event), id:event.pointerId};
  $('screen').setPointerCapture(event.pointerId);
};
$('screen').onpointermove = event => {
  if (dragStart?.id !== event.pointerId) return;
  const end = relativePoint(event), box = $('selection');
  box.style.left = 100 * Math.min(dragStart.x, end.x) + '%';
  box.style.top = 100 * Math.min(dragStart.y, end.y) + '%';
  box.style.width = 100 * Math.abs(end.x - dragStart.x) + '%';
  box.style.height = 100 * Math.abs(end.y - dragStart.y) + '%';
  box.hidden = false;
};
$('screen').onpointerup = event => {
  if (dragStart?.id !== event.pointerId || !frame) return;
  event.preventDefault();
  const from = dragStart, to = relativePoint(event);
  const box = $('screen').getBoundingClientRect(), r = frame.region;
  stopSelection();
  if (Math.abs(to.x - from.x) * box.width < 3 || Math.abs(to.y - from.y) * box.height < 3) {
    feedback('未框选有效区域，未发送任何输入');
    return;
  }
  const left = Math.floor(Math.min(from.x, to.x) * r.width);
  const top = Math.floor(Math.min(from.y, to.y) * r.height);
  const right = Math.ceil(Math.max(from.x, to.x) * r.width);
  const bottom = Math.ceil(Math.max(from.y, to.y) * r.height);
  observeBounds({x:r.x + left, y:r.y + top, width:right-left, height:bottom-top});
  feedback('已框选只读区域，操作帧保持不变');
};
$('screen').onpointercancel = stopSelection;
$('screen').addEventListener('click', event => {
  if (selecting || consumed) {
    event.preventDefault();
    event.stopImmediatePropagation();
  }
}, true);
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && selecting) {
    stopSelection();
    feedback('已退出框选');
  }
});
