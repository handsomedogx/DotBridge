'use strict';

// Observation frames are read-only and have a separate lifetime from the action image.
let observation = null;
let observationZoom = 1;
let observeVersion = 0;
function clearObservation() {
  observeVersion++;
  if ($('hd').open) $('hd').close();
  observation = null;
  $('hdImage').hidden = true;
  $('hdImage').removeAttribute('src');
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
      const {image,...meta} = data;
      const next = new Image();
      next.src = image;
      await next.decode();
      if (!current() || !mine() || observeVersion !== version) return;
      observation = meta;
      $('hdImage').src = image;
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
$('openHD').onclick = () => {
  if (!mine() || pending) return;
  fillBounds(frame?.region || deviceScreen);
  $('hd').showModal();
  readHD();
};
$('hd').oncancel = clearObservation;
$('closeHD').onclick = clearObservation;
$('hdStop').onclick = () => { clearObservation(); control('stop'); };
$('hdRead').onclick = readHD;
$('hdEntire').onclick = () => { fillBounds(deviceScreen); readHD(); };
$('hdFit').onclick = fitHD;
$('hdScale').onclick = () => displayHD(1);
$('hdMinus').onclick = () => displayHD(Math.max(.1, observationZoom / 1.5));
$('hdPlus').onclick = () => displayHD(Math.min(8, observationZoom * 1.5));
