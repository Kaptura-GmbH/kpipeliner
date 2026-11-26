import { useEffect, useRef, useState } from 'react'
import axios from 'axios'

// Externs: extern/<name>.yaml (`value: "..."`) of the pipeline — read in node code as
// self.extern['name']; an extern node on the canvas wires one into node inputs. Shown at the
// end of the pipeline panel (all of them + add), and for a selected extern node (`only`).
// Every change goes straight to the file (POST/DELETE /api/externs); onChange(list, deleted)
// lets App update the extern nodes on the canvas and the Components panel.

const NAME_RE = /^\w+$/
const UUID_HINT = 'uuid names the cache folder (cache/<uuid>/): a new value makes the pipeline ' +
  'use a different cache — results in the old folder stay on disk but are no longer used.'

function ExternRow({ ext, onSave, onDelete }) {
  const shown = ext.value === null || ext.value === undefined ? '' : String(ext.value)
  const [val, setVal] = useState(shown)
  useEffect(() => setVal(shown), [shown])
  const commit = () => {
    if (val === shown) return
    if (ext.name === 'uuid' && !window.confirm(`Change uuid to "${val}"?\n\n${UUID_HINT}`)) {
      setVal(shown)
      return
    }
    onSave(ext.name, val)
  }
  return (
    <div className="props-field extern-row">
      <label className="extern-row-name" title={`self.extern['${ext.name}']  ·  extern/${ext.name}.yaml`}>{ext.name}</label>
      <div className="pipeline-row">
        <input value={val} aria-label={`Value of extern ${ext.name}`}
          onChange={e => setVal(e.target.value)} onBlur={commit}
          onKeyDown={e => e.key === 'Enter' && e.target.blur()} />
        {ext.name !== 'uuid' && (
          <button className="btn pipeline-small-btn" title={`Delete extern '${ext.name}'`}
            aria-label={`Delete extern ${ext.name}`} onClick={() => onDelete(ext.name)}>✕</button>
        )}
      </div>
      {ext.name === 'uuid' && <div className="pipeline-hint pipeline-hint-warn">{UUID_HINT}</div>}
    </div>
  )
}

export default function ExternsSection({ only, onChange }) {
  const [externs, setExterns] = useState(null)
  const [newName, setNewName] = useState('')
  const [newValue, setNewValue] = useState('')
  const [msg, setMsg] = useState(null)
  const timer = useRef(null)

  const load = () => axios.get('/api/externs')
    .then(r => setExterns(r.data?.externs || []))
    .catch(() => setMsg({ kind: 'error', text: 'Could not load the externs.' }))
  useEffect(() => { load(); return () => clearTimeout(timer.current) }, [])

  const flash = (kind, text) => {
    clearTimeout(timer.current)
    setMsg({ kind, text })
    if (kind === 'ok') timer.current = setTimeout(() => setMsg(null), 2500)
  }
  const done = (r, text, deleted) => {
    setExterns(r.data.externs)
    flash('ok', text)
    onChange?.(r.data.externs, deleted)
  }
  const fail = err => { flash('error', err?.response?.data?.msg || 'Saving failed.'); load() }

  const save = (name, value) => axios.post('/api/externs', { name, value })
    .then(r => done(r, `Saved to extern/${name}.yaml`)).catch(fail)
  const remove = name => {
    if (!window.confirm(`Delete extern '${name}' (extern/${name}.yaml)?\n\nNode inputs wired to it are cleared.`)) return
    axios.delete(`/api/externs/${encodeURIComponent(name)}`)
      .then(r => done(r, `Deleted extern/${name}.yaml`, name)).catch(fail)
  }

  const nameTaken = externs?.some(e => e.name === newName)
  const nameOk = NAME_RE.test(newName) && !nameTaken
  const add = () => {
    if (!nameOk) return
    save(newName, newValue)
    setNewName(''); setNewValue('')
  }

  const list = (externs || []).filter(e => !only || e.name === only)
  return (
    <div className="props-section">
      {!only && <div className="props-section-title">Externs</div>}
      {msg && <div className={`pipeline-msg pipeline-msg-${msg.kind}`} style={{ margin: '0 0 6px' }}>{msg.text}</div>}
      {externs === null && <div className="pipeline-hint">Loading…</div>}
      {externs !== null && only && list.length === 0 && (
        <div className="pipeline-msg pipeline-msg-error" style={{ margin: 0 }}>
          extern/{only}.yaml does not exist (deleted?). Delete this node, or add the extern again in the pipeline panel.
        </div>
      )}
      {list.map(e => <ExternRow key={e.name} ext={e} onSave={save} onDelete={remove} />)}
      {!only && externs !== null && (
        <div className="props-field">
          <label>Add an extern</label>
          <div className="pipeline-row">
            <input value={newName} placeholder="name" aria-label="New extern name"
              onChange={e => setNewName(e.target.value)} style={{ flex: '0 0 38%' }} />
            <input value={newValue} placeholder="value" aria-label="New extern value"
              onChange={e => setNewValue(e.target.value)} onKeyDown={e => e.key === 'Enter' && add()} />
            <button className="btn pipeline-small-btn" onClick={add} disabled={!nameOk}>+ Add</button>
          </div>
          {newName && !NAME_RE.test(newName) && <div className="pipeline-hint pipeline-hint-warn">Letters, digits and _ only.</div>}
          {nameTaken && <div className="pipeline-hint pipeline-hint-warn">'{newName}' exists — edit its value above.</div>}
        </div>
      )}
      <div className="pipeline-hint">
        {only
          ? `Inputs wired to this node get the value when their node runs. Node code: self.extern['${only}'].`
          : "Node code reads them as self.extern['name']. Drag one from Components → extern onto the canvas to wire it into node inputs."}
      </div>
    </div>
  )
}
