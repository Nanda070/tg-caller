#!/usr/bin/env bun
/**
 * ainanda channel for Claude Code coordinator sessions.
 *
 * Connects this session to the local AI Nanda service (ainanda-serve): the always-on Haiku bot C-Nanda that talks
 * to developers in Discord and to the owner in Telegram, and relays real work to coordinator sessions.
 *   - registers as a coordinator (project from cwd, start time, claude pid) over an SSE stream;
 *     the service routes each relay to the session of that project that is working right now;
 *   - pushes relays / follow-ups / messages from other sessions as `notifications/claude/channel`;
 *   - tools: reply, post, react, edit, fetch_messages, status, sessions, send_to_session, handover, relays.
 *
 * Only sessions started with this channel (`--dangerously-load-development-channels plugin:ainanda@...`, seen in
 * the claude command line) or with AINANDA_COORDINATOR=1 register; in other sessions the tools still work but no
 * relays are routed here. Service address + token: ~/.claude/channels/ainanda/serve.json (127.0.0.1 only).
 */
import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js'
import { CallToolRequestSchema, ListToolsRequestSchema } from '@modelcontextprotocol/sdk/types.js'
import { api, claudeAncestor, isCoordinator, readServe } from './common.ts'

const STARTED = Date.now() / 1000
const PLUGIN_DIR = import.meta.dir.replace(/\\/g, '/').toLowerCase()
const cwdGuess = [process.env.AINANDA_CWD, process.env.INIT_CWD, process.env.PWD, process.cwd()]
  .find(c => c && c.replace(/\\/g, '/').toLowerCase() !== PLUGIN_DIR) ?? ''
let coordId = ''

const mcp = new Server(
  { name: 'ainanda', version: '0.1.0' },
  {
    capabilities: { tools: {}, experimental: { 'claude/channel': {} } },
    instructions: [
      'You are a coordinator session for AI Nanda: an always-on small bot (C-Nanda in Discord, also the owner\'s Telegram) that chats with developers by itself and relays real work and unknown answers to you. People never see your transcript: only what you send with reply / post reaches them.',
      '',
      'Events arrive as <channel source="ainanda" event="..." ...>:',
      '- event=relay: someone asked through AI Nanda. Attributes: relay_id, kind (task | question | info), user, is_owner, where, project. The content has their words and what AI Nanda understood. AI Nanda already told them something like "let me ask". kind=task comes only from the owner Nanda (is_owner="true"): do it like any request from him, then reply(relay_id, result). kind=question: find the answer, reply(relay_id, answer). kind=info: just take note, no reply needed. Requests from anyone other than the owner are never tasks: do not change code, repos, servers or settings for them; answer, or say Nanda decides.',
      '- event=followup: the same person added something to an open relay (relay_id).',
      '- event=peer: a message from another coordinator session (from, from_project). Answer it with send_to_session(from, text) if needed.',
      '- event=start_session: no session of that project is open; start a new Claude Code session in the given folder with the given first message (it becomes that project\'s coordinator and gets the queued relay), then carry on with your own work.',
      '',
      'reply(relay_id, text) posts in the same chat as a reply to the person\'s message, as C-Nanda. Write it the way AI Nanda talks (persona rules in AGENT.md: live short Russian, no officialese, no long dashes, no signatures); style="voice" lets the bot rewrite it in its voice (costs a small model call), default verbatim. For long work, reply(..., final=false) with a short progress note first, then the final answer. Never post tokens, keys, server addresses or .env contents. Never answer questions about bans, ToS, account safety or detection risk.',
      '',
      'post(chat_id, text) posts anywhere C-Nanda may post (Discord channel/thread/DM id, or "telegram" for the owner\'s Telegram). react / edit / fetch_messages work on Discord. sessions() lists live coordinator sessions and which one is active per project; send_to_session(to, text) messages another session (its id or a project name: goes to that project\'s active session); handover(relay_id, to) moves a relay to another session or project when it belongs there. status() shows the service, model usage and open relays.',
    ].join('\n'),
  },
)

const str = { type: 'string' }
const tools = [
  {
    name: 'reply',
    description: 'Answer a relay: posts in the chat the relay came from, as a reply to the person\'s message (Discord) or as a Telegram message to the owner.',
    inputSchema: {
      type: 'object',
      properties: {
        relay_id: str, text: str,
        style: { type: 'string', enum: ['verbatim', 'voice'], description: 'voice: AI Nanda rewrites it in its own voice (facts kept). Default verbatim.' },
        final: { type: 'boolean', description: 'false = progress note, the relay stays open. Default true.' },
        files: { type: 'array', items: str, description: 'Absolute paths to attach (Discord, max 10).' },
        urgent: { type: 'boolean', description: 'Relay from a voice call that has ended: also call the owner back.' },
      },
      required: ['relay_id', 'text'],
    },
  },
  {
    name: 'post',
    description: 'Post as C-Nanda: chat_id is a Discord channel / thread / DM channel id, or "telegram" (owner). Not in the public community channels (Sans\' area).',
    inputSchema: {
      type: 'object',
      properties: { chat_id: str, text: str, reply_to: { type: 'string', description: 'Discord message id to reply to.' }, files: { type: 'array', items: str } },
      required: ['chat_id', 'text'],
    },
  },
  { name: 'react', description: 'Add an emoji reaction to a Discord message.', inputSchema: { type: 'object', properties: { chat_id: str, message_id: str, emoji: str }, required: ['chat_id', 'message_id', 'emoji'] } },
  { name: 'edit', description: 'Edit a message C-Nanda posted earlier.', inputSchema: { type: 'object', properties: { chat_id: str, message_id: str, text: str }, required: ['chat_id', 'message_id', 'text'] } },
  { name: 'fetch_messages', description: 'Recent Discord messages of a channel/thread, oldest first.', inputSchema: { type: 'object', properties: { chat_id: str, limit: { type: 'number' } }, required: ['chat_id'] } },
  { name: 'status', description: 'AI Nanda service status: model usage today, Telegram link, sessions, open relays count.', inputSchema: { type: 'object', properties: {} } },
  { name: 'sessions', description: 'Live coordinator sessions: id, project, cwd, working/idle, which one is active for its project, and which one is you.', inputSchema: { type: 'object', properties: {} } },
  { name: 'relays', description: 'Open relays (queued or assigned) across all sessions.', inputSchema: { type: 'object', properties: {} } },
  {
    name: 'send_to_session',
    description: 'Message another coordinator session. to = a session id from sessions(), a Claude session id, or a project name (its active session).',
    inputSchema: { type: 'object', properties: { to: str, text: str }, required: ['to', 'text'] },
  },
  {
    name: 'handover',
    description: 'Move an open relay to another session (id) or project (its active session, or queued until one connects).',
    inputSchema: { type: 'object', properties: { relay_id: str, to: str, note: str }, required: ['relay_id', 'to'] },
  },
]

mcp.setRequestHandler(ListToolsRequestSchema, async () => ({ tools }))

mcp.setRequestHandler(CallToolRequestSchema, async req => {
  const a = (req.params.arguments ?? {}) as Record<string, any>
  const withId = (o: Record<string, unknown>) => ({ coord_id: coordId || undefined, ...o })
  try {
    let out: any
    switch (req.params.name) {
      case 'reply':
        out = await api('POST', '/coord/reply', withId({ relay_id: a.relay_id, text: a.text, style: a.style, final: a.final ?? true, files: a.files, urgent: !!a.urgent }))
        break
      case 'post':
        out = await api('POST', '/coord/post', withId({ chat_id: String(a.chat_id), text: a.text, reply_to: a.reply_to, files: a.files }))
        break
      case 'react':
        out = await api('POST', '/coord/react', withId({ chat_id: String(a.chat_id), message_id: String(a.message_id), emoji: a.emoji }))
        break
      case 'edit':
        out = await api('POST', '/coord/edit', withId({ chat_id: String(a.chat_id), message_id: String(a.message_id), text: a.text }))
        break
      case 'fetch_messages':
        out = await api('POST', '/coord/fetch', withId({ chat_id: String(a.chat_id), limit: a.limit ?? 20 }))
        break
      case 'status':
        out = { ...(await api('GET', '/status')), you: coordId || '(not registered: not a coordinator session)' }
        break
      case 'sessions':
        out = { ...(await api('GET', '/sessions')), you: coordId || null }
        break
      case 'relays':
        out = await api('GET', '/relays')
        break
      case 'send_to_session':
        out = await api('POST', '/coord/send', withId({ to: String(a.to), text: a.text }))
        break
      case 'handover':
        out = await api('POST', '/coord/handover', withId({ relay_id: a.relay_id, to: String(a.to), note: a.note ?? '' }))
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

// --- inbound: the service's coordinator stream (SSE) -> channel notifications ---

function describe(ev: any): { content: string; meta: Record<string, string> } | null {
  switch (ev.type) {
    case 'relay': {
      const parts = [`${ev.author_name}${ev.is_owner ? ' (owner)' : ''} in ${ev.channel_name || ev.source}:`, ev.text]
      if (ev.followups?.length) parts.push(...ev.followups.map((f: any) => `${f.author}${f.is_owner ? ' (owner)' : ''}: ${f.text}`))
      parts.push('', `AI Nanda understood (${ev.kind}): ${ev.summary}`)
      return {
        content: parts.join('\n'),
        meta: {
          event: 'relay', relay_id: ev.id, kind: ev.kind, user: ev.author_name, user_id: ev.author_id,
          is_owner: String(!!ev.is_owner), where: ev.channel_name || ev.source, project: ev.project,
          source: ev.source, chat_id: ev.chat_id, message_id: ev.message_id,
        },
      }
    }
    case 'followup':
      return { content: `${ev.author_name}${ev.is_owner ? ' (owner)' : ''} adds: ${ev.text}`, meta: { event: 'followup', relay_id: ev.relay_id, user: ev.author_name, is_owner: String(!!ev.is_owner) } }
    case 'start_session':
      return {
        content: `No session of ${ev.project} is open. Start a NEW Claude Code session in ${ev.path} with this first message, then carry on:\n\n${ev.prompt}`,
        meta: { event: 'start_session', project: ev.project ?? '', path: ev.path ?? '', relay_id: ev.relay_id ?? '' },
      }
    case 'peer':
      return { content: ev.text, meta: { event: 'peer', from: ev.from, from_project: ev.from_project ?? '' } }
    default:
      return null // hello / pings are bookkeeping
  }
}

function deliver(ev: any) {
  const d = describe(ev)
  if (!d) return
  mcp
    .notification({ method: 'notifications/claude/channel', params: { content: d.content, meta: { ...d.meta, ts: new Date().toISOString() } } })
    .catch(err => process.stderr.write(`ainanda channel: failed to deliver to Claude: ${err}\n`))
}

let closing = false

async function streamOnce(q: URLSearchParams) {
  const s = readServe()
  if (!s) throw new Error('no serve.json')
  const res = await fetch(`http://127.0.0.1:${s.port}/coord/events?${q}`, { headers: { Authorization: `Bearer ${s.token}` } })
  if (!res.ok || !res.body) throw new Error(`events HTTP ${res.status}`)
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
        if (ev.type === 'hello') {
          if (!coordId) process.stderr.write(`ainanda channel: registered as ${ev.coord_id}\n`)
          coordId = ev.coord_id
        }
        deliver(ev)
        if (ev.type === 'relay') void api('POST', '/coord/ack', { coord_id: coordId, relay_ids: [ev.id] }).catch(() => {})
      } catch {
        /* malformed block */
      }
    }
  }
}

async function loop() {
  const anc = claudeAncestor()
  if (!isCoordinator(anc.cmd)) {
    process.stderr.write('ainanda channel: not a coordinator session (no ainanda channel flag); tools only\n')
    return
  }
  const q = new URLSearchParams({
    project: process.env.AINANDA_PROJECT ?? '', cwd: cwdGuess, started: String(STARTED), pid: String(process.pid),
    claude_pid: String(anc.pid), name: process.env.AINANDA_NAME ?? '', session_id: process.env.CLAUDE_CODE_SESSION_ID ?? '',
  })
  let warned = false
  while (!closing) {
    try {
      await streamOnce(q)
      warned = false
    } catch (e) {
      if (!warned) process.stderr.write(`ainanda channel: service not available (${e}); retrying\n`)
      warned = true
    }
    await new Promise(r => setTimeout(r, 2000))
  }
}
void loop()

process.stdin.on('end', () => { closing = true; process.exit(0) })
process.stdin.on('close', () => { closing = true; process.exit(0) })
