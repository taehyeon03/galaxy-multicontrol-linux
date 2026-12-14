// Tablet side of the extended display: H.264 over WebSocket -> WebCodecs -> canvas,
// touches and pen -> back to the laptop. Served by display.py at http://localhost:PORT
// (adb reverse), which is a secure context, so WebCodecs and Wake Lock work.
'use strict';

const canvas = document.getElementById('screen');
const ctx = canvas.getContext('2d', {alpha: false, desynchronized: true});
const cover = document.getElementById('cover');
const statusEl = document.getElementById('status');

let ws = null;
let decoder = null;
let needKey = false;
let size = {w: 1280, h: 800};
// decoder: hardware decoders on Android hold one frame back; the server picks
let decoderPref = new URLSearchParams(location.search).get('dec') || 'prefer-software';
let wakeLock = null;
let connected = false;

// delay measurement (reported to the laptop log; on screen with ?stats)
let clockOffset = null;      // server ms - page ms
let bestRtt = Infinity;
const pending = new Map();   // decoder timestamp -> decode() time
const st = {frames: 0, net: [], dec: [], rtt: 0};
let overlay = null;
function showOverlay(on) {
  if (on && !overlay) {
    overlay = document.body.appendChild(Object.assign(document.createElement('div'), {
      style: 'position:fixed;left:8px;top:8px;padding:4px 8px;background:#000a;color:#0f0;' +
             'font:14px monospace;z-index:9;pointer-events:none;white-space:pre'}));
  } else if (!on && overlay) {
    overlay.remove();
    overlay = null;
  }
}
showOverlay(new URLSearchParams(location.search).has('stats'));
let everFull = false;        // the laptop taps the page into full screen only the first time
let ended = false;           // the laptop turned the extended display off
const median = a => a.length ? [...a].sort((x, y) => x - y)[a.length >> 1] : 0;

function setStatus(text) { statusEl.textContent = text; }

// ---------------------------------------------------------------- video
function codecFromSps(data) {
  // Annex B: find NAL type 7 (SPS); next 3 bytes are profile, constraints, level
  for (let i = 0; i + 7 < data.length; i++) {
    if (data[i] === 0 && data[i + 1] === 0 && data[i + 2] === 1 && (data[i + 3] & 0x1f) === 7) {
      const hex = b => b.toString(16).padStart(2, '0');
      return 'avc1.' + hex(data[i + 4]) + hex(data[i + 5]) + hex(data[i + 6]);
    }
  }
  return null;
}

function resetDecoder() {
  if (decoder && decoder.state !== 'closed') {
    try { decoder.close(); } catch (e) { /* already closed */ }
  }
  decoder = null;
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({t: 'key'}));
}

function makeDecoder(codec) {
  const d = new VideoDecoder({
    output: frame => {
      if (canvas.width !== frame.displayWidth || canvas.height !== frame.displayHeight) {
        canvas.width = frame.displayWidth;
        canvas.height = frame.displayHeight;
      }
      ctx.drawImage(frame, 0, 0);
      const t0 = pending.get(frame.timestamp);
      if (t0 !== undefined) {
        st.dec.push(performance.now() - t0);
        pending.delete(frame.timestamp);
      }
      st.frames++;
      frame.close();
    },
    error: e => { console.warn('decoder', e); resetDecoder(); },
  });
  d.configure({codec, optimizeForLatency: true, hardwareAcceleration: decoderPref});
  return d;
}

function onVideo(buf) {
  const data = new Uint8Array(buf);
  const key = data[1] === 1;
  const ts = Number(new DataView(buf).getBigUint64(2));
  const payload = data.subarray(10);
  if (!decoder) {
    if (!key) return;
    const codec = codecFromSps(payload);
    if (!codec) return;
    decoder = makeDecoder(codec);
  }
  if (needKey && !key) return;
  if (decoder.decodeQueueSize > 8 && !key) {
    // falling behind: a skipped frame breaks every later one that refers to it,
    // so skip up to a fresh keyframe instead of showing a damaged picture
    needKey = true;
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({t: 'key'}));
    return;
  }
  if (key) needKey = false;
  const now = performance.now();
  if (clockOffset !== null) st.net.push(now + clockOffset - ts / 1000);
  pending.set(ts, now);
  if (pending.size > 120) pending.delete(pending.keys().next().value);
  try {
    decoder.decode(new EncodedVideoChunk({type: key ? 'key' : 'delta', timestamp: ts, data: payload}));
  } catch (e) {
    console.warn('decode', e);
    resetDecoder();
  }
}

// ---------------------------------------------------------------- connection
function connect() {
  ws = new WebSocket(`ws://${location.host}/ws`);
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => {
    connected = true;
    ended = false;
    setStatus('연결됨');
    reportState();
    reportCaps();
  };
  ws.onmessage = e => {
    if (typeof e.data === 'string') {
      const m = JSON.parse(e.data);
      if (m.t === 'pong') {
        const now = performance.now(), rtt = now - m.c;
        st.rtt = rtt;
        if (rtt <= bestRtt * 1.5 || clockOffset === null) {   // keep the tightest samples
          bestRtt = Math.min(bestRtt, rtt);
          clockOffset = m.s - (m.c + rtt / 2);
        }
        return;
      }
      if (m.t === 'hello') {
        if (window.pageVersion && m.v && m.v !== window.pageVersion) {   // laptop side updated
          location.reload();
          return;
        }
        window.pageVersion = m.v;
        if (m.dec && !new URLSearchParams(location.search).get('dec')) decoderPref = m.dec;
        showOverlay(m.stats || new URLSearchParams(location.search).has('stats'));
        size = {w: m.w, h: m.h};
        canvas.width = m.w;
        canvas.height = m.h;
      } else if (m.t === 'bye') {          // extended display turned off on the laptop
        ended = true;
        everFull = false;                  // next time: full screen again by itself
        if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
      } else if (m.t === 'rearm') {        // "open on tablet" in the settings app
        everFull = false;
        reportState();
      }
      return;
    }
    if (new Uint8Array(e.data, 0, 1)[0] === 1) onVideo(e.data);
  };
  ws.onclose = () => {
    connected = false;
    resetDecoder();
    setStatus(ended ? '노트북에서 확장 화면을 껐어요. 다시 켜면 이어서 보여요'
                    : '노트북 연결 대기 중…');
    if (!document.fullscreenElement || ended) cover.classList.remove('hidden');
    setTimeout(connect, ended || document.hidden ? 3000 : 1000);
  };
}

if (!('VideoDecoder' in window)) {
  setStatus('이 브라우저는 WebCodecs를 지원하지 않음 (Chrome 또는 삼성 인터넷 최신 버전 필요)');
} else {
  connect();
}

// which decoders this browser has (logged on the laptop, for tuning)
async function reportCaps() {
  const out = {t: 'stats', ua: navigator.userAgent.replace(/.*\) /, '').slice(0, 80)};
  const tries = {h264_hw: ['avc1.640033', 'prefer-hardware'], h264_sw: ['avc1.640033', 'prefer-software'],
                 vp8_sw: ['vp8', 'prefer-software'], vp9_hw: ['vp09.00.51.08', 'prefer-hardware'],
                 vp9_sw: ['vp09.00.51.08', 'prefer-software'], av1_hw: ['av01.0.13M.08', 'prefer-hardware']};
  for (const [k, [codec, hw]] of Object.entries(tries)) {
    try {
      const r = await VideoDecoder.isConfigSupported({codec, codedWidth: 2560, codedHeight: 1600,
                                                      hardwareAcceleration: hw});
      out[k] = r.supported ? 1 : 0;
    } catch (e) { out[k] = 'err'; }
  }
  if (connected) ws.send(JSON.stringify(out));
}

setInterval(() => {
  if (connected) ws.send(JSON.stringify({t: 'ping', c: performance.now()}));
}, 1000);
setInterval(() => {
  const r = {fps: (st.frames / 3).toFixed(0), net: median(st.net).toFixed(1),
             net_max: Math.max(0, ...st.net).toFixed(1), dec: median(st.dec).toFixed(1),
             dec_max: Math.max(0, ...st.dec).toFixed(1), rtt: st.rtt.toFixed(1),
             queue: decoder ? decoder.decodeQueueSize : -1, dec_mode: decoderPref,
             size: canvas.width + 'x' + canvas.height};
  if (connected && st.frames) ws.send(JSON.stringify({t: 'stats', ...r}));
  if (overlay) overlay.textContent = Object.entries(r).map(([k, v]) => k + ' ' + v).join('\n');
  st.frames = 0; st.net = []; st.dec = [];
}, 3000);

// page state for the laptop: it taps the page into full screen once, when the page
// is in front and not full screen yet (a full-screen request needs a real tap)
function reportState() {
  if (!connected) return;
  ws.send(JSON.stringify({t: 'state', visible: document.visibilityState === 'visible',
                          focused: document.hasFocus(), full: !!document.fullscreenElement,
                          everFull}));
}
setInterval(reportState, 2000);
window.addEventListener('focus', reportState);
window.addEventListener('blur', reportState);

// ---------------------------------------------------------------- full screen + keep awake
async function keepAwake() {
  try {
    if ('wakeLock' in navigator && !wakeLock) {
      wakeLock = await navigator.wakeLock.request('screen');
      wakeLock.addEventListener('release', () => { wakeLock = null; });
    }
  } catch (e) { /* not allowed right now */ }
}

// the whole cover is the button (the laptop's automatic tap lands anywhere on it)
cover.addEventListener('click', async () => {
  try { await document.documentElement.requestFullscreen({navigationUI: 'hide'}); } catch (e) { /* ok */ }
  try { await screen.orientation.lock('landscape'); } catch (e) { /* ok */ }
  keepAwake();
  cover.classList.add('hidden');
});
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') keepAwake();
  else resetDecoder();
  reportState();
});
document.addEventListener('fullscreenchange', () => {
  if (document.fullscreenElement) everFull = true;
  else cover.classList.remove('hidden');
  reportState();
});
keepAwake();

// ---------------------------------------------------------------- input
function toStream(e) {
  // canvas is object-fit: contain -> find the drawn rectangle
  const r = canvas.getBoundingClientRect();
  const scale = Math.min(r.width / canvas.width, r.height / canvas.height);
  const w = canvas.width * scale, h = canvas.height * scale;
  const left = r.left + (r.width - w) / 2, top = r.top + (r.height - h) / 2;
  return {x: (e.clientX - left) / w, y: (e.clientY - top) / h};
}

function send(t, e) {
  if (!connected) return;
  const p = toStream(e);
  ws.send(JSON.stringify({t, kind: e.pointerType, id: e.pointerId, x: p.x, y: p.y, button: e.button}));
}

canvas.addEventListener('pointerdown', e => {
  canvas.setPointerCapture(e.pointerId);
  send('down', e);
  e.preventDefault();
});
canvas.addEventListener('pointermove', e => {
  // coalesced events keep pen strokes smooth
  const list = e.getCoalescedEvents ? e.getCoalescedEvents() : [e];
  for (const ev of (list.length ? list : [e])) send('move', ev);
  e.preventDefault();
});
canvas.addEventListener('pointerup', e => { send('up', e); e.preventDefault(); });
canvas.addEventListener('pointercancel', e => send('cancel', e));
canvas.addEventListener('contextmenu', e => e.preventDefault());
