import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import axios from 'axios'
import PropertyTab, { defaultProblem } from './PropertyTab.jsx'
import ScriptTab from './ScriptTab.jsx'
import LayoutTab from './LayoutTab.jsx'
import './NodeWindow.css'

// Base node window: an overlay ABOVE the main GUI (not a browser tab) to create a node type or
// edit one — its node_config.yaml (Node property), node.py (Script) and, for a kwui node, its
// ui.layout.json (UI layout). Nothing is written until Save; Cancel leaves the node as it was.
// Opened from the toolbar (create), Components → right-click → Edit base node, and a canvas
// node's right-click → Edit UI (straight to the UI layout tab). Backend: kpipeline_gui/node_editor.py.

const NAME_RE = /^\w+$/
const TABS = [['props', 'Node property'], ['script', 'Script'], ['layout', 'UI layout']]

// A `kpl gui` started BEFORE kpipeliner was upgraded keeps running its old Python code but serves
// the new page files from disk: it has no /api/base-node routes, and its catch-all answers them with
// the GUI's index.html (HTTP 200). Without this check the window opened with an empty script and
// empty settings, and Save failed with a bare "405".
const STALE_SERVER = 'This kpipeliner GUI server was started before kpipeliner was updated, so it does not have the base node window yet. Stop it (Ctrl+C in its terminal) and start `kpl gui` again, then reload this page.'
const fromServer = r => {
  if (!r?.data || typeof r.data !== 'object' || r.data.ok !== true) throw new Error(STALE_SERVER)
  return r
}

export default function NodeWindow({ request, nodeTypes, onClose, onSaved }) {
  const mode = request.mode
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState(null)
  const [name, setName] = useState(mode === 'edit' ? request.type : '')
  const [cfg, setCfg] = useState({})
  const [script, setScript] = useState('')
  const [location, setLocation] = useState({ base_dir: '', category: '', dir: '' })
  const [shared, setShared] = useState(false)
  const [dirs, setDirs] = useState([])
  const [tab, setTab] = useState(request.tab || 'props')
  const [seen, setSeen] = useState(() => new Set([request.tab || 'props']))
  const [msg, setMsg] = useState(null)
  const [saving, setSaving] = useState(false)
  const [api, setApi] = useState({ self: [], ui: [], ref: [] })
  const [externs, setExterns] = useState([])
  const [layout, setLayout] = useState({ session: null, starting: false, error: null })
  const original = useRef(null)
  const sessionRef = useRef(null)

  // ── load ──
  useEffect(() => {
    const reqs = [axios.get('/api/base-node/dirs'),
      mode === 'edit' ? axios.get(`/api/base-node/type/${encodeURIComponent(request.type)}`) : axios.get('/api/base-node/new')]
    Promise.all(reqs).then(rs => rs.map(fromServer)).then(([d, n]) => {
      const ds = d.data.dirs || []
      setDirs(ds)
      const c = n.data.config || {}
      setCfg(c)
      setScript(n.data.script || '')
      if (mode === 'edit') {
        setLocation({ base_dir: n.data.base_dir, category: n.data.category, dir: n.data.dir })
        setShared(!!n.data.shared)
      } else {
        const first = ds.find(x => x.kind === 'custom') || ds[0]
        setLocation({ base_dir: first?.path || '', category: '', dir: '' })
      }
      original.current = JSON.stringify({ c, s: n.data.script || '' })
      setLoading(false)
    }).catch(err => {
      // a JSON error from our routes carries `msg`; an old server answers a route it lacks with 404/405
      const old = err?.response && typeof err.response.data?.msg !== 'string' && [404, 405].includes(err.response.status)
      setLoadError(old ? STALE_SERVER : err?.response?.data?.msg || err.message)
      setLoading(false)
    })
    axios.get('/api/base-node/api').then(r => setApi({ self: r.data.self, ui: r.data.ui, ref: r.data.ref })).catch(() => {})
    axios.get('/api/externs').then(r => setExterns((r.data.externs || []).map(e => e.name))).catch(() => {})
    import('./codeEditor.js').catch(() => {})        // fetch the editor while the user looks at tab 1
  }, [])

  const setKey = useCallback((key, value) => {
    setCfg(prev => {
      const next = { ...prev }
      if (value === undefined) delete next[key]; else next[key] = value
      return next
    })
  }, [])

  // ── layout designer session: started the first time the UI layout tab is shown ──
  const startLayout = useCallback(() => {
    setLayout({ session: null, starting: true, error: null })
    axios.post('/api/base-node/layout-session', { node_type: mode === 'edit' ? request.type : null })
      .then(r => { sessionRef.current = r.data.sid; setLayout({ session: r.data, starting: false, error: null }) })
      .catch(err => setLayout({ session: null, starting: false,
        error: `The layout designer could not be started: ${err?.response?.data?.msg || err?.response?.data?.error || err.message}` }))
  }, [mode, request.type])

  useEffect(() => {
    if (tab === 'layout' && cfg.kwui && !loading && !layout.session && !layout.starting && !layout.error) startLayout()
  }, [tab, cfg.kwui, loading])

  // The designer process ends with the window (Save, Cancel or closing the GUI tab).
  useEffect(() => {
    const stop = () => {
      if (sessionRef.current) navigator.sendBeacon?.(`/api/base-node/layout-session/${sessionRef.current}/stop`)
    }
    window.addEventListener('pagehide', stop)
    return () => {
      window.removeEventListener('pagehide', stop)
      if (sessionRef.current) axios.delete(`/api/base-node/layout-session/${sessionRef.current}`).catch(() => {})
    }
  }, [])

  // ── checks ──
  const existingTypes = useMemo(() => new Set(nodeTypes.filter(n => !n.is_group && !n.is_extern).map(n => n.type)), [nodeTypes])
  const nameProblem = mode === 'create'
    ? (!name ? null : !NAME_RE.test(name) ? 'Letters, digits and _ only.'
      : existingTypes.has(name) ? `A node type named '${name}' is already in the list.` : null)
    : null
  const problems = () => {
    const out = []
    if (mode === 'create' && !name) out.push('Give the node a name.')
    if (nameProblem) out.push(nameProblem)
    for (const key of ['inputs', 'outputs']) {
      const names = (cfg[key] || []).map(i => i?.name)
      names.forEach((n, i) => {
        if (!NAME_RE.test(n || '')) out.push(`${key.slice(0, -1)} '${n || ''}': letters, digits and _ only.`)
        else if (names.indexOf(n) !== i) out.push(`${key.slice(0, -1)} '${n}' is listed twice.`)
      })
    }
    ;(cfg.inputs || []).forEach(i => {
      const p = defaultProblem(i.type || 'STRING', i.default)
      if (p) out.push(`Default of input '${i.name}' is ${p}.`)
    })
    for (const key of ['underlying_nodes', 'underlying_groups'])
      (cfg[key] || []).forEach(s => { const n = typeof s === 'string' ? s : s?.name; if (!NAME_RE.test(n || '')) out.push(`${key} slot '${n || ''}': letters, digits and _ only.`) })
    if (mode === 'create' && !location.base_dir) out.push('Pick a base-node directory.')
    return out
  }

  // A message about an earlier Save attempt goes away as soon as anything is changed.
  useEffect(() => { setMsg(null) }, [name, cfg, script, location])

  const dirty = () => original.current !== JSON.stringify({ c: cfg, s: script }) || (mode === 'create' && !!name) || !!layout.session

  // ── save / cancel ──
  const save = async () => {
    const p = problems()
    if (p.length) { setMsg({ kind: 'error', text: p.join(' ') }); return }
    setSaving(true); setMsg(null)
    const body = { config: cfg, script, layout_session: cfg.kwui ? sessionRef.current : null }
    try {
      if (mode === 'create') {
        await axios.post('/api/base-node/create', { ...body, name, base_dir: location.base_dir, category: location.category.trim() })
      } else {
        await axios.post(`/api/base-node/save/${encodeURIComponent(request.type)}`, body)
      }
      onSaved(mode === 'create' ? name : request.type, mode)
    } catch (err) {
      setMsg({ kind: 'error', text: err?.response?.data?.msg || err.message })
      setSaving(false)
    }
  }
  const saveRef = useRef(save); saveRef.current = save
  const cancel = () => {
    if (dirty() && !window.confirm('Discard the changes to this node?')) return
    onClose()
  }
  const cancelRef = useRef(cancel); cancelRef.current = cancel
  useEffect(() => {
    const onKey = e => { if (e.key === 'Escape' && !e.defaultPrevented && !document.querySelector('.cm-tooltip-autocomplete')) cancelRef.current() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const showTab = t => { setTab(t); setSeen(prev => new Set(prev).add(t)) }
  const completion = useMemo(() => ({
    api, externs,
    inputs: (cfg.inputs || []).map(i => i?.name).filter(Boolean),
    outputs: (cfg.outputs || []).map(o => o?.name).filter(Boolean),
    nodeSlots: (cfg.underlying_nodes || []).map(s => (typeof s === 'string' ? s : s?.name)).filter(Boolean),
    groupSlots: (cfg.underlying_groups || []).map(s => (typeof s === 'string' ? s : s?.name)).filter(Boolean),
  }), [api, externs, cfg])

  const title = mode === 'create' ? 'Create base node' : `Edit base node — ${request.type}`
  return (
    // `nokey`: keys typed in this window are not canvas shortcuts. React Flow skips key events
    // from inside .nokey (it only knows INPUT/TEXTAREA otherwise — Monaco types through a <div>,
    // so Space was taken as "pan" and never typed); App's Ctrl+Z and GraphPanel's Delete skip it too.
    <div className="nw-overlay nokey" data-testid="node-window">
      <div className="nw-window" role="dialog" aria-label={title}>
        <div className="nw-titlebar">
          <span>{title}</span>
          <button className="nw-x" title="Cancel" onClick={cancel}>✕</button>
        </div>
        <div className="nw-tabs">
          {TABS.map(([key, label]) => {
            const off = key === 'layout' && !cfg.kwui
            return (
              <button key={key} className={`nw-tab ${tab === key ? 'nw-tab-active' : ''}`} disabled={off || loading}
                title={off ? 'Enable "Web UI (kwui)" in Node property first' : undefined} onClick={() => showTab(key)}>{label}</button>
            )
          })}
        </div>
        <div className="nw-body">
          {loading && <div className="nw-layout-msg">Loading…</div>}
          {loadError && <div className="nw-msg nw-msg-error">{loadError}</div>}
          {!loading && !loadError && (<>
            <div className="nw-pane" hidden={tab !== 'props'}>
              <PropertyTab mode={mode} name={name} onName={setName} nameProblem={nameProblem} cfg={cfg} setKey={setKey}
                location={location} dirs={dirs} onLocation={setLocation} shared={shared} nodeTypes={nodeTypes} />
            </div>
            {seen.has('script') && (
              <div className="nw-pane nw-pane-fill" hidden={tab !== 'script'}>
                <ScriptTab value={script} onChange={setScript} context={completion} onSaveKey={() => saveRef.current()}
                  visible={tab === 'script'} />
              </div>
            )}
            {seen.has('layout') && cfg.kwui && (
              <div className="nw-pane nw-pane-fill" hidden={tab !== 'layout'}>
                <LayoutTab session={layout.session} starting={layout.starting} error={layout.error} onRetry={startLayout} />
              </div>
            )}
          </>)}
        </div>
        <div className="nw-footer">
          {msg && <div className={`nw-msg nw-msg-${msg.kind}`} data-testid="nw-message">{msg.text}</div>}
          <div className="nw-footer-buttons">
            <button className="btn" onClick={cancel} disabled={saving}>Cancel</button>
            <button className="btn btn-primary" onClick={save} disabled={saving || loading || !!loadError}>
              {saving ? 'Saving…' : 'Save'}</button>
          </div>
        </div>
      </div>
    </div>
  )
}
