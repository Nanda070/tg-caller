// Shared by server.ts (MCP channel) and hook.ts (Claude Code hooks).
import { spawnSync } from 'child_process'
import { readFileSync } from 'fs'
import { homedir } from 'os'
import { join } from 'path'

export const STATE_DIR = process.env.AINANDA_STATE_DIR ?? join(homedir(), '.claude', 'channels', 'ainanda')
export const SERVE_FILE = join(STATE_DIR, 'serve.json')

export type Serve = { port: number; token: string }

export function readServe(): Serve | null {
  try {
    const d = JSON.parse(readFileSync(SERVE_FILE, 'utf8'))
    return d.port && d.token ? d : null
  } catch {
    return null
  }
}

export async function api(method: string, path: string, body?: unknown, timeoutMs = 20000): Promise<any> {
  const s = readServe()
  if (!s) throw new Error('ainanda-serve is not running (no serve.json). Start it: uv run ainanda-serve')
  let res: Response
  try {
    res = await fetch(`http://127.0.0.1:${s.port}${path}`, {
      method,
      headers: { Authorization: `Bearer ${s.token}`, 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(timeoutMs),
    })
  } catch {
    throw new Error('ainanda-serve is not reachable (stale serve.json?). Start it: uv run ainanda-serve')
  }
  const data: any = await res.json().catch(() => ({}))
  if (!res.ok || data.ok === false) throw new Error(data.error ?? `HTTP ${res.status}`)
  return data
}

/**
 * The claude process this one runs under (MCP server and hooks are both its descendants): its pid ties a hook's
 * session id to the right MCP connection, its command line tells whether this session loaded the ainanda channel.
 * One process-table query. pid 0 if not found.
 */
export function claudeAncestor(): { pid: number; cmd: string } {
  if (process.env.AINANDA_CLAUDE_PID) return { pid: Number(process.env.AINANDA_CLAUDE_PID) || 0, cmd: '' }
  const table = new Map<number, { ppid: number; name: string; cmd: string }>()
  try {
    if (process.platform === 'win32') {
      const r = spawnSync('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command',
        'Get-CimInstance Win32_Process | ForEach-Object { "$($_.ProcessId)|$($_.ParentProcessId)|$($_.Name)|$($_.CommandLine)" }'],
        { encoding: 'utf8', timeout: 10000, windowsHide: true, maxBuffer: 32 * 1024 * 1024 })
      for (const line of (r.stdout ?? '').split(/\r?\n/)) {
        const m = line.match(/^(\d+)\|(\d+)\|([^|]*)\|(.*)$/)
        if (m) table.set(Number(m[1]), { ppid: Number(m[2]), name: m[3].trim(), cmd: m[4] })
      }
    } else {
      const r = spawnSync('ps', ['-A', '-o', 'pid=,ppid=,args='], { encoding: 'utf8', timeout: 5000 })
      for (const line of (r.stdout ?? '').split('\n')) {
        const m = line.trim().match(/^(\d+)\s+(\d+)\s+(.*)$/)
        if (m) table.set(Number(m[1]), { ppid: Number(m[2]), name: m[3].split(' ')[0].split('/').pop()!, cmd: m[3] })
      }
    }
  } catch {
    return { pid: 0, cmd: '' }
  }
  let pid = process.pid
  for (let i = 0; i < 25; i++) {
    const p = table.get(pid)
    if (!p) break
    if (/^claude(\.exe)?$/i.test(p.name)) return { pid, cmd: p.cmd }
    if (p.ppid === pid || p.ppid === 0) break
    pid = p.ppid
  }
  return { pid: 0, cmd: '' }
}

/** Is this session a coordinator? Loaded with the ainanda channel flag, or forced with AINANDA_COORDINATOR=1. */
export function isCoordinator(cmd: string): boolean {
  if (process.env.AINANDA_COORDINATOR === '1') return true
  if (process.env.AINANDA_COORDINATOR === '0') return false
  return /(plugin|server):ainanda\b/i.test(cmd)
}
