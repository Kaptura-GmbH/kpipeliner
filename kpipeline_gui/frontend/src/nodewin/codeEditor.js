// The base node window's code editor: CodeMirror 6 (MIT, ~0.5 MB built — chosen over Monaco, which
// shipped ~4.7 MB plus an 84 MB npm package). Loaded only when the window opens (own chunk).
// VS Code "Dark+" colours, Python, 4-space indent, Tab / Shift+Tab, Ctrl+S, search, bracket matching,
// and completion of the kpipeliner API next to CodeMirror's own Python completion (locals, builtins).
import { EditorView, basicSetup } from 'codemirror'
import { keymap } from '@codemirror/view'
import { EditorState } from '@codemirror/state'
import { indentWithTab } from '@codemirror/commands'
import { indentUnit, syntaxHighlighting, HighlightStyle } from '@codemirror/language'
import { snippetCompletion } from '@codemirror/autocomplete'
import { python, pythonLanguage } from '@codemirror/lang-python'
import { tags as t } from '@lezer/highlight'

// What the completion offers; the Script tab keeps it current (the node's own inputs/outputs/slots
// change while the window is open, the API list is read from the server's real classes).
export const completionContext = {
  api: { self: [], ui: [], ref: [] },
  inputs: [], outputs: [], nodeSlots: [], groupSlots: [], externs: [],
}

// ── VS Code Dark+ ───────────────────────────────────────────────────────────
const darkPlus = EditorView.theme({
  '&': { color: '#d4d4d4', backgroundColor: '#1e1e1e', height: '100%', fontSize: '13px' },
  '.cm-scroller': { fontFamily: "Consolas, 'Courier New', ui-monospace, monospace", lineHeight: '19px' },
  '.cm-content': { caretColor: '#aeafad' },
  '.cm-cursor, .cm-dropCursor': { borderLeftColor: '#aeafad' },
  '&.cm-focused .cm-selectionBackground, .cm-selectionBackground, ::selection': { backgroundColor: '#264f78' },
  '.cm-activeLine': { backgroundColor: '#ffffff0a' },
  '.cm-selectionMatch': { backgroundColor: '#add6ff26' },
  '.cm-matchingBracket, .cm-nonmatchingBracket': { backgroundColor: '#0064001a', outline: '1px solid #888' },
  '.cm-gutters': { backgroundColor: '#1e1e1e', color: '#858585', border: 'none' },
  '.cm-activeLineGutter': { backgroundColor: 'transparent', color: '#c6c6c6' },
  '.cm-foldPlaceholder': { backgroundColor: 'transparent', border: 'none', color: '#858585' },
  '.cm-panels': { backgroundColor: '#252526', color: '#cccccc' },
  '.cm-panels input, .cm-panels button': { color: '#cccccc' },
  '.cm-searchMatch': { backgroundColor: '#623315', outline: '1px solid #9e6a03' },
  '.cm-tooltip': { backgroundColor: '#252526', color: '#cccccc', border: '1px solid #454545' },
  '.cm-tooltip-autocomplete > ul > li': { padding: '1px 6px' },
  '.cm-tooltip-autocomplete > ul > li[aria-selected]': { backgroundColor: '#04395e', color: '#ffffff' },
  '.cm-completionDetail': { color: '#9d9d9d', marginLeft: '0.8em', fontStyle: 'normal' },
  '.cm-completionInfo': { maxWidth: '480px', whiteSpace: 'pre-wrap' },
}, { dark: true })

const darkPlusColors = HighlightStyle.define([
  { tag: [t.keyword, t.definitionKeyword, t.self, t.bool, t.null], color: '#569cd6' },
  { tag: [t.controlKeyword, t.moduleKeyword, t.operatorKeyword], color: '#c586c0' },
  { tag: [t.string, t.special(t.string)], color: '#ce9178' },
  { tag: t.comment, color: '#6a9955' },
  { tag: t.number, color: '#b5cea8' },
  { tag: [t.function(t.variableName), t.function(t.propertyName), t.function(t.definition(t.variableName))], color: '#dcdcaa' },
  { tag: [t.className, t.definition(t.className), t.typeName], color: '#4ec9b0' },
  { tag: [t.variableName, t.propertyName, t.definition(t.variableName)], color: '#9cdcfe' },
  { tag: t.meta, color: '#dcdcaa' },
  { tag: t.escape, color: '#d7ba7d' },
  { tag: [t.operator, t.punctuation, t.paren, t.squareBracket, t.brace], color: '#d4d4d4' },
  { tag: t.invalid, color: '#f44747' },
])

// ── kpipeliner completion ───────────────────────────────────────────────────
function apiOptions(list) {
  return list.map(it => {
    const base = { label: it.name, detail: it.signature || '', info: it.doc || undefined,
      type: it.kind === 'method' ? 'method' : it.kind === 'widget' ? 'function' : 'property' }
    return it.kind === 'property' ? base : snippetCompletion(`${it.name}(\${})`, base)
  })
}
const names = (list, detail) => list.map(n => ({ label: n, detail, type: 'variable' }))

function kplCompletion(ctx) {
  const line = ctx.state.doc.lineAt(ctx.pos)
  const before = line.text.slice(0, ctx.pos - line.from)
  const word = ctx.matchBefore(/\w*/)
  const from = word ? word.from : ctx.pos
  const c = completionContext
  const result = options => (options.length ? { from, options, validFor: /^\w*$/ } : null)
  // a name inside quotes: self.inputs['…  self.outputs['…  self.save_output('…  self.nodes['…  self.extern['…
  if (/self\.inputs\[\s*['"]\w*$/.test(before)) return result(names(c.inputs, 'input of this node'))
  if (/(self\.outputs\[\s*|self\.save_output\(\s*|self\.get_output_value\(\s*)['"]\w*$/.test(before))
    return result(names(c.outputs, 'output of this node'))
  if (/self\.nodes\[\s*['"]\w*$/.test(before)) return result(names(c.nodeSlots, 'underlying node slot'))
  if (/self\.groups\[\s*['"]\w*$/.test(before)) return result(names(c.groupSlots, 'underlying group slot'))
  if (/self\.extern\[\s*['"]\w*$/.test(before)) return result(names(c.externs, 'extern of this pipeline'))
  // members
  if (/self\.inputs\[\s*['"]\w+['"]\s*\]\.\w*$/.test(before)) {
    return result([{ label: 'value', type: 'property', detail: "the input's value" },
      { label: 'source_node', type: 'property', detail: 'set when the input is wired (nodes.X.Y)' }])
  }
  if (/self\.(nodes|groups)\[\s*['"]\w+['"]\s*\]\.\w*$/.test(before)) return result(apiOptions(c.api.ref))
  if (/self\.ui\.\w*$/.test(before)) return result(apiOptions(c.api.ui))
  if (/(^|[^\w.])self\.\w*$/.test(before)) return result(apiOptions(c.api.self))
  return null
}

// ── the editor ──────────────────────────────────────────────────────────────
export function createEditor(parent, doc, { onChange, onSave }) {
  const view = new EditorView({
    parent,
    state: EditorState.create({
      doc,
      extensions: [
        basicSetup,
        keymap.of([indentWithTab, { key: 'Mod-s', preventDefault: true, run: () => { onSave?.(); return true } }]),
        EditorState.tabSize.of(4),
        indentUnit.of('    '),
        python(),
        pythonLanguage.data.of({ autocomplete: kplCompletion }),
        darkPlus,
        syntaxHighlighting(darkPlusColors),
        EditorView.updateListener.of(u => { if (u.docChanged) onChange?.(u.state.doc.toString()) }),
      ],
    }),
  })
  return view
}

// Replace the whole text (loaded after the editor started) without adding an undo step the user did not make.
export function setText(view, text) {
  if (view.state.doc.toString() !== text) {
    view.dispatch({ changes: { from: 0, to: view.state.doc.length, insert: text } })
  }
}
