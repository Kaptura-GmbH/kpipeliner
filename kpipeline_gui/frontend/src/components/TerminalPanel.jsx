import { useLayoutEffect, useRef, useState } from 'react'

// How close to the bottom (px) still counts as "at the bottom" (following new lines).
const BOTTOM_SLACK = 24

export default function TerminalPanel({ logs, progress, systemStats, isRunning, pendingCount, runningCount }) {
  const logRef = useRef(null)
  // Follow new lines only while the user is at the bottom. Scrolled up, the view stays on what
  // they are reading: `anchor` = the first visible line (its log entry object — kept by identity
  // when App appends) and its distance from the top of the view, restored after every update.
  // That also holds when App drops the oldest lines (it keeps the last 2000), which would
  // otherwise shift the text up under the reader.
  const followRef = useRef(true)
  const anchorRef = useRef(null)
  const [following, setFollowing] = useState(true)

  const rememberAnchor = () => {
    const box = logRef.current
    if (!box) return
    const top = box.getBoundingClientRect().top
    const lines = box.children
    for (let i = 0; i < lines.length && i < logs.length; i++) {
      const r = lines[i].getBoundingClientRect()
      if (r.bottom > top) { anchorRef.current = { entry: logs[i], offset: r.top - top }; return }
    }
    anchorRef.current = null
  }

  const onScroll = () => {
    const box = logRef.current
    if (!box) return
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight <= BOTTOM_SLACK
    followRef.current = atBottom
    if (atBottom !== following) setFollowing(atBottom)
    if (!atBottom) rememberAnchor()
  }

  useLayoutEffect(() => {
    const box = logRef.current
    if (!box) return
    if (followRef.current) {
      box.scrollTop = box.scrollHeight
      return
    }
    if (logs.length === 0) {             // terminal cleared: follow again
      followRef.current = true
      setFollowing(true)
      return
    }
    const a = anchorRef.current
    const idx = a ? logs.indexOf(a.entry) : -1
    if (idx < 0) {
      // The line being read was among the oldest ones dropped: stay at the oldest line still
      // kept (no jump to the bottom — the user is still reading back).
      box.scrollTop = 0
      anchorRef.current = { entry: logs[0], offset: 0 }
      return
    }
    const el = box.children[idx]
    if (el) box.scrollTop += el.getBoundingClientRect().top - box.getBoundingClientRect().top - a.offset
  }, [logs])

  const jumpToLatest = () => {
    const box = logRef.current
    if (!box) return
    followRef.current = true
    setFollowing(true)
    box.scrollTop = box.scrollHeight
  }

  const activeProgress = Object.entries(progress).filter(([, p]) => p.status === 'RUNNING')

  return (
    <div className="terminal-panel">
      <div className="terminal-header">
        <span className="terminal-stat">
          Queue: <span>{pendingCount}</span>
        </span>
        <span className="terminal-stat">
          Running: <span>{runningCount}</span>
        </span>
        <span className="terminal-stat">
          CPU:
          <span className="cpu-bar">
            <div className="cpu-bar-fill" style={{ width: `${systemStats.cpu}%` }} />
          </span>
          {' '}{Math.round(systemStats.cpu)}%
        </span>
        {systemStats.gpu !== null && (
          <span className="terminal-stat">
            GPU:
            <span className="gpu-bar">
              <div className="gpu-bar-fill" style={{ width: `${systemStats.gpu}%` }} />
            </span>
            {' '}{Math.round(systemStats.gpu)}%
          </span>
        )}
        <span className="terminal-stat">
          MEM: <span>{Math.round(systemStats.mem)}%</span>
        </span>
        {isRunning && <span style={{ color: '#f6ad55', fontSize: 11 }}>● running</span>}
      </div>

      {activeProgress.length > 0 && (
        <div className="progress-list">
          {activeProgress.map(([name, p]) => (
            <div key={name} className="progress-item">
              <span className="pi-name">{name}</span>
              <div className="progress-bar-wrap">
                <div
                  className="progress-bar-fill"
                  style={{ width: `${p.max > 0 ? (p.progress / p.max) * 100 : 0}%` }}
                />
              </div>
              <span style={{ fontSize: 10, color: '#a0aec0' }}>
                {p.progress}/{p.max}
              </span>
              {p.message && (
                <span style={{ fontSize: 10, color: '#718096', maxWidth: 160, overflow: 'hidden', textOverflow: 'ellipsis' }}>
                  {p.message}
                </span>
              )}
            </div>
          ))}
        </div>
      )}

      {!following && (
        <button className="terminal-latest-btn" onClick={jumpToLatest}
          title="Scroll to the newest line and keep following the output">↓ latest</button>
      )}
      <div className="terminal-log" ref={logRef} onScroll={onScroll}>
        {logs.map((l, i) => (
          <div key={i} className={`log-line ${l.cls || 'log-info'}`}>
            {l.segs
              ? l.segs.map((p, j) => <span key={j} style={p.style || undefined}>{p.text}</span>)
              : l.text}
          </div>
        ))}
        {logs.length === 0 && (
          <div style={{ color: '#4a5568', fontSize: 11 }}>Terminal output will appear here when running nodes.</div>
        )}
      </div>
    </div>
  )
}
