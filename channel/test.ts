// Protocol test: fake tgcall service (Bun.serve) + the channel server over stdio, driven by an MCP client.
import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js'
import { mkdtempSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'

const TOKEN = 'testtoken'
const calls: any[] = []
const subs = new Set<ReadableStreamDefaultController>()
const enc = new TextEncoder()
let n = 0
const push = (ev: any) => { n++; const b = enc.encode(`id: ${n}\nevent: ${ev.type}\ndata: ${JSON.stringify({ id: n, ts: 1700000000, ...ev })}\n\n`); subs.forEach(c => c.enqueue(b)) }

const srv = Bun.serve({
  port: 0, hostname: '127.0.0.1',
  async fetch(req) {
    const u = new URL(req.url)
    if (req.headers.get('authorization') !== `Bearer ${TOKEN}`) return Response.json({ ok: false, error: 'unauthorized' }, { status: 401 })
    if (u.pathname === '/events') {
      let ctl: ReadableStreamDefaultController
      const body = new ReadableStream({ start(c) { ctl = c; subs.add(c); c.enqueue(enc.encode(': connected\n\n')) }, cancel() { subs.delete(ctl) } })
      return new Response(body, { headers: { 'Content-Type': 'text/event-stream' } })
    }
    const body = req.method === 'POST' ? await req.json().catch(() => ({})) : null
    calls.push({ m: req.method, p: u.pathname, body })
    if (u.pathname === '/say' && !body.text) return Response.json({ ok: false, error: 'bad' }, { status: 400 })
    return Response.json({ ok: true, path: u.pathname })
  },
})

const dir = mkdtempSync(join(tmpdir(), 'tgcall-'))
writeFileSync(join(dir, 'serve.json'), JSON.stringify({ port: srv.port, token: TOKEN }))

const client = new Client({ name: 'test', version: '0' }, { capabilities: {} })
const got: any[] = []
client.fallbackNotificationHandler = async n => { got.push(n) }
await client.connect(new StdioClientTransport({
  command: 'bun', args: ['server.ts'], cwd: import.meta.dir, env: { ...(process.env as any), TGCALL_STATE_DIR: dir },
}))

let fails = 0
const check = (name: string, ok: boolean, extra: any = '') => { console.log(ok ? 'PASS' : 'FAIL', name, ok ? '' : JSON.stringify(extra)); if (!ok) fails++ }

const caps: any = client.getServerCapabilities()
check('declares claude/channel', !!caps?.experimental?.['claude/channel'], caps)
check('instructions present', (client.getInstructions() ?? '').includes('speak'))
const tools = (await client.listTools()).tools.map(t => t.name).sort()
check('tools', JSON.stringify(tools) === JSON.stringify(['busy', 'call', 'hangup', 'speak', 'status']), tools)

await Bun.sleep(600) // SSE connects
push({ type: 'call_started', call_id: 'abc', direction: 'incoming' })
push({ type: 'transcript', call_id: 'abc', seq: 1, text: 'запусти тесты' })
push({ type: 'busy', on: true })            // must NOT be forwarded
push({ type: 'call_ended', call_id: 'abc', reason: 'remote_hangup', duration_s: 12, utterances: 1 })
await Bun.sleep(500)
const ch = got.filter(x => x.method === 'notifications/claude/channel')
check('3 channel notifications (busy filtered)', ch.length === 3, got)
check('transcript content+meta', ch[1]?.params.content === 'запусти тесты' && ch[1].params.meta.call_id === 'abc' && ch[1].params.meta.seq === '1' && ch[1].params.meta.event === 'transcript', ch[1])
check('meta values are strings', Object.values(ch[1]?.params.meta ?? {}).every(v => typeof v === 'string'))
check('call_started text', ch[0]?.params.content.includes('incoming'), ch[0])

push({ type: 'reply', call_id: 'abc', seq: 2, text: 'Да норм, го?' })
push({ type: 'task', call_id: 'abc', seq: 3, summary: 'запустить тесты' })
push({ type: 'latency', call_id: 'abc', seconds: 2.1 })  // must NOT be forwarded
await Bun.sleep(500)
const ch2 = got.filter(x => x.method === 'notifications/claude/channel')
check('reply + task forwarded, latency not', ch2.length === 5, ch2.length)
check('reply content', ch2[3]?.params.meta.event === 'reply' && ch2[3].params.content.includes('Да норм'), ch2[3])
check('task marked as TASK', ch2[4]?.params.meta.event === 'task' && ch2[4].params.content.startsWith('TASK') && ch2[4].params.content.includes('запустить тесты'), ch2[4])

const r1: any = await client.callTool({ name: 'speak', arguments: { text: 'Готово' } })
check('speak -> /say', calls.at(-1)?.p === '/say' && calls.at(-1)?.body.text === 'Готово' && !r1.isError, calls.at(-1))
await client.callTool({ name: 'hangup', arguments: {} }); check('hangup -> /hangup', calls.at(-1)?.p === '/hangup')
await client.callTool({ name: 'call', arguments: { text: 'привет', listen: true } }); check('call -> /call listen', calls.at(-1)?.p === '/call' && calls.at(-1).body.listen === true, calls.at(-1))
await client.callTool({ name: 'busy', arguments: { on: true } }); check('busy -> /busy', calls.at(-1)?.p === '/busy' && calls.at(-1).body.on === true)
await client.callTool({ name: 'status', arguments: {} }); check('status -> GET /status', calls.at(-1)?.m === 'GET' && calls.at(-1)?.p === '/status')
const bad: any = await client.callTool({ name: 'speak', arguments: { text: '' } })
check('service error -> isError', bad.isError === true, bad)

await client.close(); srv.stop(true)
console.log(fails ? `${fails} FAILED` : 'ALL PASSED'); process.exit(fails ? 1 : 0)
