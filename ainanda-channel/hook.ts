#!/usr/bin/env bun
// Claude Code hook for coordinator sessions: tells the AI Nanda service which session this is and when it works.
//   session_start: session id + transcript path + cwd + the claude pid (to match the MCP connection)
//   prompt / stop: a turn started / ended (the service routes relays to the session that is working)
// Silent and never blocking: session_start does its slow part (process-table query) in a detached child;
// any failure exits 0 with no output (SessionStart output would land in the context).
import { spawn } from 'child_process'
import { api, claudeAncestor, readServe } from './common.ts'

const event = process.argv[2] ?? ''
try {
  if (event === 'session_start_bg') {
    const input = JSON.parse(process.env.AINANDA_HOOK_INPUT ?? '{}')
    // sent for every session: the service keeps it only if a coordinator (plugin or `ainanda listen`) matches
    const pid = Number(process.env.AINANDA_CLAUDE_PID) || Number(process.env.CLAUDE_PID) || claudeAncestor().pid
    {
      await api('POST', '/coord/hook', {
        event: 'session_start', session_id: String(input.session_id ?? ''), cwd: String(input.cwd ?? ''),
        transcript_path: String(input.transcript_path ?? ''), claude_pid: pid,
      }, 5000)
    }
  } else if (readServe()) {
    const raw = await Bun.stdin.text()
    const input = JSON.parse(raw || '{}')
    if (event === 'session_start') {
      const child = spawn(process.execPath, [import.meta.path, 'session_start_bg'], {
        detached: true, stdio: 'ignore', windowsHide: true, env: { ...process.env, AINANDA_HOOK_INPUT: raw },
      })
      child.unref()
    } else {
      // unknown session ids are ignored by the service, so non-coordinator sessions cost one local request
      await api('POST', '/coord/hook', { event, session_id: String(input.session_id ?? '') }, 2000)
    }
  }
} catch {
  /* service down or not a coordinator: nothing to do */
}
process.exit(0)
