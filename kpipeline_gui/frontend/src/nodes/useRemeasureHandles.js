import { useEffect, useRef } from 'react'
import { useUpdateNodeInternals } from 'reactflow'

// React Flow (v11) records where a node's handles are only when the node first renders or
// changes SIZE. A handle that appears later without a size change — a jump port revealed on
// hover / during a jump drag, a new or renamed group port, the handles of a folded group — is
// missing from that record, so an edge to it is saved but NOT drawn until the page is reloaded
// (or, when the node has exactly one other handle of that kind, drawn to THAT handle instead:
// React Flow falls back to a node's only handle). Re-measure the node whenever the set of
// handles it renders changes. `handleKey` = a string naming every handle currently rendered.
// The first render is skipped: React Flow measures a new node by itself (and a call per node
// on load would only slow down opening a big pipeline).
export default function useRemeasureHandles(id, handleKey) {
  const updateNodeInternals = useUpdateNodeInternals()
  const previous = useRef(handleKey)
  useEffect(() => {
    if (previous.current === handleKey) return
    previous.current = handleKey
    updateNodeInternals(id)
  }, [id, handleKey, updateNodeInternals])
}
