import { memo } from 'react'
import { Handle, Position } from 'reactflow'
import './ExternNode.css'
import { handleVars } from './IONode.jsx'

// An extern (extern/<name>.yaml) placed on the canvas: a value source, nothing runs for it.
// Its single output `value` wires into node inputs (also through group ports); the server
// saves such an input as `extern.<name>`, and the runner gives the node the extern's CURRENT
// value when it runs. The value is edited in the Properties panel (this node or the pipeline's).
const ExternNode = memo(function ExternNode({ id, data, selected }) {
  const value = data.value
  const shown = value === null || value === undefined ? '' : String(value)
  const connected = (data.connectedHandles || []).includes('src:value')
  return (
    <div className={`extern-node ${selected ? 'extern-node-selected' : ''} ${data.missing ? 'extern-node-missing' : ''}`}
      title={data.missing ? `extern/${data.extern_name}.yaml does not exist (deleted?)` : `extern.${data.extern_name} = ${shown}`}>
      <div className="extern-node-header">
        <span className="extern-node-tag">extern</span>
        <span className="extern-node-name">{data.extern_name}</span>
      </div>
      <div className="extern-node-body">
        <span className="extern-node-value">{data.missing ? 'missing' : (shown || '(empty)')}</span>
        {/* Like a node's output: a click selects every link on it (GraphPanel handleHandleClick),
            and its colour / hidden-link ring / selection glow come from the same handleVars. */}
        <Handle type="source" position={Position.Right} id="value"
          className={`io-handle io-handle-right ${connected ? 'io-handle-connected' : ''}`}
          style={handleVars(data, 'src:value')}
          onClick={e => { e.stopPropagation(); data.onHandleClick?.(id, 'src', 'value') }} />
      </div>
    </div>
  )
})

export default ExternNode
