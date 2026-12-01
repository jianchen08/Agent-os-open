// WS 直发 user_input 种子脚本（功能验证 9cf5d7784776 · 数据面重种）
// 用途：内核重启后 /ext/pipeline_todo_track/latest 的内存桶被清空（设计行为——
//       latest 是内存态 pipeline_id → 载荷映射），需重新产出一份待办清单，
//       才能验证「有数据 = 角标显示」。
// 链路（= 修复报告 §4.2 的已验证配方）：登录 → REST 建会话（顺带建新管道，
//       取回 thread_id + active_pipeline_id）→ WS 连接（?token=）→ user_input
//       帧（显式 model_id=glm-5.2，绕开 MiniMax 车道 429 配额耗尽）→ 管道
//       LLM 回 checkbox 行 → todo.extract 落 latest → 轮询至数据出现。
// 注意：必须用「新会话 + 新管道」——对已完成的旧 pipeline_id 直发 user_input
//       不会重新触发 todo.extract（实测轮询 240s 仍 {"todo": null}）。
import { createRequire } from 'node:module';
import { readFileSync, writeFileSync } from 'node:fs';

const require2 = createRequire(new URL('./node_modules/', import.meta.url));
const WebSocket = require2('ws');

const KERNEL = process.env.KERNEL ?? 'http://127.0.0.1:9100';
const TITLE = process.argv[2] ?? 'todo-e2e-seed-1';

const envText = readFileSync('/home/jc/krun/user_root/.env', 'utf-8');
const pass = envText.match(/^AGENTOS_ADMIN_PASSWORD=(.*)$/m)?.[1]?.trim() ?? '';
if (!pass) { console.error('FAIL: AGENTOS_ADMIN_PASSWORD 未取到'); process.exit(2); }

const login = await fetch(`${KERNEL}/api/v1/auth/login`, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ username: 'admin', password: pass }),
});
if (!login.ok) { console.error('login fail', login.status); process.exit(3); }
const token = (await login.json()).access_token;
console.log('token_len', token.length);

const resp = await fetch(`${KERNEL}/api/v1/sessions`, {
  method: 'POST',
  headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
  body: JSON.stringify({ title: TITLE }),
});
if (!resp.ok) { console.error('session create fail', resp.status, await resp.text()); process.exit(4); }
const sess = await resp.json();
const TID = sess.thread_id ?? sess.id;
const PID = sess.active_pipeline_id ?? sess.pipeline_id ?? '';
console.log('TID', TID, 'PID', PID);

const ws = new WebSocket(`ws://127.0.0.1:9100/ws/chat?token=${token}`);
const events = [];
ws.on('message', (d) => {
  try {
    const m = JSON.parse(d.toString());
    const t = m.type ?? m.event ?? 'unknown';
    events.push(t);
    if (/error|stream_end|finish|user_input_ack/i.test(t)) console.log('<<', t, JSON.stringify(m).slice(0, 200));
  } catch { /* 非 JSON 帧忽略 */ }
});
ws.on('error', (e) => console.log('WS error:', e.message));

await new Promise((res, rej) => {
  ws.once('open', res);
  ws.once('error', rej);
  setTimeout(() => rej(new Error('ws connect timeout')), 15000);
});
console.log('WS open');

const cmid = `cmid-verify-${Date.now()}`;
ws.send(JSON.stringify({
  type: 'user_input',
  thread_id: TID,
  content: '请原样输出一个待办清单，不要任何解释：\n- [ ] 验证待办悬浮按钮显示\n- [ ] 核对右上角位置',
  pipeline_id: PID,
  attachments: [],
  thinking_strength: '',
  model_id: 'glm-5.2',
  client_message_id: cmid,
}));
console.log('>> user_input sent', cmid);

let todo = null;
const t0 = Date.now();
for (let i = 0; i < 60; i++) {
  await new Promise((r) => setTimeout(r, 4000));
  try {
    const r = await fetch(
      `${KERNEL}/ext/pipeline_todo_track/latest?pipeline_id=${encodeURIComponent(PID)}`,
      { headers: { Authorization: `Bearer ${token}` } },
    );
    const j = await r.json();
    if (j?.todo && Array.isArray(j.todo.items) && j.todo.items.length > 0) { todo = j.todo; break; }
  } catch { /* 轮询失败继续 */ }
  if (i % 5 === 4) console.log(`poll#${i} events=${events.length}`);
}
ws.close();
const result = {
  thread_id: TID, pipeline_id: PID, title: TITLE,
  todoLanded: !!todo, todo, waitedSec: Math.round((Date.now() - t0) / 1000),
  eventsTail: events.slice(-20),
};
writeFileSync('tmp/verify_9cf5/ws_seed_result.json', JSON.stringify(result, null, 2));
console.log('todoLanded=', result.todoLanded, 'waitedSec=', result.waitedSec);
if (todo) console.log('items:', todo.items.map((i) => `${i.done ? 'x' : ' '} ${i.text}`).join(' | '));
process.exit(result.todoLanded ? 0 : 1);
