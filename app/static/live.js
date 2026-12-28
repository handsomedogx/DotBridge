'use strict';

// Never collect SDP, endpoints, ICE errorText, arbitrary exception messages,
// credentials or desktop content. Keep only known candidate types and states.
function candidateSummary(sdp) {
  const counts = {host:0,srflx:0,prflx:0,relay:0};
  const families = {IPv4:0,IPv6:0,mDNS:0,udp:0,tcp:0};
  for (const line of sdp.split(/\r?\n/)) {
    const type = line.match(/^a=candidate:.*? typ (host|srflx|prflx|relay)\b/)?.[1];
    if (!type) continue;
    counts[type]++;
    const fields = line.split(/\s+/);
    const family = fields[4]?.includes(':') ? 'IPv6' : fields[4]?.endsWith('.local') ? 'mDNS' : 'IPv4';
    families[family]++;
    const proto = fields[2]?.toLowerCase();
    if (proto==='udp' || proto==='tcp') families[proto]++;
  }
  for (const [key,n] of Object.entries(families)) if (n) counts[key]=n;
  return Object.entries(counts).map(([type,n]) => type + '=' + n).join(' ');
}

function turnKind(url) {
  if (url.startsWith('turns:')) return 'tls';
  if (url.startsWith('turn:')) return url.endsWith('transport=tcp') ? 'tcp' : 'udp';
  return null;
}

const iceErrorHints = {
  401:'认证失败', 403:'服务拒绝', 437:'分配不匹配', 438:'认证挑战过期',
  441:'凭据错误', 442:'传输不支持', 486:'分配配额不足', 508:'中继容量不足',
  701:'该网络接口无法访问 ICE 服务'
};

// Negotiate only capabilities proved in this particular browser. No additional
// media connection, extension or decoder download is needed.
const AVC_BASELINE = 'avc1.42C028';
const syncInterval = 2000;
const crcTable = Uint32Array.from({length:256}, (_,word) => {
  for (let bit=0; bit<8; bit++) word = (word >>> 1) ^ ((word & 1) ? 0xedb88320 : 0);
  return word;
});

// Check the whole payload, including pointer data, before opening any decoder.
function payloadCRC(bytes, offset) {
  let crc = 0xffffffff;
  for (let i=offset; i<bytes.length; i++) crc = (crc >>> 8) ^ crcTable[(crc ^ bytes[i]) & 255];
  return (crc ^ 0xffffffff) >>> 0;
}

async function availableScreenCodecs() {
  const [webp, avc] = await Promise.allSettled([
    (async () => {
      const sample = document.createElement('canvas');
      sample.width = sample.height = 1;
      const blob = await new Promise(resolve => sample.toBlob(resolve,'image/webp'));
      if (blob?.type !== 'image/webp') return false;
      const image = await createImageBitmap(blob);
      image.close();
      return true;
    })(),
    (async () => typeof VideoDecoder === 'function' &&
      typeof EncodedVideoChunk === 'function' &&
      (await VideoDecoder.isConfigSupported({codec:AVC_BASELINE})).supported)()
  ]);
  const codecs = ['png'];
  if (webp.value) codecs.push('webp');
  if (avc.value) codecs.push('h264');
  return codecs;
}

class ScreenCodecError extends Error {
  constructor(codec) {
    super('screen_codec');
    this.codec = codec;
  }
}

// Each H.264 packet contains SPS/PPS and one independent Annex-B IDR.
// No reference frames survive a dropped packet, reset or session change.
async function decodeKeyPicture(data, codec, version) {
  if (!/^avc1\.[0-9a-f]{6}$/i.test(codec)) throw Error();
  let picture, timer;
  const decoder = new VideoDecoder({
    output: frame => {
      if (picture) frame.close();
      else picture = frame;
    },
    error: () => {} // flush() rejects on decoder failure
  });
  try {
    decoder.configure({codec, optimizeForLatency:true});
    decoder.decode(new EncodedVideoChunk({type:'key',timestamp:version,data}));
    await Promise.race([decoder.flush(), new Promise((_,reject) => {
      timer = setTimeout(() => reject(Error()), 3000);
    })]);
    if (!picture) throw Error();
    return picture;
  } catch (error) {
    picture?.close();
    throw error;
  } finally {
    clearTimeout(timer);
    if (decoder.state !== 'closed') decoder.close();
  }
}

// A single ordered channel. Only acknowledge a version after all its regions
// decode and paint. No desktop input is carried or retried here.
class LiveScreen {
  constructor(canvas, pointer, callbacks) {
    Object.assign(this, callbacks, {canvas, pointer, active:false, supportsCompat:true, adaptive:false});
    this.unsupported = new Set();
    this.clearDiagnostics();
  }

  clearDiagnostics() {
    this.events = [];
    this.attempt = this.relayRetryAt = 0;
    this.mode = 'auto';
    this.profile = 'ai';
    this.available = this.expiresAt = null;
    this.forced = false;
    this.stage = '';
  }

  setProfile(profile) {
    if (!this.adaptive || !['ai','balanced','smooth'].includes(profile) || this.profile === profile) return;
    this.profile = profile;
    this.log(null,'画面模式', {ai:'AI 节流',balanced:'平衡',smooth:'流畅'}[profile]);
    if (this.active) this.start();
  }

  async screenOptions() {
    if (!this.adaptive) return {};
    this.codecs ??= Promise.race([availableScreenCodecs(),
      new Promise(resolve => setTimeout(() => resolve(['png']),1000))]);
    return {profile:this.profile,codecs:(await this.codecs).filter(c => !this.unsupported.has(c)),
      ...(this.syncProtocol===1 ? {sync_protocol:1} : {})};
  }

  decodeFailed(link,error) {
    if (this.link !== link) return;
    if (error instanceof ScreenCodecError && !this.unsupported.has(error.codec)) {
      this.unsupported.add(error.codec);
      this.log(link,'解码失败',error.codec.toUpperCase()+' · 降级并重新建立基帧',true);
      const {compat,relayOnly,kind} = link;
      this.stop();
      this.active = true;
      this.connect(relayOnly ? [kind] : null,compat);
      return;
    }
    const stage = link.pipeline || '接收校验';
    this.log(link,stage+'失败','暂停输入，重新请求完整画面',true,true);
    this.reset(link);
  }

  notify() {
    const {events,mode,available,forced,expiresAt,active,stage} = this;
    this.onDiagnostics?.({events,mode,available,forced,expiresAt,active,stage});
  }

  log(link, event, detail='', error=false, stage=false) {
    if (link && link !== this.link) return;
    const elapsed = link ? Math.round(performance.now() - link.opened) :
      this.attempt && this.lastStarted ? Math.round(performance.now()-this.lastStarted) : 0;
    this.events.push({at:new Date().toTimeString().slice(0,8), attempt:this.attempt,
      side:'浏览器', elapsed, event, detail, error});
    if (this.events.length > 120) this.events.shift();
    if (stage) this.stage = [event,detail].filter(Boolean).join(' · ');
    this.notify();
  }

  importTrace(link, trace) {
    if (!trace?.ref || !Array.isArray(trace.events)) return;
    // A final read can outlive a lost link. Only append to its original
    // diagnostic history, never to a new login or another negotiation.
    if (this.link !== link && (link.history !== this.events || trace.ref !== link.ref)) return;
    if (link.ref !== trace.ref) {
      link.ref = trace.ref;
      link.serverEvents = 0;
    }
    for (const [index,row] of trace.events.entries()) {
      const seq = row.seq ?? index + 1;
      if (seq <= link.serverEvents) continue;
      const {at,elapsed,event,detail,error} = row;
      this.events.push({at,elapsed,event,detail,error,side:'桌面',attempt:link.attempt ?? this.attempt});
      if (this.events.length > 120) this.events.shift();
      link.serverEvents = seq;
      if (event === '收到画面确认') link.confirmed = true;
    }
    this.notify();
  }

  async readTrace(link, force=false) {
    if (this.link !== link || !link.ref || (!force && link.confirmed)) return;
    if (link.reading) {
      if (force) link.repeatTrace = true;
      return;
    }
    link.reading = true;
    try {
      const trace = await this.api('live/diagnostics');
      if (trace.ref === link.ref) this.importTrace(link,trace);
    } catch (error) {
      if (!link.traceError) this.log(link,'诊断查询失败','HTTP ' + (error.status || '不可达'),true);
      link.traceError = true;
    } finally {
      link.reading = false;
      if (link.repeatTrace) {
        link.repeatTrace = false;
        this.readTrace(link,true);
      }
    }
  }

  setMode(mode) {
    if (!['auto','udp','tcp','tls','compat','https'].includes(mode)) return;
    if (this.rtcEnabled === false && mode !== 'compat' && mode !== 'https') return;
    this.mode = mode;
    const label = {auto:'自动',compat:this.portable ? '二进制差分' : '兼容模式',https:'仅 HTTPS 差分'}[mode];
    this.log(null, '模式已选择',label || '强制 TURN ' + mode.toUpperCase());
    if (this.active) this.start();
  }

  start() {
    this.stop();
    this.pollFailures = 0;
    this.active = true;
    this.connect();
  }

  stop() {
    this.active = false;
    clearTimeout(this.retry);
    const link = this.link;
    this.link = null;
    if (!link) return;
    clearInterval(link.timer);
    clearTimeout(link.syncRetry);
    clearTimeout(link.gatherTimer);
    link.finishGather?.();
    if (link.reservation) this.api('live/cancel',{reservation:link.reservation}).catch(() => {});
    if (link.compat) link.channel?.close();
    link.pc?.close();
    link.shape?.close();
  }

  lost(link, reason='连接中断', retry=true, skipIce=false) {
    if (link !== this.link) return;
    const next = link.remaining?.[0];
    const canRelay = !skipIce && next && Date.now() >= this.relayRetryAt &&
      (!this.expiresAt || Date.now() < this.expiresAt*1000);
    const detail = [link.pc?.iceConnectionState && 'ICE ' + link.pc.iceConnectionState,
      link.pc?.connectionState && 'PC ' + link.pc.connectionState,
      link.channel && '通道 ' + link.channel.readyState,link.totalBytes+' B'].filter(Boolean).join(' / ');
    this.log(link,reason,detail,true,true);
    this.readTrace(link,true);
    this.stop();
    this.active = true; // the user can explicitly reconnect without taking another lease
    this.onState({state:'offline',healthy:false,route:'—'});
    if (this.portable && link.compat === 'http') {
      // The first WS -> HTTP fallback is always available. Only subsequent
      // transport failures count as retries. Never acquire a lease here.
      if (!retry || !this.recover || this.pollFailures >= 5) {
        return this.log(null,'已暂停重试','在连接诊断中应用设置以重连',true,true);
      }
      const delay = 2 ** this.pollFailures++;
      this.log(null,'等待重连',delay+' s');
      this.retry = setTimeout(() => this.connect(null,'http'),delay*1000);
      return;
    }
    if (retry && (link.compat || (this.mode==='auto' && !this.forced && !canRelay))) {
      const path = link.compat ? 'http' : 'ws';
      this.log(null,path==='ws' ? '自动切换 WebSocket' : '使用 HTTP 二进制差分');
      this.retry = setTimeout(() => this.connect(null,path),link.compat==='http' ? 1200 : 100);
      return;
    }
    if (!retry || this.mode !== 'auto') {
      this.log(null,'已暂停重试','在连接诊断中选择模式并应用');
      return;
    }
    const delay = canRelay ? 200 : Math.max(1800, this.forced ? this.relayRetryAt-Date.now() : 0);
    this.log(null,canRelay ? '准备切换中继' : '等待重连',
      canRelay ? 'TURN '+next.toUpperCase() : Math.ceil(delay/1000)+' s');
    this.retry = setTimeout(() => this.connect(canRelay ? link.remaining : null), delay);
  }

  async connect(remaining=null, compat=null) {
    if (!this.active) return;
    const link = this.link = {opened:performance.now(), bytes:0, totalBytes:0, frames:0, painted:0,
      queue:Promise.resolve(), pending:0, last:performance.now(), route:'—',
      probed:0, sampled:0, sample:-1, ready:false, remaining:[], seenErrors:new Set(),
      syncId:'', decodeGeneration:0, nextSync:0};
    link.attempt = ++this.attempt;
    link.history = this.events;
    this.lastStarted = link.opened;
    this.onState({state:'connecting', route:link.route, healthy:false});
    if (this.link !== link) return;
    link.timer = setInterval(() => this.tick(link), 250);
    try {
      link.options = await this.screenOptions();
      if (this.link !== link) return;
      if (this.rtcEnabled === false || compat || this.mode==='compat' || this.mode==='https') {
        return await this.connectCompat(link,compat || (this.mode==='https'?'http':'ws'));
      }
      if (typeof RTCPeerConnection !== 'function' && this.mode==='auto') {
        return this.lost(link,'当前浏览器环境未提供 RTCPeerConnection',true,true);
      }
      this.log(link,'读取 ICE 配置','',false,true);
      const config = await this.api('live/config', {});
      if (this.link !== link) return;
      const turns = new Map();
      for (const server of config.iceServers) {
        const kind = turnKind(server.urls);
        if (kind) turns.set(kind,server);
      }
      const stun = config.iceServers.filter(server => server.urls.startsWith('stun:'));
      this.available = [...turns.keys()];
      this.expiresAt = link.turnExpiresAt = config.turnExpiresAt;
      this.forced = config.iceTransportPolicy === 'relay';
      link.turnEnabled = turns.size > 0;
      const explicit = this.mode !== 'auto';
      const routes = explicit ? [this.mode] : remaining || this.available;
      const kind = explicit || this.forced || remaining ? routes[0] : null;
      link.kind = kind;
      link.relayOnly = !!(explicit || this.forced || remaining);
      link.remaining = link.relayOnly ? routes.slice(1) : routes.slice();
      this.log(link,'配置已返回', 'STUN '+stun.length+' · TURN '+(this.available.join('/').toUpperCase() || '无'));
      if (config.turnError) {
        const reason = config.turnError === 'cf_turn_auth' ? 'Cloudflare TURN 密钥验证失败' :
          config.turnError === 'cf_turn_invalid_response' ? 'Cloudflare TURN 响应无效' : 'Cloudflare TURN 凭据签发失败';
        if (link.relayOnly) return this.lost(link,reason,false);
        this.log(link,reason,'仅尝试直连',true);
      }
      if (typeof RTCPeerConnection !== 'function') {
        return this.lost(link,'当前浏览器环境未提供 RTCPeerConnection',false);
      }
      if (link.relayOnly && !turns.has(kind)) {
        const expired = this.expiresAt && Date.now() >= this.expiresAt*1000;
        return this.lost(link,expired ? 'TURN 凭据已过期' : '所选 TURN 协议未配置',false);
      }
      if (link.relayOnly && this.relayRetryAt > Date.now()) {
        return this.lost(link,'TURN 配额退避中，稍后重试',false);
      }
      const route = link.relayOnly ? 'relay' : location.hostname === '127.0.0.1' ? 'host' : 'direct';
      const label = link.relayOnly ? 'TURN '+kind.toUpperCase() : route === 'host' ? '本机直连' : '直连 + STUN';
      if (link.relayOnly && config.prepareRelay) {
        this.log(link,'等待桌面中继分配',label,false,true);
        const prepared = await this.api('live/prepare',{transport:kind});
        if (this.link !== link) {
          if (prepared.reservation) this.api('live/cancel',{reservation:prepared.reservation}).catch(() => {});
          return;
        }
        this.importTrace(link,prepared.diagnostics);
        if (!prepared.reservation) return this.lost(link,'桌面未取得 '+label+' 候选');
        link.reservation = prepared.reservation;
      }
      this.log(link,'创建 WebRTC',label,false,true);
      const pc = link.pc = new RTCPeerConnection({
        iceServers:link.relayOnly ? [turns.get(kind)] : route === 'host' ? [] : stun,
        iceTransportPolicy:link.relayOnly ? 'relay' : 'all'
      });
      const channel = link.channel = pc.createDataChannel('desktop-v6', {ordered:true});
      pc.onicecandidateerror = e => {
        if (this.link !== link) return;
        const code = Number.isInteger(e.errorCode) ? e.errorCode : 0;
        if ([486,508].includes(code)) this.relayRetryAt = Date.now()+60000;
        if (link.seenErrors.has(code)) return;
        link.seenErrors.add(code);
        // One unusable interface (701) does not imply that all candidates failed.
        this.log(link,'ICE 候选警告',label+' · '+code+' '+(iceErrorHints[code] || ''),code!==701);
      };
      pc.onicegatheringstatechange = () => this.log(link,'ICE 收集',pc.iceGatheringState);
      pc.oniceconnectionstatechange = () => {
        this.log(link,'ICE 连接',pc.iceConnectionState,pc.iceConnectionState==='failed',!link.frame);
        if (pc.iceConnectionState==='failed') this.lost(link,'ICE 连通性检查失败');
      };
      pc.onsignalingstatechange = () => this.log(link,'信令',pc.signalingState);
      channel.binaryType = 'arraybuffer';
      channel.onmessage = e => this.receive(link, new Uint8Array(e.data));
      channel.onopen = () => {
        if (this.link !== link) return;
        this.log(link,'DataChannel 已打开','等待首帧',false,true);
        this.flushSync(link);
        this.route(link);
        this.tick(link);
      };
      channel.onclose = () => this.lost(link,'DataChannel 已关闭');
      channel.onerror = () => this.lost(link,'DataChannel 错误');
      pc.onconnectionstatechange = () => {
        this.log(link,'PeerConnection',pc.connectionState,pc.connectionState==='failed');
        if (['closed','failed','disconnected'].includes(pc.connectionState)) {
          this.lost(link,'PeerConnection '+pc.connectionState);
        }
      };
      const gather = new Promise(resolve => {
        link.finishGather = resolve;
        pc.onicecandidate = event => { if (!event.candidate) resolve(); };
        link.gatherTimer = setTimeout(() => resolve('timeout'), link.relayOnly ? 8500 : 5000);
      });
      this.log(link,'创建 Offer','',false,true);
      await pc.setLocalDescription(await pc.createOffer());
      if (this.link !== link) return;
      const dtls = pc.sctp?.transport;
      if (dtls) dtls.onstatechange = () => this.log(link,'DTLS',dtls.state,dtls.state==='failed');
      this.log(link,'等待本地候选',label,false,true);
      const timedOut = await gather;
      clearTimeout(link.gatherTimer);
      if (this.link !== link) return;
      const sdp = pc.localDescription.sdp;
      this.log(link,timedOut ? '候选收集达到时限' : '本地候选',candidateSummary(sdp));
      if (this.mode==='auto' && !this.forced && !/^a=candidate:/m.test(sdp)) {
        return this.lost(link,'浏览器 ICE 候选为零',true,true);
      }
      if (link.relayOnly && !sdp.includes(' typ relay ')) {
        return this.lost(link,'浏览器未取得 '+label+' 候选');
      }
      this.log(link,'提交 Offer',label,false,true);
      const offer = {sdp,route,...link.options};
      if (link.relayOnly && config.turnTransports) offer.transport = kind;
      if (link.reservation) offer.reservation = link.reservation;
      let reply = await this.api('live/offer', offer);
      if (this.link !== link) return;
      link.reservation = null;
      this.importTrace(link,reply.diagnostics);
      this.log(link,'收到 Answer',candidateSummary(reply.sdp));
      if (reply.familyMismatch) return this.lost(link,'无法配对：两端中继 IPv4 / IPv6 不匹配');
      if (link.relayOnly && !reply.sdp.includes(' typ relay ')) {
        if (explicit || this.forced || !stun.length) return this.lost(link,'桌面未取得 '+label+' 候选');
        this.log(link,'仅浏览器取得中继','桌面尝试用 STUN 接入该中继',true,true);
        reply = await this.api('live/offer', {sdp,route:'direct',...link.options});
        if (this.link !== link) return;
        this.importTrace(link,reply.diagnostics);
        this.log(link,'收到第二次 Answer',candidateSummary(reply.sdp));
      }
      link.id = reply.session_id;
      this.log(link,'应用 Answer','',false,true);
      await pc.setRemoteDescription({type:'answer', sdp:reply.sdp});
      if (this.link !== link) return;
      link.answered = performance.now();
      this.log(link,'等待 ICE 与数据通道',label,false,true);
    } catch (error) {
      const detail = error.status ? 'HTTP '+error.status :
        ['NotAllowedError','NotSupportedError','InvalidStateError','OperationError','SecurityError','TypeError','SyntaxError']
          .includes(error.name) ? error.name : '超时或网络错误';
      this.lost(link,link.compat ? '兼容画面连接失败 · '+detail : this.stage+'失败 · '+detail);
    }
  }


  async connectCompat(link, transport) {
    link.compat = transport;
    const secure = location.protocol === 'https:';
    const name = link.route = transport==='ws' ? (secure?'WSS':'WS') : (secure?'HTTPS':'HTTP');
    this.log(link,this.portable ? '申请差分画面' : '申请兼容画面',name,false,true);
    if (transport === 'ws' && typeof WebSocket !== 'function') {
      return this.lost(link,'浏览器未提供 WebSocket');
    }
    const result = await this.api('live/connect',{transport,...link.options});
    if (this.link !== link) return;
    link.id = result.session_id;
    this.importTrace(link,result.diagnostics);
    if (transport === 'http') {
      const abort = new AbortController();
      link.channel = {
        readyState:'open',
        send: text => {
          if (text.startsWith('ack:')) link.pendingAck = text.slice(4);
          if (text==='reset' || text.startsWith('reset:')) {
            link.requestReset = true;
            link.pendingAck = null;
          }
        },
        close: () => {
          link.channel.readyState = 'closed';
          abort.abort();
        }
      };
      link.firstPing = performance.now();
      this.log(link,'等待二进制差分',name,false,true);
      this.flushSync(link);
      return this.poll(link,abort.signal);
    }
    // No credential in a URL or a subprotocol. The one-use ticket is valid
    // only together with the authenticated cookie, exact origin and lease.
    const socket = new WebSocket((secure?'wss://':'ws://')+location.host+'/api/live/ws');
    socket.binaryType = 'arraybuffer';
    link.channel = {
      get readyState() { return ['connecting','open','closing','closed'][socket.readyState]; },
      send: text => socket.send(text),
      close: () => socket.close()
    };
    link.handshake = performance.now();
    socket.onopen = () => {
      if (this.link !== link) return socket.close();
      socket.send('ticket:'+result.ticket);
      delete result.ticket;
      this.log(link,'WebSocket 已打开','等待鉴权和首帧',false,true);
      this.flushSync(link);
      this.tick(link);
    };
    socket.onmessage = e => {
      if (!(e.data instanceof ArrayBuffer)) return this.lost(link,'兼容通道数据格式异常');
      this.receive(link,new Uint8Array(e.data));
    };
    socket.onerror = () => this.lost(link,'WebSocket 连接失败');
    socket.onclose = () => this.lost(link,'WebSocket 已关闭');
  }

  async poll(link, signal) {
    // One long poll at a time. The next request confirms the last successful
    // Canvas paint. A failed request drops the entire chain and starts afresh.
    while (this.link === link) {
      const ping = Math.floor(performance.now());
      const body = {session_id:link.id, ping, ack:link.pendingAck, reset:!!link.requestReset};
      if (body.reset && link.options.sync_protocol) body.sync_id = link.syncId;
      link.pendingAck = null;
      link.requestReset = false;
      const response = await fetch('/api/live/poll',{
        method:'POST',mode:'same-origin',credentials:'same-origin',redirect:'error',cache:'no-store',
        headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},
        body:JSON.stringify(body),signal
      });
      if (this.link !== link) return;
      checkHttp(response,'live/poll');
      if (!response.ok || response.headers.get('content-type')!=='application/octet-stream') {
        return this.lost(link,'差分请求失败 · HTTP '+response.status);
      }
      const bytes = await response.arrayBuffer();
      if (this.link !== link) return;
      const view = new DataView(bytes);
      let offset = 0;
      if (!view.byteLength || view.byteLength > 96*1024*1024+4096) throw Error();
      while (offset < view.byteLength) {
        const length = view.getUint32(offset);
        offset += 4;
        if (!length || offset+length>view.byteLength) throw Error();
        link.bytes += 4;
        link.totalBytes += 4;
        this.receive(link,new Uint8Array(bytes,offset,length));
        offset += length;
      }
      await link.queue;
    }
  }


  async route(link) {
    try {
      const stats = await link.pc.getStats();
      if (this.link !== link) return;
      const transport = [...stats.values()].find(item => item.selectedCandidatePairId);
      const pair = stats.get(transport?.selectedCandidatePairId) ||
        [...stats.values()].find(item => item.type === 'candidate-pair' && item.selected && item.state === 'succeeded');
      const local = stats.get(pair?.localCandidateId), remote = stats.get(pair?.remoteCandidateId);
      link.candidates = [local?.candidateType, remote?.candidateType];
      link.route = !link.candidates.every(Boolean) ? '—' :
        link.candidates.includes('relay') ? 'TURN' : '直连';
      link.protocol = local?.protocol;
      link.relayProtocol = local?.relayProtocol;
      link.iceRtt = Number.isFinite(pair?.currentRoundTripTime) ? pair.currentRoundTripTime * 1000 : null;
      if (link.route !== '—' && link.pairId !== pair.id) {
        link.pairId = pair.id;
        this.log(link,'已选 ICE 路径', [link.route,link.candidates.join(' / '),
          link.protocol,link.relayProtocol && '浏览器至中继 '+link.relayProtocol].filter(Boolean).join(' · '));
      } else if (!link.frame && !pair) {
        const pairs = [...stats.values()].filter(item => item.type === 'candidate-pair');
        const counts = ['waiting','in-progress','succeeded','failed'].map(state =>
          state+'='+pairs.filter(p=>p.state===state).length).join(' ');
        if (link.pairCounts !== counts) {
          link.pairCounts = counts;
          this.log(link,'ICE 候选对检查',counts);
        }
      }
    } catch {
      Object.assign(link, {route:'—', candidates:null, protocol:null, relayProtocol:null, iceRtt:null});
    }
  }

  healthy(link) {
    const now = performance.now();
    return link?.ready && !link.reset && !link.awaitingBase && link.frame &&
      link.channel.readyState === 'open' && (link.compat || link.pc.connectionState === 'connected') &&
      (!link.behindSince || now - link.behindSince < 1600) &&
      (!link.waitingSince || now - link.waitingSince < 1600 || link.metrics?.repairing) &&
      now - Math.min(link.probed, link.sampled) < 1600;
  }

  // Map the desktop's monotonic clock to the browser's monotonic clock using
  // the lowest measured round trip. Never compare wall clocks across devices.
  frameAge(link=this.link, now=performance.now()) {
    if (!link?.frame) return null;
    const {captured_ms} = link.frame;
    if (Number.isFinite(captured_ms) && Number.isFinite(link.clockOffset)) {
      return Math.max(0,now - captured_ms - link.clockOffset);
    }
    if (Number.isFinite(link.ageAtPaint)) return Math.max(0,link.ageAtPaint + now - link.frameAt);
    return null;
  }

  valid(id, windowOnly = false) {
    const link = this.link;
    // On an active desktop the health packet can announce a later version
    // while this one is being drawn. The server checks the exact observation
    // and every intervening change again immediately before Windows input.
    return Boolean(this.healthy(link) && link.frame.frame_id === id &&
      (link.frame.controllable || windowOnly) &&
      (link.compat !== 'http' || link.confirmedFrame));
  }

  canSync(link=this.link) {
    // Manual rescue is also available during automatic recovery, before the
    // first frame, and while retries are paused. Only debounce user clicks.
    return this.active && this.syncProtocol === 1 && this.link === link &&
      performance.now() >= (link?.manualAfter || 0);
  }

  // Preserve the original observation. A subsequent delta proves that the
  // server saw the previous ACK. Never substitute the new frame for the target.
  async waitForObservation(id) {
    const link = this.link;
    if (!link?.options?.sync_protocol) return;
    const waiting = () => this.link===link && this.healthy(link) && link.frame.frame_id===id &&
      (link.confirmedFrame!==id || link.behindSince || link.pending || link.parts);
    if (!waiting()) return;
    if (link.compat !== 'http') link.channel.send('ping:' + Math.floor(performance.now()));
    const deadline = performance.now() + Math.min(320,Math.max(65,1.5*(link.rtt || 0)));
    while (waiting() && performance.now()<deadline) {
      await new Promise(resolve => setTimeout(resolve,12));
    }
  }

  tick(link) {
    if (this.link !== link) return;
    const now = performance.now();
    if (link.channel?.readyState === 'open') {
      if (link.compat !== 'http') {
        try { link.channel.send('ping:' + Math.floor(now)); }
        catch { return this.lost(link,'通道探测发送失败'); }
      }
      link.firstPing ??= now;
      // Ordered frame chunks can queue ahead of a pong on a slow relay. Bytes
      // prove network progress only. They never renew capture or input validity.
      const lastProbe = link.probed || link.firstPing;
      const receiving = link.lastChunkAt && now - link.lastChunkAt < 4500;
      if (now - lastProbe > 4500 && (!receiving || (link.frame && now - lastProbe > 15000))) {
        return this.lost(link,'数据通道探测超时');
      }
      // Probes can still succeed while the browser's decoder has stopped.
      if (link.behindSince && now - link.behindSince > 4500 && !(receiving && link.parts)) {
        return this.lost(link,'画面解码未推进');
      }
      if ((link.reset || link.awaitingBase) && now - link.resetAt > 8000) {
        return this.lost(link,link.awaitingBase ? '等待全帧 ACK 确认超时' : '同步完整画面超时');
      }
      if (!link.frame && !link.delayed && now - link.firstPing > 2500) {
        link.delayed = true;
        const waiting = link.pending ? '正在'+(link.pipeline || '解码') :
          link.parts ? '接收中 · 已收 '+link.size+' B' :
          link.metrics?.capture_healthy === false ? '桌面采集未就绪' : '未收到图像分片';
        this.log(link,'首帧仍未绘制',waiting,true,true);
      }
      if (!link.frame && !link.reset && !receiving && !link.pending && now - link.firstPing > 8000) {
        return this.lost(link,'首帧接收超时');
      }
    } else if (link.compat==='ws' && now - link.handshake > 5000) {
      return this.lost(link,'WebSocket 握手超时');
    } else if (link.answered && now - link.answered > (link.relayOnly ? 10000 : 6000)) {
      return this.lost(link,'ICE / DataChannel 建立超时');
    } else if (now - link.opened > 34000) return this.lost(link,this.stage+'超时');
    const elapsed = (now - link.last) / 1000;
    if (elapsed >= 1) {
      link.fps = link.frames / elapsed;
      link.bps = link.bytes / elapsed;
      link.frames = link.bytes = 0;
      link.last = now;
      if (link.pc) this.route(link);
      if (!link.frame || link.reset || link.awaitingBase ||
          now - (link.answered || link.firstPing) < 10000) this.readTrace(link);
    }
    this.reportState(link,now);
  }

  reportState(link,now=performance.now()) {
    if (this.link !== link || !this.onState) return;
    const healthy = Boolean(this.healthy(link));
    const recovering = !!(link.reset || link.awaitingBase);
    const responding = !!link.probed && now - link.probed < 1600;
    const captureHealthy = responding ? (link.metrics?.capture_healthy ??
      (link.ready && now - link.sampled < 1600)) : null;
    const congested = !!link.metrics?.congested;
    const delayed = !!link.behindSince || !!link.metrics?.pending;
    // An unchanged desktop can have a very old capture timestamp. Start
    // measuring delay only once the sender reports genuinely outstanding work.
    const waitingMs = link.waitingSince ? now - link.waitingSince : 0;
    const lagging = waitingMs > 1600 && !link.metrics?.repairing;
    if (link.frame && !healthy && link.wasHealthy && !recovering) {
      this.log(link,'画面过期', !responding ? '缺少及时的通道响应' :
        captureHealthy ? '传输或解码没有推进' : '桌面捕获健康检查失败',true,true);
    } else if (link.frame && healthy && !link.wasHealthy) {
      this.log(link,'画面已同步',link.route,false,true);
    }
    link.wasHealthy = healthy;
    if (healthy && link.confirmedFrame) {
      link.stableSince ??= now;
      if (now - link.stableSince >= 5000) this.pollFailures = 0;
    } else link.stableSince = null;
    const state = recovering ? 'recovering' :
      healthy ? (now - link.painted > 1100 && !delayed ? 'static' : 'live') :
      link.frame || (link.firstPing && now - link.firstPing > 2000) ? 'stale' : 'connecting';
    const {fps,bps,rtt,route,totalBytes,candidates,protocol,relayProtocol,iceRtt,turnExpiresAt} = link;
    const turnEnabled = link.turnEnabled && (!turnExpiresAt || Date.now() < turnExpiresAt * 1000);
    this.onState({state, healthy, fps, bps, rtt, route, frame_id:link.frame?.frame_id,
      responding, captureHealthy, congested, delayed, lagging, ageMs:this.frameAge(link,now),
      open:link.channel?.readyState==='open', metrics:link.metrics, codec:link.frame?.encoding,
      encodeMs:link.frame?.encode_ms, lossless:link.frame?.lossless,
      totalBytes, candidates, protocol, relayProtocol, iceRtt, turnEnabled, turnExpiresAt});
  }

  pauseInput(link,requested=true) {
    // A server-initiated sync might be announced between two fragments
    // of the new keyframe, or while decoding it. Preserve that work; the
    // expected epoch and post-decode checks discard the previous generation.
    if (requested) {
      link.parts = null;
      link.pending = link.queued = 0;
      link.decodeGeneration = (link.decodeGeneration || 0) + 1;
    }
    link.ready = link.confirmed = false;
    link.reset = true;
    link.resetAt = performance.now();
    link.confirmedFrame = null;
    link.awaitingBase = null;
    link.behindSince = null;
    link.waitingSince = null;
    this.reportState(link);
  }

  flushSync(link) {
    if (link.queuedSync && link===this.link) {
      link.queuedSync = false;
      this.reset(link);
    }
  }

  reset(link,manual=false) {
    if (this.link !== link || (manual && !this.canSync(link))) return;
    if (manual) {
      const deadline = performance.now() + syncInterval;
      // Don't race another negotiation against a pending connect: its late
      // installation could invalidate the new channel on the server.
      if (link && (!link.channel || link.channel.readyState === 'connecting')) {
        link.queuedSync = true;
        link.manualAfter = deadline;
        this.log(link,'同步最新画面','通道建立后立即请求完整画面',false,true);
        return;
      }
      if (link?.channel?.readyState !== 'open' || link.reset || link.awaitingBase) {
        this.log(link,'同步最新画面','重建画面通道并等待新基准',false,true);
        this.start();
        if (this.link) this.link.manualAfter = deadline;
        return;
      }
      link.manualAfter = deadline;
    }
    if (link.channel.readyState !== 'open') return this.lost(link,'画面通道已关闭');
    const strict = link.options?.sync_protocol === 1;
    if (!strict && link.reset) return;
    if (link.syncRetry) return;
    this.pauseInput(link);
    if (this.link!==link) return;
    if (!strict) return link.channel.send('reset');
    this.log(link,manual?'同步最新画面':'请求全帧恢复','等待桌面重新采集',false,true);
    // A failed replacement frame needs another attempt even during recovery.
    // Ignore old fragments and completions immediately, also during cooldown.
    link.syncId = crypto.randomUUID();
    link.expectedEpoch = null;
    link.queue = Promise.resolve();
    const request = () => {
      link.syncRetry = null;
      if (this.link!==link || link.channel.readyState!=='open') return;
      link.nextSync = performance.now() + syncInterval;
      try { link.channel.send('reset:' + link.syncId); }
      catch { this.lost(link,'同步请求发送失败'); }
    };
    const delay = link.nextSync - performance.now();
    if (delay>0) link.syncRetry = setTimeout(request,delay);
    else request();
  }

  receive(link, chunk) {
    if (this.link !== link) return;
    link.bytes += chunk.length;
    link.totalBytes += chunk.length;
    try {
      if (chunk[0] === 0) {
        const status = JSON.parse(new TextDecoder().decode(chunk.subarray(1)));
        const now = performance.now(), sent = Number(status.pong);
        if (status.session_id !== link.id || !(now >= sent && now - sent < 1600)) return;
        const strict = link.options?.sync_protocol === 1;
        if (strict) {
          if (status.sync_id !== link.syncId || sent < link.probed ||
              !Number.isFinite(status.server_ms) || status.server_ms < link.lastStatus) return;
          link.lastStatus = status.server_ms;
          if (status.syncing && link.frame && !link.reset && status.epoch !== link.frame.epoch) {
            // The server itself restarted capture (e.g. layout or ACK timeout).
            this.pauseInput(link,false);
          }
          if (link.reset) link.expectedEpoch = status.epoch;
        }
        link.rtt = Math.max(0,now - sent - (link.compat==='http' ? status.wait_ms || 0 : 0));
        if (Number.isFinite(status.server_ms) && (!Number.isFinite(link.clockOffset) ||
          link.rtt <= link.bestRtt || now - link.calibrated > 30000)) {
          link.bestRtt = link.rtt;
          link.calibrated = now;
          link.clockOffset = now - link.rtt/2 - status.server_ms;
        }
        link.metrics = status.metrics;
        if (status.metrics?.pending && !status.metrics.repairing) link.waitingSince ??= now;
        else link.waitingSince = null;
        if (!strict || (!link.reset && status.epoch === link.frame?.epoch)) {
          if (!strict || (!status.syncing && status.ack && (status.ack===link.awaitingBase ||
              status.ack===link.frame?.frame_id))) {
            link.confirmedFrame = status.ack;
            if (link.awaitingBase && status.healthy) {
              link.awaitingBase = null;
              this.log(link,'全帧绘制确认','ACK 已生效 · 已建立新基准');
              this.readTrace(link,true);
            }
          }
        }
        if (!link.probed) this.log(link,'收到通道探测响应','RTT '+Math.round(link.rtt)+' ms');
        link.probed = sent;
        if (status.healthy && status.sample > link.sample) {
          link.sample = status.sample;
          link.sampled = sent;
        }
        link.ready = !!status.healthy && (!strict || (!status.syncing && status.epoch===link.frame?.epoch));
        if (link.ready && status.frame_id?.startsWith(link.id + '.')) {
          link.announcedVersion = Number(status.frame_id.split('.')[1]);
          if (link.announcedVersion > (link.paintedVersion || 0) && !link.reset) {
            link.behindSince ??= now;
            if (now - link.behindSince > 1600 && !link.parts && !link.pending) this.reset(link);
          }
        }
        if (strict && link.ready && !link.wasHealthy) this.reportState(link,now);
        return;
      }
      if (!chunk.length || chunk[0] < 4 || chunk[0] > 7) throw Error();
      link.lastChunkAt = performance.now();
      if (!link.firstChunk) {
        link.firstChunk = true;
        this.log(link,'收到首个图像分片',chunk.length+' B',false,true);
      }
      if (chunk[0] & 1) {
        link.parts = [];
        link.size = 0;
      }
      if (!link.parts && link.reset) return;
      link.parts.push(chunk.subarray(1));
      link.size += chunk.length - 1;
      const maxBytes = link.options?.profile ? 1024 * 1024 : 96 * 1024 * 1024;
      if (link.size > maxBytes) throw Error();
      if (!(chunk[0] & 2)) return;
      const parts = link.parts, size = link.size;
      link.parts = null;
      if (link.pending >= 4 || (link.queued || 0) + size > maxBytes) {
        return this.lost(link,'画面解码积压');
      }
      link.queued = (link.queued || 0) + size;
      link.pending++;
      const generation = link.decodeGeneration;
      link.queue = link.queue.then(async () => {
        if (this.link !== link || generation !== link.decodeGeneration) return;
        const packet = new Uint8Array(size);
        let pos = 0;
        for (const part of parts) {
          packet.set(part, pos);
          pos += part.length;
        }
        let timer;
        try {
          link.pipeline = '接收校验';
          await Promise.race([this.paint(link,packet),new Promise(resolve => {
            timer = setTimeout(() => {
              if (this.link===link && generation===link.decodeGeneration) this.lost(link,'画面解码未推进');
              resolve();
            },4500);
          })]);
        } finally {
          clearTimeout(timer);
        }
      }).catch(error => {
        if (generation===link.decodeGeneration) this.decodeFailed(link,error);
      }).finally(() => {
        if (generation !== link.decodeGeneration) return;
        link.pending--;
        link.queued -= size;
      });
    } catch {
      this.log(link,chunk[0]===0 ? '健康响应校验失败' : '画面分片接收失败','',true,true);
      this.reset(link);
    }
  }

  async paint(link, bytes) {
    const generation = link.decodeGeneration;
    const length = new DataView(bytes.buffer,bytes.byteOffset,bytes.length).getUint32(0);
    if (length > 65536 || length + 4 > bytes.length) throw Error();
    const header = JSON.parse(new TextDecoder().decode(bytes.subarray(4, 4 + length)));
    const strict = link.options?.sync_protocol === 1;
    if (strict && typeof header.sync_id !== 'string') throw Error();
    if (strict && header.sync_id!==link.syncId) return;
    const {session_id, frame_id, base_frame_id, kind, screen, regions, pointer} = header;
    const {width, height} = screen;
    const version = Number(frame_id?.split('.')[1]);
    const full = base_frame_id === null;
    if (link.reset && !full) return;
    if (strict && (typeof header.epoch!=='string' || !header.epoch ||
        typeof header.mapping_id!=='string' || !header.mapping_id ||
        (full && header.epoch===link.frame?.epoch) ||
        (full && link.expectedEpoch && header.epoch!==link.expectedEpoch) ||
        (!full && header.epoch!==link.frame?.epoch) ||
        header.crc32!==payloadCRC(bytes,length+4))) throw Error();
    const {encoding} = header;
    const adaptive = !!link.options?.profile;
    if (session_id !== link.id || !['png','webp','h264'].includes(encoding) ||
        !['frame','pointer'].includes(kind) ||
        (adaptive && header.version !== version) ||
        (encoding === 'h264' && kind==='frame' && regions?.length !== 1) ||
        ![screen.x, screen.y, width, height].every(Number.isSafeInteger) ||
        width <= 0 || height <= 0 || width * height > 67108864 || !Array.isArray(regions) ||
        regions.length > 256 || typeof frame_id !== 'string' || frame_id !== link.id + '.' + version ||
        !Number.isSafeInteger(version) || version <= 0 ||
        (kind === 'frame' && version <= (link.paintedVersion || 0)) ||
        (full && (regions.length !== 1 || regions[0].slice(0,4).join() !== [0,0,width,height].join())) ||
        (!full && (!link.frame || base_frame_id !== link.frame.frame_id ||
         this.canvas.width !== width || this.canvas.height !== height ||
         screen.x !== link.frame.screen.x || screen.y !== link.frame.screen.y)) ||
        (kind === 'pointer' && (frame_id !== base_frame_id || regions.length))) throw Error();
    if (full) this.log(link,'全帧接收完成',bytes.length+' B · '+encoding.toUpperCase());
    let offset = length + 4, image_bytes = 0;
    const decode = async (n,format='png') => {
      if (!Number.isSafeInteger(n) || n < 1 || offset + n > bytes.length) throw Error();
      link.pipeline = '解码';
      const data = bytes.subarray(offset, offset + n);
      offset += n;
      try {
        if (format === 'h264') return await decodeKeyPicture(data,header.codec || AVC_BASELINE,version);
        return await createImageBitmap(new Blob([data], {type:'image/'+format}));
      } catch (error) {
        if (adaptive && format !== 'png') throw new ScreenCodecError(format);
        throw error;
      }
    };
    const images = [];
    let shape;
    try {
      for (const [x,y,w,h,n,ew=w,eh=h] of regions) {
        if (![x,y,w,h,ew,eh].every(Number.isSafeInteger) || x < 0 || y < 0 || w <= 0 || h <= 0 ||
            x+w > width || y+h > height || ew < 1 || eh < 1 || ew*eh > 67108864) throw Error();
        const bitmap = await decode(n,encoding);
        images.push({x,y,w,h,bitmap});
        if (generation !== link.decodeGeneration || this.link !== link) return;
        if (ew !== (bitmap.displayWidth ?? bitmap.width) || eh !== (bitmap.displayHeight ?? bitmap.height)) {
          if (encoding === 'h264') throw new ScreenCodecError(encoding);
          throw Error();
        }
        image_bytes += n;
      }
      if (pointer?.size) shape = await decode(pointer.size);
      if (generation !== link.decodeGeneration || this.link !== link) return;
      if (link.reset && (!full || (link.expectedEpoch && header.epoch!==link.expectedEpoch))) return;
      if (offset !== bytes.length) throw Error();
      if (full) this.log(link,'全帧解码完成',encoding.toUpperCase());
      link.pipeline = '绘制';
      if (full && (!link.frame || this.canvas.width !== width || this.canvas.height !== height)) {
        this.canvas.width = this.pointer.width = width;
        this.canvas.height = this.pointer.height = height;
      }
      const ctx = this.canvas.getContext('2d', {alpha:false});
      if (!ctx || ctx.isContextLost?.()) throw Error();
      for (const {x,y,w,h,bitmap} of images) ctx.drawImage(bitmap,x,y,w,h);
      if (ctx.isContextLost?.()) throw Error();
      if (pointer || full) {
        const ctx = this.pointer.getContext('2d');
        ctx.clearRect(0,0,width,height);
        if (shape) {
          link.shape?.close();
          link.shape = shape;
          shape = null;
        }
        if (pointer?.visible && link.shape) {
          ctx.drawImage(link.shape, pointer.x - pointer.hot_x, pointer.y - pointer.hot_y);
        }
      }
      if (kind === 'frame') {
        if (full) {
          link.reset = false;
          if (strict) {
            link.expectedEpoch = null;
            link.resetAt = performance.now();
            link.awaitingBase = frame_id;
            link.confirmedFrame = null;
            link.ready = false;
          }
        }
        if (link.frame && (link.frame.epoch !== header.epoch || link.frame.mapping_id !== header.mapping_id)) {
          link.confirmedFrame = null;
        }
        if (full) {
          this.log(link,link.frame ? '全帧已绘制' : '首帧已绘制',width+' × '+height+' · '+image_bytes+' B',false,true);
        }
        link.paintedVersion = version;
        link.behindSince = null;
        link.waitingSince = null;
        link.frameAt = performance.now();
        link.ageAtPaint = Number.isFinite(header.age_ms) ? header.age_ms + (link.rtt || 0)/2 : null;
        if (image_bytes) {
          link.frames++;
          link.painted = link.frameAt;
        }
        link.frame = {...header, width, height, region:{...screen}, image_bytes, mode:'raw',
          tree:{status:'unavailable', nodes:[], window:'', content:{}}};
        link.frame.display_age_ms = this.frameAge(link,link.frameAt);
        const ack = adaptive ? [session_id,header.version,frame_id].join(':') : frame_id;
        this.onFrame(link.frame);
        if (this.link!==link || generation!==link.decodeGeneration) return;
        link.pipeline = 'ACK 发送';
        link.channel.send('ack:' + ack);
        if (strict && full) {
          this.log(link,link.compat === 'http' ? '全帧 ACK 已排队' : '全帧 ACK 已发送','等待服务端确认');
          this.reportState(link);
          if (link.compat!=='http') link.channel.send('ping:'+Math.floor(performance.now()));
        }
      }
    } finally {
      shape?.close();
      for (const item of images) item.bitmap.close();
    }
  }
}
