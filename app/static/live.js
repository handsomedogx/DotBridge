'use strict';

// A single ordered channel. The browser acknowledges a version only after all its
// regions decode and paint. No desktop input is carried or retried here.
class LiveScreen {
  constructor(canvas, pointer, callbacks) {
    Object.assign(this, callbacks, {canvas, pointer});
  }

  start() {
    this.stop();
    this.relayRetryAt = 0;
    this.connect();
  }

  stop() {
    clearTimeout(this.retry);
    const link = this.link;
    this.link = null;
    if (!link) return;
    clearInterval(link.timer);
    link.pc?.close();
    link.shape?.close();
  }

  lost(link) {
    if (link !== this.link) return;
    const fallback = link.turnEnabled && !link.relayOnly && Date.now() >= this.relayRetryAt &&
      (!link.turnExpiresAt || Date.now() < link.turnExpiresAt * 1000);
    this.stop();
    this.onState({state:'offline', healthy:false, route:'—'});
    const delay = link.forced && this.relayRetryAt > Date.now() ? this.relayRetryAt - Date.now() : 1200;
    this.retry = setTimeout(() => this.connect(fallback), fallback ? 100 : delay);
  }

  async connect(fallback = false) {
    const link = this.link = {opened:performance.now(), bytes:0, totalBytes:0, frames:0, painted:0,
      queue:Promise.resolve(), pending:0, last:performance.now(), route:'—',
      probed:0, sampled:0, sample:-1, ready:false};
    this.onState({state:'connecting', route:link.route, healthy:false});
    link.timer = setInterval(() => this.tick(link), 250);
    try {
      const config = await this.api('live/config', {});
      if (this.link !== link) return;
      const turns = config.iceServers.filter(server => /^turns?:/.test(server.urls));
      link.turnExpiresAt = config.turnExpiresAt;
      link.turnEnabled = turns.length > 0;
      link.forced = config.iceTransportPolicy === 'relay';
      link.relayOnly = link.forced || (fallback && link.turnEnabled);
      if (link.relayOnly && !link.turnEnabled) return this.lost(link);
      // A loopback workbench can skip public address discovery entirely.
      // Remote direct attempts gather STUN candidates. Only allocate TURN on failure.
      const route = link.relayOnly ? 'relay' : location.hostname === '127.0.0.1' ? 'host' : 'direct';
      const stun = config.iceServers.filter(server => server.urls.startsWith('stun:'));
      const pc = link.pc = new RTCPeerConnection({
        iceServers:link.relayOnly ? turns : route === 'host' ? [] : stun,
        iceTransportPolicy:link.relayOnly ? 'relay' : 'all'
      });
      const channel = link.channel = pc.createDataChannel('desktop-v6', {ordered:true});
      pc.onicecandidateerror = e => {
        // Avoid hammering a test relay after allocation quota or capacity errors.
        if (link === this.link && [486,508].includes(e.errorCode)) this.relayRetryAt = Date.now() + 60000;
      };
      channel.binaryType = 'arraybuffer';
      channel.onopen = () => {
        this.route(link);
        this.tick(link);
      };
      channel.onmessage = e => this.receive(link, new Uint8Array(e.data));
      channel.onclose = channel.onerror = () => this.lost(link);
      pc.onconnectionstatechange = () => {
        if (['closed','failed','disconnected'].includes(pc.connectionState)) this.lost(link);
      };
      const gather = new Promise(resolve => {
        pc.onicecandidate = event => { if (!event.candidate) resolve(); };
        setTimeout(resolve, 5000);
      });
      await pc.setLocalDescription(await pc.createOffer());
      await gather;
      if (this.link !== link) return;
      if (link.relayOnly && !pc.localDescription.sdp.includes(' typ relay ')) {
        this.relayRetryAt = Date.now() + 60000;
        return this.lost(link);
      }
      let reply = await this.api('live/offer', {sdp:pc.localDescription.sdp, route});
      if (this.link !== link) return;
      if (link.relayOnly && !reply.sdp.includes(' typ relay ')) {
        this.relayRetryAt = Date.now() + 60000;
        if (link.forced || !stun.length) return this.lost(link);
        // The browser already holds a relay allocation. Keep that same peer
        // restricted to relay, and let the desktop reach it from a STUN address
        // if a second allocation is unavailable. No input is part of an offer.
        reply = await this.api('live/offer', {sdp:pc.localDescription.sdp, route:'direct'});
        if (this.link !== link) return;
      }
      link.id = reply.session_id;
      await pc.setRemoteDescription({type:'answer', sdp:reply.sdp});
      link.answered = performance.now();
    } catch {
      this.lost(link);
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
    } catch {
      Object.assign(link, {route:'—', candidates:null, protocol:null, relayProtocol:null, iceRtt:null});
    }
  }

  healthy(link) {
    const now = performance.now();
    return link?.ready && !link.reset && link.frame &&
      link.channel.readyState === 'open' && link.pc.connectionState === 'connected' &&
      (!link.behindSince || now - link.behindSince < 1600) &&
      now - Math.min(link.probed, link.sampled) < 1600;
  }

  valid(id) {
    const link = this.link;
    return Boolean(this.healthy(link) && link.frame.frame_id === id && link.frame.controllable &&
      link.paintedVersion >= (link.announcedVersion || 0));
  }

  tick(link) {
    if (this.link !== link) return;
    const now = performance.now();
    if (link.channel?.readyState === 'open') {
      link.channel.send('ping:' + Math.floor(now));
      link.firstPing ??= now;
      if (now - (link.probed || link.firstPing) > 4500) return this.lost(link);
      // Probes can still succeed while the browser's decoder has stopped.
      if (link.behindSince && now - link.behindSince > 4500) return this.lost(link);
    } else if ((link.answered && now - link.answered > (link.relayOnly ? 10000 : 6000)) ||
               now - link.opened > 26000) return this.lost(link);
    const elapsed = (now - link.last) / 1000;
    if (elapsed >= 1) {
      link.fps = link.frames / elapsed;
      link.bps = link.bytes / elapsed;
      link.frames = link.bytes = 0;
      link.last = now;
      if (link.probed) this.route(link);
    }
    const healthy = Boolean(this.healthy(link));
    const state = healthy ? (now - link.painted > 1100 && !link.behindSince ? 'static' : 'live') :
      link.frame || (link.firstPing && now - link.firstPing > 2000) ? 'stale' : 'connecting';
    const {fps,bps,rtt,route,totalBytes,candidates,protocol,relayProtocol,iceRtt,turnExpiresAt} = link;
    const turnEnabled = link.turnEnabled && (!turnExpiresAt || Date.now() < turnExpiresAt * 1000);
    this.onState({state, healthy, fps, bps, rtt, route, frame_id:link.frame?.frame_id,
      totalBytes, candidates, protocol, relayProtocol, iceRtt, turnEnabled, turnExpiresAt});
  }

  reset(link) {
    if (this.link !== link) return;
    link.parts = null;
    link.ready = false;
    link.reset = true;
    if (link.channel.readyState === 'open') link.channel.send('reset');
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
        link.rtt = now - sent;
        link.probed = sent;
        if (status.healthy && status.sample > link.sample) {
          link.sample = status.sample;
          link.sampled = sent;
        }
        link.ready = !!status.healthy;
        if (link.ready && status.frame_id?.startsWith(link.id + '.')) {
          link.announcedVersion = Number(status.frame_id.split('.')[1]);
          if (link.announcedVersion > (link.paintedVersion || 0) && !link.reset) {
            link.behindSince ??= now;
            if (now - link.behindSince > 1600 && !link.parts && !link.pending) this.reset(link);
          }
        }
        return;
      }
      if (chunk[0] < 4 || chunk[0] > 7) throw Error();
      if (chunk[0] & 1) {
        link.parts = [];
        link.size = 0;
      }
      if (!link.parts && link.reset) return;
      link.parts.push(chunk.subarray(1));
      link.size += chunk.length - 1;
      if (link.size > 96 * 1024 * 1024) throw Error();
      if (!(chunk[0] & 2)) return;
      const parts = link.parts, size = link.size;
      link.parts = null;
      if (link.pending > 32) return this.lost(link);
      link.pending++;
      link.queue = link.queue.then(async () => {
        if (this.link !== link) return;
        const packet = new Uint8Array(size);
        let pos = 0;
        for (const part of parts) {
          packet.set(part, pos);
          pos += part.length;
        }
        await this.paint(link, packet);
      }).catch(() => this.reset(link)).finally(() => link.pending--);
    } catch {
      this.reset(link);
    }
  }

  async paint(link, bytes) {
    const length = new DataView(bytes.buffer).getUint32(0);
    if (length > 65536 || length + 4 > bytes.length) throw Error();
    const header = JSON.parse(new TextDecoder().decode(bytes.subarray(4, 4 + length)));
    const {session_id, frame_id, base_frame_id, kind, screen, regions, pointer} = header;
    const {width, height} = screen;
    const version = Number(frame_id?.split('.')[1]);
    const full = base_frame_id === null;
    if (link.reset && !full) return;
    if (session_id !== link.id || header.encoding !== 'png' || !['frame','pointer'].includes(kind) ||
        ![screen.x, screen.y, width, height].every(Number.isSafeInteger) ||
        width <= 0 || height <= 0 || width * height > 67108864 || !Array.isArray(regions) ||
        regions.length > 256 || typeof frame_id !== 'string' || frame_id !== link.id + '.' + version ||
        !Number.isSafeInteger(version) || (kind === 'frame' && version <= (link.paintedVersion || 0)) ||
        (full && (regions.length !== 1 || regions[0].slice(0,4).join() !== [0,0,width,height].join())) ||
        (!full && (!link.frame || base_frame_id !== link.frame.frame_id ||
         this.canvas.width !== width || this.canvas.height !== height ||
         screen.x !== link.frame.screen.x || screen.y !== link.frame.screen.y)) ||
        (kind === 'pointer' && (frame_id !== base_frame_id || regions.length))) throw Error();
    let offset = length + 4, image_bytes = 0;
    const decode = n => {
      if (!Number.isSafeInteger(n) || n < 1 || offset + n > bytes.length) throw Error();
      const data = bytes.subarray(offset, offset + n);
      offset += n;
      return createImageBitmap(new Blob([data], {type:'image/png'}));
    };
    const images = [];
    let shape;
    try {
      for (const [x,y,w,h,n] of regions) {
        if (![x,y,w,h].every(Number.isSafeInteger) || x < 0 || y < 0 || w <= 0 || h <= 0 ||
            x+w > width || y+h > height) throw Error();
        const bitmap = await decode(n);
        images.push({x,y,bitmap});
        if (w !== bitmap.width || h !== bitmap.height) throw Error();
        image_bytes += n;
      }
      if (pointer?.size) shape = await decode(pointer.size);
      if (offset !== bytes.length || this.link !== link) throw Error();
      if (full) {
        this.canvas.width = this.pointer.width = width;
        this.canvas.height = this.pointer.height = height;
        link.reset = false;
      }
      const ctx = this.canvas.getContext('2d', {alpha:false});
      for (const {x,y,bitmap} of images) ctx.drawImage(bitmap,x,y);
      if (pointer) {
        const ctx = this.pointer.getContext('2d');
        ctx.clearRect(0,0,width,height);
        if (shape) {
          link.shape?.close();
          link.shape = shape;
          shape = null;
        }
        if (pointer.visible && link.shape) {
          ctx.drawImage(link.shape, pointer.x - pointer.hot_x, pointer.y - pointer.hot_y);
        }
      }
      if (kind === 'frame') {
        link.paintedVersion = version;
        link.behindSince = null;
        if (image_bytes) {
          link.frames++;
          link.painted = performance.now();
        }
        link.frame = {...header, width, height, region:{...screen}, image_bytes, mode:'raw',
          tree:{status:'unavailable', nodes:[], window:'', content:{}}};
        link.channel.send('ack:' + frame_id);
        this.onFrame(link.frame);
      }
    } finally {
      shape?.close();
      for (const item of images) item.bitmap.close();
    }
  }
}
