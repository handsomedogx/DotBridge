'use strict';

// The panel receives an allowlisted, redacted event stream from LiveScreen.
// It never reads the offer, credentials, desktop, action log or input fields.
class ConnectionDiagnostics {
  constructor() {
    $('openDiagnostics').onclick = () => {
      this.controls();
      $('diagnostics').showModal();
      this.draw();
    };
    $('connectionMode').onchange = () => {
      $('diagnosticNotice').textContent = '';
      this.controls();
    };
    $('applyConnection').onclick = () => {
      this.controls();
      if ($('applyConnection').disabled) return;
      const value = $('connectionMode').value;
      $('diagnosticNotice').textContent = streaming ? '已请求重新连接' : '已预选，下次获取控制权时生效';
      live.setMode(value);
    };
    $('copyDiagnostics').onclick = () => this.copy();
    $('diagnostics').onclose = () => this.clearCopy();
    this.reset();
  }

  reset() {
    this.events = [];
    this.mode = 'auto';
    this.available = null;
    this.expiresAt = null;
    this.forced = false;
    this.stage = '';
    this.failure = '';
    $('connectionMode').value = 'auto';
    $('diagnosticEvents').replaceChildren();
    $('diagnosticStage').textContent = $('diagnosticFailure').textContent = '';
    $('diagnosticFailure').hidden = true;
    $('openDiagnostics').classList.remove('hasFailure');
    $('diagnosticConfig').textContent = '';
    this.clearCopy();
  }

  clearCopy() {
    $('diagnosticNotice').textContent = '';
    $('diagnosticText').value = '';
    $('diagnosticText').hidden = true;
  }

  update({events = [], mode, available, forced, expiresAt, stage}) {
    if (!csrf) return;
    if (mode && mode !== this.mode) {
      this.mode = mode;
      $('connectionMode').value = mode;
    }
    this.available = available;
    this.forced = forced;
    this.expiresAt = expiresAt;
    this.events = events.slice(-120);
    this.stage = stage || this.events.at(-1)?.event || '';
    const failure = this.events.findLast(item => item.error);
    if (failure) this.failure = this.line(failure);
    $('openDiagnostics').classList.toggle('hasFailure', !!this.failure);
    if ($('diagnostics').open) {
      this.controls();
      this.draw();
    }
  }

  controls() {
    const select = $('connectionMode');
    const supported = this.available;
    for (const option of select.options) {
      const disabled = option.value !== 'auto' && !!supported && !supported.includes(option.value);
      if (option.disabled !== disabled) option.disabled = disabled;
    }
    const apply = $('applyConnection');
    apply.disabled = pending || !csrf || (streaming && !mine()) ||
      !!select.selectedOptions[0]?.disabled || typeof live.setMode !== 'function';
    apply.textContent = streaming ? '应用并重连' : '应用设置';
    const config = supported ?
      (supported.length ? '已配置 TURN ' + supported.join(' / ').toUpperCase() : '无有效 TURN 配置') :
      '连接时读取协议配置';
    const mode = this.mode === 'auto' ? '自动' : '强制 TURN ' + this.mode.toUpperCase();
    $('diagnosticConfig').textContent = [
      '当前模式 ' + mode, this.forced && '服务端仅允许中继', config, turnStatus(undefined, this.expiresAt),
      select.selectedOptions[0]?.disabled && '所选协议不可用，请切换模式'
    ].filter(Boolean).join(' · ');
    $('diagnosticStage').textContent = streaming ? this.stage || '正在连接' : '未连接';
    $('diagnosticFailure').hidden = !this.failure;
    $('diagnosticFailure').textContent = this.failure && '最近异常  ' + this.failure;
    $('copyDiagnostics').disabled = !this.events.length;
  }

  line({at, attempt, side, elapsed, event, detail}) {
    return [at, '#' + attempt, side, '+' + elapsed + ' ms', event, detail].filter(Boolean).join('  ');
  }

  draw() {
    const list = $('diagnosticEvents');
    const follow = !list.childElementCount || list.scrollHeight - list.clientHeight - list.scrollTop < 20;
    $('diagnosticCount').textContent = this.events.length ? this.events.length + ' 条记录' : '还没有连接记录';
    list.replaceChildren(...this.events.map(item => {
      const row = document.createElement('li');
      if (item.error) row.className = 'error';
      for (const value of [item.at, '#' + item.attempt, item.side, '+' + item.elapsed + ' ms', item.event]) {
        const cell = document.createElement('span');
        cell.textContent = value;
        row.append(cell);
      }
      if (item.detail) {
        const note = document.createElement('small');
        note.textContent = item.detail;
        row.append(note);
      }
      return row;
    }));
    if (follow) list.scrollTop = list.scrollHeight;
  }

  async copy() {
    const report = ['DotBridge V6 · WebRTC 连接诊断', $('diagnosticConfig').textContent,
      $('diagnosticStage').textContent, $('diagnosticFailure').textContent,
      ...this.events.map(item => this.line(item))].filter(Boolean).join('\n');
    const session = csrf;
    try {
      await navigator.clipboard.writeText(report);
      if (csrf === session && $('diagnostics').open) {
        this.clearCopy();
        $('diagnosticNotice').textContent = '已复制诊断记录';
      }
    } catch {
      if (csrf !== session || !$('diagnostics').open) return;
      const text = $('diagnosticText');
      text.value = report;
      text.hidden = false;
      text.select();
      $('diagnosticNotice').textContent = '已选中诊断记录，请按 Ctrl+C 复制';
    }
  }
}
