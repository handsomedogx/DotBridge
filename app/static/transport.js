'use strict';

// Never render a proxy error page or retry a request whose outcome is uncertain.
class ApiError extends Error {
  constructor(message, status = 0, uncertain = false) {
    super(message);
    this.status = status;
    this.uncertain = uncertain;
  }
}

async function requestJson(path, options, timeout = 12000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  const start = performance.now();
  try {
    const response = await fetch('/api/' + path, {...options, signal:controller.signal});
    const status = response.status;
    const json = /^application\/json\b/i.test(response.headers.get('content-type') || '');
    const raw = await response.arrayBuffer();
    let data;
    if (json) {
      try { data = JSON.parse(new TextDecoder().decode(raw)); }
      catch { /* Report a truncated body separately from an HTML error page. */ }
    }
    if (status === 401) {
      if (path !== 'login') signOut();
      throw new ApiError(path === 'login' ? '401 · 访问口令有误' : '401 · 会话已失效，请重新登录', status);
    }
    if (status === 403) throw new ApiError('403 · 权限或来源校验失败，请刷新页面确认登录', status);
    if (status === 502) throw new ApiError('502 · 网关无法连接桌面服务', status, true);
    if (!data || typeof data !== 'object' || Array.isArray(data)) {
      throw new ApiError(status + (json ? ' · JSON 响应不完整' : ' · 收到 HTML 或非 JSON 响应'), status, true);
    }
    if (!response.ok) {
      const detail = data.detail;
      if (['stale_frame','duplicate_action','action_failed'].includes(detail)) frameEnd = 0;
      if (status === 423) updateLease({state:'free', seconds:0});
      throw new ApiError(status + ' · ' + (messages[detail] || '请求失败，请检查服务'), status, status >= 500);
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
