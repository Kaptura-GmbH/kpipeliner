import { useState, useMemo } from 'react'

// Exported group components ('groups' / 'groups/<cat>') list after all
// base-node categories.
export function compareCategories(a, b) {
  const ga = a === 'groups' || a.startsWith('groups/')
  const gb = b === 'groups' || b.startsWith('groups/')
  if (ga !== gb) return ga ? 1 : -1
  return a.localeCompare(b)
}

export default function ComponentPanel({ nodeTypes, onAddNode, onEditBaseNode }) {
  const [search, setSearch] = useState('')
  // Right-click on a base node type: {x, y, type} — "Edit base node" opens the base node window.
  const [menu, setMenu] = useState(null)
  const [collapsed, setCollapsed] = useState({})

  const filtered = useMemo(() => {
    const q = search.toLowerCase()
    return nodeTypes.filter(n =>
      !q || n.type.toLowerCase().includes(q) || n.description?.toLowerCase().includes(q)
    )
  }, [nodeTypes, search])

  const byCategory = useMemo(() => {
    const map = {}
    filtered.forEach(n => {
      const cat = n.category || 'General'
      if (!map[cat]) map[cat] = []
      map[cat].push(n)
    })
    return map
  }, [filtered])

  function handleDragStart(e, type) {
    e.dataTransfer.setData('application/kpipeliner-node-type', type)
    e.dataTransfer.effectAllowed = 'copy'
  }

  return (
    <>
      <div className="panel-header">Components</div>
      <input
        className="comp-search"
        placeholder="Search nodes..."
        value={search}
        onChange={e => setSearch(e.target.value)}
      />
      {Object.entries(byCategory).sort(([a], [b]) => compareCategories(a, b)).map(([cat, nodes]) => (
        <div key={cat} className="comp-category">
          <div
            className="comp-category-header"
            onClick={() => setCollapsed(prev => ({ ...prev, [cat]: !prev[cat] }))}
          >
            <span>{collapsed[cat] ? '▶' : '▼'}</span>
            {cat}
            <span style={{ marginLeft: 'auto', color: '#4a5568' }}>{nodes.length}</span>
          </div>
          {!collapsed[cat] && nodes.map(n => (
            <div
              key={n.type}
              className="comp-node-item"
              title={n.description}
              draggable
              onDragStart={e => handleDragStart(e, n.type)}
              onClick={() => onAddNode(n.type)}
              onContextMenu={e => {
                if (n.is_group || n.is_extern || !onEditBaseNode) return
                e.preventDefault()
                setMenu({ x: e.clientX, y: e.clientY, type: n.type })
              }}
            >
              <span className="node-icon">{n.is_group ? '⊞' : n.is_extern ? '❖' : '◈'}</span>
              {n.is_extern ? n.extern_name : n.type}
              {n.is_extern && (
                <span className="comp-extern-value" title={`extern.${n.extern_name} = ${n.value ?? ''}`}>{String(n.value ?? '')}</span>
              )}
              {n.kwui && (
                <span className="comp-kwui-badge" title="kwui-enabled: builds a web UI via self.ui in a `kpl run --kwui` run">
                  UI
                </span>
              )}
            </div>
          ))}
        </div>
      ))}
      {menu && (
        <>
          <div style={{ position: 'fixed', inset: 0, zIndex: 9997 }} onClick={() => setMenu(null)}
            onContextMenu={e => { e.preventDefault(); setMenu(null) }} />
          <div className="ctx-menu" style={{ top: menu.y, left: menu.x, zIndex: 9998 }}>
            <div className="ctx-menu-label">{menu.type}</div>
            <div className="ctx-menu-item" onClick={() => { onEditBaseNode(menu.type); setMenu(null) }}>✎ Edit base node</div>
          </div>
        </>
      )}
      {Object.keys(byCategory).length === 0 && (
        <div style={{ padding: '16px', fontSize: '12px', color: '#718096' }}>
          {nodeTypes.length === 0 ? 'No node types installed.' : 'No results.'}
        </div>
      )}
    </>
  )
}
