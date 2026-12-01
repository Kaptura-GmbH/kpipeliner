import { memo, useEffect, useMemo } from 'react'
import ReactFlow, { ReactFlowProvider, useNodesInitialized, useReactFlow } from 'reactflow'
import IONode from '../nodes/IONode.jsx'

// "Node property" tab: inputs/outputs (top left) + a live preview of the node exactly as the
// pipeline canvas draws it (top right), then every node_config.yaml setting starting with the
// name. Keys this form does not know are kept untouched (listed at the end).

export const IO_TYPES = ['STRING', 'INT', 'FLOAT', 'BOOL', 'FILE', 'DIR']
export const ENV_MANAGERS = ['', 'venv', 'conda', 'pixi', 'uv']
export const KNOWN_KEYS = ['author', 'date', 'version', 'description', 'kwui', 'on_error', 'inputs', 'outputs',
  'underlying_nodes', 'underlying_groups', 'python_environment']
const INT_RE = /^-?\d+$/
const FLOAT_RE = /^-?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?$/

// A typed default as the user typed it -> the value written to node_config.yaml.
export function typedDefault(type, text) {
  if (type === 'BOOL') return !!text
  if (type === 'INT') return INT_RE.test(String(text).trim()) ? parseInt(text, 10) : text
  if (type === 'FLOAT') return FLOAT_RE.test(String(text).trim()) ? parseFloat(text) : text
  return text === null || text === undefined ? '' : String(text)
}
export function defaultProblem(type, value) {
  if (value === '' || value === null || value === undefined) return null
  if (type === 'INT' && typeof value !== 'number') return 'not a whole number'
  if (type === 'FLOAT' && typeof value !== 'number') return 'not a number'
  return null
}
const slotName = s => (typeof s === 'string' ? s : s?.name) || ''

// ── preview ─────────────────────────────────────────────────────────────────

const SlotGroupNode = memo(function SlotGroupNode({ data }) {
  return (
    <div className="nw-slot-group" title="Underlying group slot — bound per node instance in the pipeline">
      <div className="nw-slot-group-title">⊞ {data.label}</div>
      <div className="nw-slot-group-sub">{data.address || 'group slot (bound in the pipeline)'}</div>
    </div>
  )
})
const PREVIEW_TYPES = { ioNode: IONode, slotGroup: SlotGroupNode }

function PreviewInner({ nodes }) {
  const rf = useReactFlow()
  // Fit after every change — a fit only counts nodes React Flow has measured already, and a
  // just-added slot node is measured a little later, so fit again shortly after (once was not
  // enough: the preview stayed on the main node alone).
  const measured = useNodesInitialized()
  useEffect(() => {
    const fit = () => rf.fitView({ padding: 0.2, duration: 0 })
    const raf = requestAnimationFrame(fit)
    const timers = [setTimeout(fit, 120), setTimeout(fit, 400)]
    return () => { cancelAnimationFrame(raf); timers.forEach(clearTimeout) }
  }, [nodes, measured, rf])
  return (
    <ReactFlow nodes={nodes} edges={[]} nodeTypes={PREVIEW_TYPES} fitView minZoom={0.1} maxZoom={1}
      nodesDraggable={false} nodesConnectable={false} elementsSelectable={false}
      zoomOnScroll={false} panOnDrag={false} zoomOnDoubleClick={false} preventScrolling={false}
      proOptions={{ hideAttribution: true }} style={{ background: '#0f1823' }} />
  )
}

export function NodePreview({ name, cfg, nodeTypes }) {
  const nodes = useMemo(() => {
    const ins = (cfg.inputs || []).map(i => i?.name).filter(Boolean)
    const outs = (cfg.outputs || []).map(o => o?.name).filter(Boolean)
    const nodeSlots = (cfg.underlying_nodes || []).map(s => (typeof s === 'string' ? { name: s } : s || {}))
    const groupSlots = (cfg.underlying_groups || []).map(s => (typeof s === 'string' ? { name: s } : s || {}))
    const label = name || 'new_node'
    const list = [{
      id: 'nw-preview', type: 'ioNode', position: { x: 0, y: 0 },
      data: {
        label: `${label}_1`, node_type: label, inputs: ins, outputs: outs, is_kwui: !!cfg.kwui,
        // The chips a bound slot shows on the canvas (unbound in a new node: the slot's name).
        underlying_nodes: nodeSlots.filter(s => s.name).map(s => ({ name: s.name, node_id: s.type || 'node' })),
        underlying_groups: groupSlots.filter(s => s.name).map(s => ({ name: s.name, group_id: s.name, label: s.name })),
      },
    }]
    // Like the pipeline view: the bound node / group drawn beside it, inert until activated.
    nodeSlots.filter(s => s.name).forEach((s, i) => {
      const t = nodeTypes.find(n => n.type === s.type)
      list.push({
        id: `nw-slot-node-${i}`, type: 'ioNode', position: { x: 300, y: i * 150 },
        data: { label: s.name, node_type: s.type || 'any node type', inputs: t?.inputs || [], outputs: t?.outputs || [],
          underlyingDisabled: true },
      })
    })
    groupSlots.filter(s => s.name).forEach((s, i) => {
      list.push({ id: `nw-slot-group-${i}`, type: 'slotGroup', position: { x: -280, y: i * 120 },
        data: { label: s.name, address: s.address } })
    })
    return list
  }, [name, cfg, nodeTypes])
  return (
    <div className="nw-preview" data-testid="nw-preview">
      <ReactFlowProvider><PreviewInner nodes={nodes} /></ReactFlowProvider>
    </div>
  )
}

// ── small row editors ───────────────────────────────────────────────────────

function PortRows({ kind, items, onChange, withDefault }) {
  const set = (i, patch) => onChange(items.map((it, j) => (j === i ? { ...it, ...patch } : it)))
  const names = items.map(it => it?.name)
  return (
    <div className="nw-ports">
      <div className="nw-ports-head">
        <span>{kind === 'inputs' ? 'Inputs' : 'Outputs'}</span>
        <button className="btn nw-small-btn" aria-label={`Add ${kind === 'inputs' ? 'input' : 'output'}`}
          onClick={() => {
            const base = kind === 'inputs' ? 'input' : 'output'
            let n = items.length + 1
            while (names.includes(`${base}_${n}`)) n++
            onChange([...items, withDefault ? { name: `${base}_${n}`, type: 'STRING', default: '' } : { name: `${base}_${n}`, type: 'STRING' }])
          }}>+ {kind === 'inputs' ? 'Input' : 'Output'}</button>
      </div>
      {items.length === 0 && <div className="nw-hint">None.</div>}
      {items.map((it, i) => {
        const type = it.type || 'STRING'
        const badName = !/^\w+$/.test(it.name || '') ? 'letters, digits, _' : names.indexOf(it.name) !== i ? 'listed twice' : null
        const badDefault = withDefault ? defaultProblem(type, it.default) : null
        return (
          <div className="nw-port-row" key={i} data-testid={`nw-${kind}-row`}>
            <input className={`nw-port-name ${badName ? 'nw-bad' : ''}`} value={it.name || ''} title={badName || 'name'}
              aria-label={`${kind} ${i + 1} name`} onChange={e => set(i, { name: e.target.value })} />
            <select value={IO_TYPES.includes(type) ? type : type} aria-label={`${kind} ${i + 1} type`}
              onChange={e => {
                const t = e.target.value
                set(i, withDefault ? { type: t, default: t === 'BOOL' ? !!it.default : typedDefault(t, it.default === true ? '' : it.default ?? '') } : { type: t })
              }}>
              {[...new Set([...IO_TYPES, type])].map(t => <option key={t}>{t}</option>)}
            </select>
            {withDefault && (type === 'BOOL'
              ? <label className="nw-bool"><input type="checkbox" checked={!!it.default} aria-label={`${kind} ${i + 1} default`}
                  onChange={e => set(i, { default: e.target.checked })} /> default</label>
              : <input className={`nw-port-default ${badDefault ? 'nw-bad' : ''}`} placeholder="default" title={badDefault || 'default value'}
                  value={it.default === null || it.default === undefined ? '' : String(it.default)} aria-label={`${kind} ${i + 1} default`}
                  onChange={e => set(i, { default: typedDefault(type, e.target.value) })} />)}
            <input className="nw-port-desc" placeholder="description" value={it.description || ''} aria-label={`${kind} ${i + 1} description`}
              onChange={e => set(i, { description: e.target.value })} />
            <button className="btn nw-small-btn" title="Remove" aria-label={`Remove ${kind} ${i + 1}`}
              onClick={() => onChange(items.filter((_, j) => j !== i))}>✕</button>
          </div>
        )
      })}
    </div>
  )
}

function SlotRows({ title, items, onChange, fieldKey, fieldLabel, options, listId }) {
  const rows = items.map(s => (typeof s === 'string' ? { name: s } : { ...s }))
  const set = (i, patch) => onChange(rows.map((r, j) => (j === i ? { ...r, ...patch } : r)))
  return (
    <div className="nw-field">
      <div className="nw-ports-head">
        <span>{title}</span>
        <button className="btn nw-small-btn" aria-label={`Add ${title}`}
          onClick={() => onChange([...rows, { name: `slot_${rows.length + 1}` }])}>+ Slot</button>
      </div>
      <datalist id={listId}>{options.map(o => <option key={o} value={o} />)}</datalist>
      {rows.map((r, i) => (
        <div className="nw-port-row" key={i}>
          <input className={`nw-port-name ${/^\w+$/.test(r.name || '') ? '' : 'nw-bad'}`} value={r.name || ''}
            aria-label={`${title} ${i + 1} name`} onChange={e => set(i, { name: e.target.value })} />
          <input className="nw-port-default" list={listId} placeholder={fieldLabel} value={r[fieldKey] || ''}
            aria-label={`${title} ${i + 1} ${fieldLabel}`} onChange={e => set(i, { [fieldKey]: e.target.value || undefined })} />
          <input className="nw-port-desc" placeholder="description" value={r.description || ''}
            onChange={e => set(i, { description: e.target.value || undefined })} />
          <button className="btn nw-small-btn" title="Remove" onClick={() => onChange(rows.filter((_, j) => j !== i))}>✕</button>
        </div>
      ))}
    </div>
  )
}

// ── the tab ─────────────────────────────────────────────────────────────────

export default function PropertyTab({ mode, name, onName, nameProblem, cfg, setKey, location, dirs, onLocation,
  shared, nodeTypes }) {
  const env = cfg.python_environment || {}
  const setEnv = (k, v) => {
    const next = { ...env }
    if (v === '' || v === undefined) delete next[k]; else next[k] = v
    setKey('python_environment', Object.keys(next).length ? next : undefined)
  }
  const baseTypes = nodeTypes.filter(n => !n.is_group && !n.is_extern).map(n => n.type)
  const groupTypes = nodeTypes.filter(n => n.is_group).map(n => n.type)
  const other = Object.keys(cfg).filter(k => !KNOWN_KEYS.includes(k))
  const dir = dirs.find(d => d.path === location.base_dir)
  return (
    <div className="nw-props">
      <div className="nw-props-top">
        <div className="nw-props-io">
          <PortRows kind="inputs" withDefault items={cfg.inputs || []} onChange={v => setKey('inputs', v)} />
          <PortRows kind="outputs" items={cfg.outputs || []} onChange={v => setKey('outputs', v)} />
        </div>
        <NodePreview name={name} cfg={cfg} nodeTypes={nodeTypes} />
      </div>

      <div className="nw-section-title">Configuration</div>
      <div className="nw-grid">
        <label>Name</label>
        <div>
          <input value={name} readOnly={mode === 'edit'} aria-label="Node name"
            className={nameProblem ? 'nw-bad' : ''} onChange={e => onName(e.target.value)} />
          {mode === 'edit' && <div className="nw-hint">The name is the node type every pipeline refers to — it cannot be changed here.</div>}
          {nameProblem && <div className="nw-hint nw-hint-bad">{nameProblem}</div>}
        </div>

        <label>Location</label>
        {mode === 'create' ? (
          <div className="nw-row">
            <select aria-label="Base-node directory" value={location.base_dir} onChange={e => onLocation({ ...location, base_dir: e.target.value })}>
              {dirs.map(d => <option key={d.path} value={d.path}>{d.kind === 'default' ? 'shared: ' : ''}{d.path}</option>)}
            </select>
            <input aria-label="Category" list="nw-categories" placeholder="category (empty = none)" value={location.category}
              onChange={e => onLocation({ ...location, category: e.target.value })} />
            <datalist id="nw-categories">{(dir?.categories || []).map(c => <option key={c} value={c} />)}</datalist>
          </div>
        ) : (
          <div>
            <div className="nw-path">{location.dir}</div>
            {shared && <div className="nw-hint nw-hint-warn">Shared base-node directory: a change here affects every pipeline on this machine that uses this node.</div>}
          </div>
        )}

        <label>Description</label>
        <textarea rows={2} value={cfg.description || ''} aria-label="Description" onChange={e => setKey('description', e.target.value)} />
        <label>Author</label>
        <input value={cfg.author || ''} aria-label="Author" onChange={e => setKey('author', e.target.value)} />
        <label>Version</label>
        <input value={cfg.version ?? ''} aria-label="Version" onChange={e => setKey('version', e.target.value)} />
        <label>Date</label>
        <input value={cfg.date ?? ''} aria-label="Date" onChange={e => setKey('date', e.target.value)} />

        <label>Web UI (kwui)</label>
        <div>
          <label className="nw-bool"><input type="checkbox" checked={!!cfg.kwui} aria-label="kwui"
            onChange={e => setKey('kwui', e.target.checked ? true : undefined)} /> self.ui panel in a <code>kpl run --kwui</code> workflow (enables the UI layout tab)</label>
          {cfg.kwui && (
            <div className="nw-row">
              <span className="nw-hint">On a crash:</span>
              <select aria-label="on_error" value={cfg.on_error || 'stop'} onChange={e => setKey('on_error', e.target.value === 'stop' ? undefined : e.target.value)}>
                <option value="stop">stop the workflow</option>
                <option value="skip">show it and carry on (skip)</option>
              </select>
            </div>
          )}
        </div>
      </div>

      <SlotRows title="Underlying nodes" items={cfg.underlying_nodes || []} fieldKey="type" fieldLabel="node type"
        options={baseTypes} listId="nw-node-types" onChange={v => setKey('underlying_nodes', v.length ? v : undefined)} />
      <SlotRows title="Underlying groups" items={cfg.underlying_groups || []} fieldKey="address" fieldLabel="group (category/name)"
        options={groupTypes} listId="nw-group-types" onChange={v => setKey('underlying_groups', v.length ? v : undefined)} />

      <div className="nw-section-title">Python environment</div>
      <div className="nw-grid">
        <label>Manager</label>
        <select aria-label="env_manager" value={env.env_manager || ''} onChange={e => setEnv('env_manager', e.target.value || undefined)}>
          {ENV_MANAGERS.map(m => <option key={m} value={m}>{m || 'none (the Python kpl runs in)'}</option>)}
        </select>
        {env.env_manager && (<>
          <label>Env directory</label>
          <input value={env.env_directory || ''} placeholder=".venv" onChange={e => setEnv('env_directory', e.target.value)} />
          <label>Requirements</label>
          <input value={env.requirements || ''} placeholder="requirements.txt" onChange={e => setEnv('requirements', e.target.value)} />
          {['uv', 'conda'].includes(env.env_manager) && (<>
            <label>Python</label>
            <input value={env.python ?? ''} placeholder='e.g. 3.11 (optional)' onChange={e => setEnv('python', e.target.value)} />
          </>)}
        </>)}
      </div>
      {other.length > 0 && (
        <div className="nw-hint">Other settings in node_config.yaml, kept as they are: {other.join(', ')}</div>
      )}
    </div>
  )
}
