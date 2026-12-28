'use strict';

// Never render a proxy error page or retry a request whose outcome is uncertain.
class ApiError extends Error {
  constructor(message, status = 0, uncertain = false) {
    super(message);
    this.status = status;
    this.uncertain = uncertain;
  }
}

function checkHttp(response, path) {
  const status = response.status;
  if (status === 401) {
    if (path !== 'login') signOut();
    throw new ApiError(path === 'login' ? '401 · 访问口令有误' : '401 · 会话已失效，请重新登录', status);
  }
  if (status === 403) throw new ApiError('403 · 权限或来源校验失败，请刷新页面确认登录', status);
  if (status === 502) throw new ApiError('502 · 网关无法连接桌面服务', status, true);
  if (status >= 500) throw new ApiError(status + ' · 服务暂时不可用', status, true);
}

async function requestJson(path, options, timeout = 12000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  const start = performance.now();
  try {
    const response = await fetch('/api/' + path, {...options, signal:controller.signal});
    checkHttp(response, path);
    const status = response.status;
    const json = /^application\/json\b/i.test(response.headers.get('content-type') || '');
    const raw = await response.arrayBuffer();
    let data;
    if (json) {
      try { data = JSON.parse(new TextDecoder().decode(raw)); }
      catch { /* Report a truncated body separately from an HTML error page. */ }
    }
    if (!data || typeof data !== 'object' || Array.isArray(data)) {
      throw new ApiError(status + (json ? ' · JSON 响应不完整' : ' · 收到 HTML 或非 JSON 响应'), status, true);
    }
    if (!response.ok) {
      const detail = data.detail;
      if (status === 423) updateLease({state:'free', seconds:0});
      const field = data.errors?.[0]?.field;
      const error = new ApiError(status + ' · ' + (field ? field + ' · ' : '') + (messages[detail] || '请求失败，请检查服务'), status, detail === 'duplicate_action');
      if (status === 409 && path === 'execute') {
        error.reason = detail;
        error.target = data.target;
        error.change = data.change;
      }
      throw error;
    }
    data.transfer = {bytes: raw.byteLength, ms: Math.round(performance.now() - start)};
    return data;
  } catch (error) {
    if (error instanceof ApiError) throw error;
    throw new ApiError(controller.signal.aborted ? '请求超时' : '网络中断或连接失败', 0, true);
  } finally {
    clearTimeout(timer);
  }
}

// Decode in a separate image, then swap the visible source in one step.
function releaseImage(img) {
  if (img.src.startsWith('blob:')) URL.revokeObjectURL(img.src);
  img.removeAttribute('src');
}

async function loadImage(meta, target, current, transfer) {
  if (!/^[A-Za-z0-9_-]{32}$/.test(meta.frame_id) ||
      meta.image_url !== '/api/frames/' + meta.frame_id ||
      !['image/jpeg','image/png'].includes(meta.mime_type)) {
    throw new ApiError('图片地址或格式异常');
  }
  const start = performance.now();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 12000);
  let url;
  try {
    const res = await fetch(meta.image_url, {
      signal:controller.signal, cache:'no-store', mode:'same-origin',
      credentials:'same-origin', redirect:'error'
    });
    checkHttp(res, 'image');
    if (res.status === 423) updateLease({state:'free', seconds:0});
    if (!res.ok) throw new ApiError(res.status + ' · 图片已失效或不可访问', res.status);
    if (res.headers.get('content-type') !== meta.mime_type) throw new ApiError('未收到预期图片');
    const blob = await res.blob();
    transfer.bytes += blob.size;
    transfer.ms += Math.round(performance.now() - start);
    if (blob.size !== meta.image_bytes) throw new ApiError('图片传输不完整');
    if (!current() || !mine()) return false;
    const next = new Image();
    url = URL.createObjectURL(blob);
    next.src = url;
    await next.decode();
    if (next.naturalWidth !== meta.width || next.naturalHeight !== meta.height) throw new ApiError('图片尺寸不匹配');
    if (!current() || !mine()) return false;
    const old = target.src;
    target.src = url;
    url = null;
    if (old.startsWith('blob:')) URL.revokeObjectURL(old);
    return true;
  } catch (error) {
    if (error instanceof ApiError) throw error;
    throw new ApiError(controller.signal.aborted ? '图片读取超时' : '图片网络中断或解码失败');
  } finally {
    clearTimeout(timer);
    if (url) URL.revokeObjectURL(url);
  }
}
