// kwebui's layout designer for this node, shown INSIDE the window. It runs on its own port, but
// the frame talks only to the GUI server, which forwards (node_editor.py): the browser needs to
// reach nothing but the GUI's port. The designer edits a draft of ui.layout.json — Save puts it
// into the node, Cancel leaves the node's layout as it was.
export default function LayoutTab({ session, starting, error, onRetry }) {
  if (error) {
    return (
      <div className="nw-layout-msg">
        <div className="nw-msg nw-msg-error">{error}</div>
        <button className="btn" onClick={onRetry}>Try again</button>
      </div>
    )
  }
  if (starting || !session) return <div className="nw-layout-msg">Starting the layout designer…</div>
  return (
    <div className="nw-layout">
      <div className="nw-script-hint">
        Right-click the page to add a widget · changes are kept in a draft until you press <b>Save</b>
      </div>
      <iframe className="nw-layout-frame" src={session.url} title="UI layout designer" data-testid="nw-layout-frame" />
    </div>
  )
}
