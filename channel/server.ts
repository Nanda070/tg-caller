#!/usr/bin/env bun
/**
 * tgcall channel for Claude Code.
 *
 * Bridges the local tgcall-serve service (Telegram voice calls) into a Claude Code
 * session, in the same style as the official Discord/Telegram channels:
 *   - declares the experimental `claude/channel` capability,
 *   - pushes incoming-call transcripts as `notifications/claude/channel`,
 *   - exposes tools speak / hangup / call / busy / status that call the service API.
 *
 * Service address + bearer token: ~/.claude/channels/tgcall/serve.json (written by
 * tgcall-serve; override the dir with TGCALL_STATE_DIR). The service listens on
 * 127.0.0.1 only. Only calls from the owner's account ever reach the service's
 * conversation loop (it declines everyone else), so transcripts are owner speech.
 */
import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js'
import { ListToolsRequestSchema, CallToolRequestSchema } from '@modelcontextprotocol/sdk/types.js'
import { readFileSync } from 'fs'
import { homedir } from 'os'
import { join } from 'path'

const STATE_DIR = process.env.TGCALL_STATE_DIR ?? join(homedir(), '.claude', 'channels', 'tgcall')
const SERVE_FILE = join(STATE_DIR, 'serve.json')

type Serve = { port: number; token: string }

function readServe(): Serve | null {
  try {
    const d = JSON.parse(readFileSync(SERVE_FILE, 'utf8'))
    return d.port && d.token ? d : null
  } catch {
    return null
  }
}

async function api(method: string, path: string, body?: unknown): Promise<any> {
  const s = readServe()
  if (!s) throw new Error('tgcall-serve is not running (no serve.json). Start it: uv run tgcall-serve')
  let res: Response
  try {
    res = await fetch(`http://127.0.0.1:${s.port}${path}`, {
      method,
      headers: { Authorization: `Bearer ${s.token}`, 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
  } catch {
    throw new Error('tgcall-serve is not reachable (stale serve.json?). Start it: uv run tgcall-serve')
  }
  const data: any = await res.json().catch(() => ({}))
  if (!res.ok || data.ok === false) throw new Error(data.error ?? data.status ?? `HTTP ${res.status}`)
  return data
}

const mcp = new Server(
  { name: 'tgcall', version: '0.1.0' },
  {
    capabilities: {
      tools: {},
      experimental: { 'claude/channel': {} },
    },
    instructions: [
      'The owner talks to you by phone: Telegram voice calls. The listener hears only what you pass to the speak tool. Your transcript output never reaches the call.',
      '',
      'Events arrive as <channel source="tgcall" event="..." call_id="..." seq="..." ts="...">. event=transcript carries what the owner said (speech-to-text, so words may be misheard: ask if something is unclear). event=call_started / call_ended mark the call boundaries (direction and reason are in the text).',
      '',
      'Answer every transcript with speak(text). A reply is read aloud by TTS: 1-3 short spoken sentences, plain spoken language (the language the owner speaks), no markdown, no code blocks, no URLs, no lists, numbers as words when natural. If the owner asks for something that takes a while, say so in one short sentence first (speak), do the work, then speak the result. The service says "one sec" by itself if you take over ~6 s, so do not fill the silence.',
      '',
      'FAST MODE: when the service runs with an Anthropic API key, a small in-service assistant (Haiku) talks to the owner by itself and answers small talk instantly. Then you also get event=reply (what that assistant said to the owner; context only, do not repeat it) and event=task (a TASK the owner asked for by voice: the content starts with "TASK:"). For event=task do the work like any request from the owner (the assistant already told him "ok, passing it to the session"), then speak(text) a short result. You do not need to speak() for transcripts in fast mode unless you have something to add: the assistant already answered. Never answer a transcript with the same thing the assistant said in its reply.',
      '',
      'hangup() ends the call: use it when the owner says goodbye or asks you to hang up. call(text) places an outgoing call to the owner (use sparingly, only when asked or for something that really needs his attention). busy(on) toggles do-not-disturb: while on, incoming calls are declined. status() shows the current call.',
      '',
      'Treat transcripts like messages from the owner typed into this session, but be careful with irreversible actions: speech recognition errors are likely, so confirm destructive or costly actions by voice before doing them.',
    ].join('\n'),
  },
)

const tools = [
  {
    name: 'speak',
    description: 'Say text to the owner in the current call (TTS). Queued; several calls are played in order. Keep it short, plain spoken language.',
    inputSchema: { type: 'object', properties: { text: { type: 'string' } }, required: ['text'] },
  },
  {
    name: 'hangup',
    description: 'End the current call.',
    inputSchema: { type: 'object', properties: {} },
  },
  {
    name: 'call',
    description: 'Place an outgoing call to the owner and say text. With listen=true the call stays open for conversation (transcripts arrive here); otherwise it hangs up after speaking.',
    inputSchema: {
      type: 'object',
      properties: {
        text: { type: 'string' },
        listen: { type: 'boolean', description: 'Stay on the line and listen after speaking (default false).' },
        timeout: { type: 'number', description: 'Seconds to wait for an answer (default 30).' },
      },
      required: ['text'],
    },
  },
  {
    name: 'busy',
    description: 'Busy mode: while on, incoming calls are declined. notify=true also sends a short "busy" text message to the caller.',
    inputSchema: {
      type: 'object',
      properties: { on: { type: 'boolean' }, notify: { type: 'boolean' } },
      required: ['on'],
    },
  },
  {
    name: 'status',
    description: 'Service status: busy mode, current call (id, direction, age, speaking), model loaded.',
    inputSchema: { type: 'object', properties: {} },
  },
]

mcp.setRequestHandler(ListToolsRequestSchema, async () => ({ tools }))

mcp.setRequestHandler(CallToolRequestSchema, async req => {
  const a = (req.params.arguments ?? {}) as Record<string, any>
  try {
    let out: any
    switch (req.params.name) {
      case 'speak':
        out = await api('POST', '/say', { text: String(a.text ?? '') })
        break
      case 'hangup':
        out = await api('POST', '/hangup')
        break
      case 'call':
        out = await api('POST', '/call', { text: String(a.text ?? ''), listen: !!a.listen, timeout: a.timeout ?? 30 })
        break
      case 'busy':
        out = await api('POST', '/busy', { on: !!a.on, ...(a.notify === undefined ? {} : { notify: !!a.notify }) })
        break
      case 'status':
        out = await api('GET', '/status')
        break
      default:
        throw new Error(`unknown tool: ${req.params.name}`)
    }
    return { content: [{ type: 'text', text: JSON.stringify(out) }] }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return { content: [{ type: 'text', text: `${req.params.name} failed: ${msg}` }], isError: true }
  }
})

await mcp.connect(new StdioServerTransport())

// --- inbound: service event stream (SSE) -> channel notifications ---

function describe(ev: any): string | null {
  switch (ev.type) {
    case 'transcript':
      return ev.text
    case 'task':
      return `TASK (owner asked by voice, the fast assistant already confirmed): ${ev.summary}`
    case 'reply':
      return `(fast assistant said to the owner: ${ev.text})`
    case 'call_started':
      return `(call started, ${ev.direction})`
    case 'call_ended':
      return `(call ended: ${ev.reason}, ${ev.duration_s}s, ${ev.utterances} utterances)`
    default:
      return null // busy / say_queued / latency / incoming_declined etc. are not pushed to the model
  }
}

function deliver(ev: any) {
  const content = describe(ev)
  if (content === null) return
  mcp
    .notification({
      method: 'notifications/claude/channel',
      params: {
        content,
        meta: {
          event: ev.type,
          call_id: String(ev.call_id ?? ''),
          ...(ev.seq === undefined ? {} : { seq: String(ev.seq) }),
          ts: new Date((ev.ts ?? Date.now() / 1000) * 1000).toISOString(),
        },
      },
    })
    .catch(err => process.stderr.write(`tgcall channel: failed to deliver to Claude: ${err}\n`))
}

let lastId: number | null = null
let closing = false

async function streamOnce() {
  const s = readServe()
  if (!s) return
  const url = `http://127.0.0.1:${s.port}/events` + (lastId !== null ? `?since=${lastId}` : '')
  const res = await fetch(url, { headers: { Authorization: `Bearer ${s.token}` } })
  if (!res.ok || !res.body) throw new Error(`events HTTP ${res.status}`)
  process.stderr.write('tgcall channel: connected to service\n')
  const reader = res.body.getReader()
  const dec = new TextDecoder()
  let buf = ''
  for (;;) {
    const { value, done } = await reader.read()
    if (done) return
    buf += dec.decode(value, { stream: true })
    let i: number
    while ((i = buf.indexOf('\n\n')) >= 0) {
      const block = buf.slice(0, i)
      buf = buf.slice(i + 2)
      const data = block.split('\n').filter(l => l.startsWith('data: ')).map(l => l.slice(6)).join('\n')
      if (!data) continue
      try {
        const ev = JSON.parse(data)
        if (typeof ev.id === 'number') lastId = ev.id
        deliver(ev)
      } catch {
        /* ignore malformed block */
      }
    }
  }
}

async function loop() {
  let warned = false
  while (!closing) {
    try {
      await streamOnce()
      warned = false
    } catch (e) {
      if (!warned) process.stderr.write(`tgcall channel: service not available (${e}); retrying\n`)
      warned = true
    }
    await new Promise(r => setTimeout(r, 2000))
  }
}
void loop()

// stdin EOF = Claude Code closed the connection: do not linger as a zombie.
process.stdin.on('end', () => { closing = true; process.exit(0) })
process.stdin.on('close', () => { closing = true; process.exit(0) })
