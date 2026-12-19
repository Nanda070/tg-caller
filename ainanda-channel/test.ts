// Protocol test: fake ainanda-serve (Bun.serve) + the channel server over stdio, driven by an MCP client.
import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js'
import { mkdtempSync, writeFileSync } from 'fs'
import { tmpdir } from 'os'
import { join } from 'path'
import { isCoordinator } from './common.ts'

const TOKEN = 'testtoken'
const calls: any[] = []
const regs: URLSearchParams[] = []
const subs = new Set<ReadableStreamDefaultController>()
const enc = new TextEncoder()
let n = 0
const push = (ev: any) => { n++; const b = enc.encode(`id: ${n}\nevent: ${ev.type}\ndata: ${JSON.stringify(ev)}\n\n`); subs.forEach(c => c.enqueue(b)) }

const srv = Bun.serve({
  port: 0, hostname: '127.0.0.1',
  async fetch(req) {
    const u = new URL(req.url)
    if (req.headers.get('authorization') !== `Bearer ${TOKEN}`) return Response.json({ ok: false, error: 'unauthorized' }, { status: 401 })
    if (u.pathname === '/coord/events') {
      regs.push(u.searchParams)
      let ctl: ReadableStreamDefaultController
      const body = new ReadableStream({
        start(c) { ctl = c; subs.add(c); c.enqueue(enc.encode(': connected\n\n')); c.enqueue(enc.encode(`data: ${JSON.stringify({ type: 'hello', coord_id: 'my-app-1-2', project: 'my-app' })}\n\n`)) },
        cancel() { subs.delete(ctl) },
      })
      return new Response(body, { headers: { 'Content-Type': 'text/event-stream' } })
    }
    const body = req.method === 'POST' ? await req.json().catch(() => ({})) : null
    calls.push({ m: req.method, p: u.pathname, body })
    if (u.pathname === '/coord/reply' && body.relay_id === 'bad') return Response.json({ ok: false, error: 'not found: bad' }, { status: 404 })
    return Response.json({ ok: true, path: u.pathname })
  },
})

const dir = mkdtempSync(join(tmpdir(), 'ainanda-'))
writeFileSync(join(dir, 'serve.json'), JSON.stringify({ port: srv.port, token: TOKEN }))

let fails = 0
const check = (name: string, ok: boolean, extra: any = '') => { console.log(ok ? 'PASS' : 'FAIL', name, ok ? '' : JSON.stringify(extra)); if (!ok) fails++ }

check('coordinator flag detection', isCoordinator('claude.exe --dangerously-load-development-channels plugin:ainanda@tgcall-local')
  && !isCoordinator('claude.exe --channels plugin:discord@claude-plugins-official "fix ainanda bug"'))

const client = new Client({ name: 'test', version: '0' }, { capabilities: {} })
const got: any[] = []
client.fallbackNotificationHandler = async n => { got.push(n) }
await client.connect(new StdioClientTransport({
  command: 'bun', args: ['server.ts'], cwd: import.meta.dir,
  env: { ...(process.env as any), AINANDA_STATE_DIR: dir, AINANDA_COORDINATOR: '1', AINANDA_CLAUDE_PID: '4242', AINANDA_CWD: 'C:/code/my-app' },
}))

const caps: any = client.getServerCapabilities()
check('declares claude/channel', !!caps?.experimental?.['claude/channel'], caps)
check('instructions mention relays', (client.getInstructions() ?? '').includes('event=relay'))
const names = (await client.listTools()).tools.map(t => t.name).sort()
check('tools', JSON.stringify(names) === JSON.stringify(['edit', 'fetch_messages', 'handover', 'post', 'react', 'relays', 'reply', 'send_to_session', 'sessions', 'status']), names)

await Bun.sleep(800)
check('registered with cwd + claude pid', regs.length === 1 && regs[0].get('cwd') === 'C:/code/my-app' && regs[0].get('claude_pid') === '4242', regs.map(String))
push({ type: 'relay', id: 'r1', project: 'my-app', source: 'discord', chat_id: '10', message_id: '20', author_id: '100000000000000001', author_name: 'Nanda', is_owner: true, kind: 'task', text: 'go release', summary: 'release 1.3.4', channel_name: 'Discord #general', followups: [] })
push({ type: 'followup', relay_id: 'r1', author_name: 'Nanda', text: 'and the changelog' })
push({ type: 'peer', from: 'my-site-9-9', from_project: 'my-site', text: 'check the deploy' })
await Bun.sleep(400)
const ch = got.filter(x => x.method === 'notifications/claude/channel')
check('3 notifications (hello not forwarded)', ch.length === 3, got)
check('relay content + meta', ch[0]?.params.content.includes('go release') && ch[0].params.meta.relay_id === 'r1' && ch[0].params.meta.is_owner === 'true' && ch[0].params.meta.kind === 'task', ch[0])
check('meta values are strings', ch.every(c => Object.values(c.params.meta).every(v => typeof v === 'string')))
check('peer', ch[2]?.params.meta.from === 'my-site-9-9' && ch[2].params.content === 'check the deploy', ch[2])

let r: any = await client.callTool({ name: 'reply', arguments: { relay_id: 'r1', text: 'shipped' } })
check('reply ok', !r.isError, r)
const last = calls.at(-1)
check('reply carries coord_id', last.p === '/coord/reply' && last.body.coord_id === 'my-app-1-2' && last.body.final === true, last)
r = await client.callTool({ name: 'reply', arguments: { relay_id: 'bad', text: 'x' } })
check('reply error surfaces', r.isError && r.content[0].text.includes('not found'), r)
await client.callTool({ name: 'send_to_session', arguments: { to: 'my-site', text: 'ok' } })
check('send_to_session', calls.at(-1).p === '/coord/send' && calls.at(-1).body.to === 'my-site', calls.at(-1))
r = await client.callTool({ name: 'sessions', arguments: {} })
check('sessions says who you are', JSON.parse(r.content[0].text).you === 'my-app-1-2', r)

await client.close()
srv.stop(true)
console.log(fails ? `${fails} FAILED` : 'ALL PASS')
process.exit(fails ? 1 : 0)
