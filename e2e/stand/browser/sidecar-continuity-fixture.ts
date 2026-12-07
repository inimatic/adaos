// Transport-level browser fixture. The Angular channel selection policy has
// its own tests; this fixture proves actual wire/session identity.
import * as Y from 'yjs';
import { WebsocketProvider } from 'y-websocket';

const w = window as any;
w.doc = new Y.Doc();
w.messages = [];
w.control = null;
w.rtcGeneration = 0;
w.setValue = (key: string, value: unknown) => w.doc.getMap('data').set(key, value);
w.value = (key: string) => w.doc.getMap('data').get(key);
w.startSync = () => {
  const provider = w.provider = new WebsocketProvider(
    location.origin.replace('http:', 'ws:') + '/root/yws', 'canary', w.doc,
    { disableBc: true, maxBackoffTime: 1000 },
  );
  provider.on('sync', (value: boolean) => w.messages.push({ carrier: 'yws', synced: value }));
};
w.startRoot = async () => {
  const socket = w.root = new WebSocket(location.origin.replace('http:', 'ws:') + '/root/ws');
  socket.onmessage = event => w.messages.push({ carrier: 'root', ...JSON.parse(event.data) });
  await new Promise<void>((resolve, reject) => {
    socket.onopen = () => resolve();
    socket.onerror = () => reject(new Error('root socket unavailable'));
  });
};
w.startRtc = async () => {
  const pc = w.pc = new RTCPeerConnection({ iceServers: [] });
  const dc = w.dc = pc.createDataChannel('events', { ordered: true });
  pc.createDataChannel('yjs', { ordered: true });
  dc.onmessage = event => w.messages.push({ carrier: 'rtc', ...JSON.parse(event.data) });
  await pc.setLocalDescription(await pc.createOffer());
  if (pc.iceGatheringState !== 'complete') {
    await new Promise<void>(resolve => {
      pc.addEventListener('icegatheringstatechange', () => {
        if (pc.iceGatheringState === 'complete') resolve();
      });
    });
  }
  const response = await fetch('/fixture/offer', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...pc.localDescription.toJSON(), generation: ++w.rtcGeneration }),
  });
  if (!response.ok) throw new Error('fixture signaling failed: ' + response.status);
  const answer = w.answer = await response.json();
  await pc.setRemoteDescription({ type: answer.type, sdp: answer.sdp });
};
w.command = (carrier: 'root' | 'rtc', id: string, kind = 'fixture.command') => {
  const data = JSON.stringify({ ch: 'events', t: 'cmd', id, kind, payload: {} });
  if (carrier === 'rtc') w.dc.send(data);
  else w.root.send(data);
};
w.ack = (id: string, ok = true) => w.messages.some((message: any) =>
  message.t === 'ack' && message.id === id && message.ok === ok);
w.eventsReady = () => {
  const current = w.messages.filter((m: any) =>
    m.carrier === 'rtc' && m.ch === 'transport' && m.peer_epoch === w.answer?.peer_epoch &&
    m.generation_id === 'browser-generation-' + w.rtcGeneration);
  return current.at(-1)?.events_ready === true;
};
