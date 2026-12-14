// Tablet side of the extended display: H.264 over WebSocket -> WebCodecs -> canvas,
// touches and pen -> back to the laptop. Served by display.py at http://localhost:PORT
// (adb reverse), which is a secure context, so WebCodecs and Wake Lock work.
'use strict';

const canvas = document.getElementById('screen');
const ctx = canvas.getContext('2d', {alpha: false, desynchronized: true});
const cover = document.getElementById('cover');
const statusEl = document.getElementById('status');
const go = document.getElementById('go');

let ws = null;
let decoder = null;
let size = {w: 1280, h: 800};
let wakeLock = null;
let connected = false;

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
      frame.close();
    },
    error: e => { console.warn('decoder', e); resetDecoder(); },
  });
  d.configure({codec, optimizeForLatency: true, hardwareAcceleration: 'prefer-hardware'});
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
  if (decoder.decodeQueueSize > 8 && !key) return;   // falling behind: wait for a keyframe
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
  ws.onopen = () => { connected = true; setStatus('연결됨'); };
  ws.onmessage = e => {
    if (typeof e.data === 'string') {
      const m = JSON.parse(e.data);
      if (m.t === 'hello') {
        size = {w: m.w, h: m.h};
        canvas.width = m.w;
        canvas.height = m.h;
      }
      return;
    }
    if (new Uint8Array(e.data, 0, 1)[0] === 1) onVideo(e.data);
  };
  ws.onclose = () => {
    connected = false;
    resetDecoder();
    setStatus('노트북 연결 대기 중…');
    if (!document.fullscreenElement) cover.classList.remove('hidden');
    setTimeout(connect, 1000);
  };
}

if (!('VideoDecoder' in window)) {
  setStatus('이 브라우저는 WebCodecs를 지원하지 않음 (Chrome 또는 삼성 인터넷 최신 버전 필요)');
} else {
  connect();
}

// ---------------------------------------------------------------- full screen + keep awake
async function keepAwake() {
  try {
    if ('wakeLock' in navigator && !wakeLock) {
      wakeLock = await navigator.wakeLock.request('screen');
      wakeLock.addEventListener('release', () => { wakeLock = null; });
    }
  } catch (e) { /* not allowed right now */ }
}

go.addEventListener('click', async () => {
  try { await document.documentElement.requestFullscreen({navigationUI: 'hide'}); } catch (e) { /* ok */ }
  try { await screen.orientation.lock('landscape'); } catch (e) { /* ok */ }
  keepAwake();
  cover.classList.add('hidden');
});
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') keepAwake();
  else resetDecoder();
});
document.addEventListener('fullscreenchange', () => {
  if (!document.fullscreenElement) cover.classList.remove('hidden');
});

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
