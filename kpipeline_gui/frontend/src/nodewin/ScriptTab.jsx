import { useEffect, useRef, useState } from 'react'

// node.py in CodeMirror 6 (codeEditor.js): VS Code Dark+ colours, Python, Tab / Shift+Tab indent,
// completion of the kpipeliner API ("self." — read from the real KNode classes by the server) plus
// this node's own input/output/slot names and the pipeline's externs. Ctrl+S saves the whole window.
export default function ScriptTab({ value, onChange, context, onSaveKey, visible }) {
  const host = useRef(null)
  const view = useRef(null)
  const mod = useRef(null)
  const [error, setError] = useState(null)
  const latest = useRef({ onChange, onSaveKey, context, value })
  latest.current = { onChange, onSaveKey, context, value }

  useEffect(() => {
    let disposed = false
    import('./codeEditor.js').then(m => {
      if (disposed || !host.current) return
      mod.current = m
      Object.assign(m.completionContext, latest.current.context)
      const v = m.createEditor(host.current, latest.current.value, {
        onChange: text => latest.current.onChange(text),
        onSave: () => latest.current.onSaveKey?.(),
      })
      view.current = v
      // For tests / debugging only: a small handle on the editor.
      window.__kplScriptEditor = {
        view: v,
        getValue: () => v.state.doc.toString(),
        setValue: text => m.setText(v, text),
        line: n => v.state.doc.line(n).text,
        lineCount: () => v.state.doc.lines,
        cursorLine: () => v.state.doc.lineAt(v.state.selection.main.head).text,
        cursorTo: (lineNo, col) => { const l = v.state.doc.line(lineNo); v.dispatch({ selection: { anchor: Math.min(l.from + col, l.to) } }); v.focus() },
        cursorToEnd: () => { v.dispatch({ selection: { anchor: v.state.doc.length } }); v.focus() },
      }
    }).catch(e => setError(String(e?.message || e)))
    return () => {
      disposed = true
      view.current?.destroy()
      view.current = null
      window.__kplScriptEditor = undefined
    }
  }, [])

  // The value can also change from outside (loaded after the editor started).
  useEffect(() => { if (view.current && mod.current) mod.current.setText(view.current, value) }, [value])

  useEffect(() => { if (mod.current) Object.assign(mod.current.completionContext, context) }, [context])

  useEffect(() => { if (visible) view.current?.requestMeasure() }, [visible])

  return (
    <div className="nw-script">
      {error && <div className="nw-msg nw-msg-error">The code editor could not be loaded: {error}</div>}
      <div className="nw-script-host" ref={host} data-testid="nw-script-editor" />
      <div className="nw-script-hint">
        Tab / Shift+Tab indent · Ctrl+Space or <code>self.</code> for the kpipeliner API · Ctrl+F search · Ctrl+S saves the node
      </div>
    </div>
  )
}
