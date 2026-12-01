"""Base node window (GUI): read, create and save a base node type, and serve kwebui's layout
designer THROUGH the GUI server.

Everything here is new and additive — the runner, `kpl` and the existing endpoints are untouched.

* /api/base-node/...        read / create / save a node type (node_config.yaml, node.py, ui.layout.json)
* /api/base-node/api        what the Script tab's completion offers (read from the real classes)
* /api/base-node/layout/... the layout designer of the UI layout tab

The layout designer (`kpl kwui design --layout <draft>`) runs on a port of its own, bound to
127.0.0.1 only. The browser may not be able to reach any port but the GUI's, so the GUI server
forwards to it under /api/base-node/layout/<sid>/ (HTTP and the WebSocket). kwebui writes
ABSOLUTE paths (/static, /ws, /_edit, /media, /upload, /themes): the HTML is rewritten and a small
script injected before kwebui's own scripts sends fetch/XHR/WebSocket and src/href to the prefix;
image sources in WebSocket messages are rewritten too. The designer edits a DRAFT copy of the
layout (kwebui saves on every change), so only Save copies it into the node — Cancel changes nothing.
"""
import asyncio
import datetime
import http.client
import inspect
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time

import websockets
from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import JSONResponse, Response

from kpipeline.src import kyaml
from kpipeline.src.kbase_nodes import (
    NO_CATEGORY, get_default_base_nodes_dir, resolve_base_nodes_dirs, scan_base_nodes)
from kpipeline.src.kpaths import PIPELINER_DIR, config_dir, kpl_command

NAME_RE = re.compile(r'^\w+$')
CATEGORY_RE = re.compile(r'^[A-Za-z0-9][\w\-]*$')
LAYOUT_FILE = 'ui.layout.json'        # = kwui.LAYOUT_FILE (not imported: kwui pulls in more)
CONFIG_FILE = 'node_config.yaml'
SCRIPT_FILE = 'node.py'
LAYOUT_PREFIX = '/api/base-node/layout'
_FIRST_DESIGN_PORT = 8851             # clear of the GUI (8601+), kwui runs (8701+), Edit UI (8801+)


# ── base-node dirs of the pipeline ──────────────────────────────────────────

def _pipeline_cfg(workdir):
    try:
        with open(os.path.join(workdir, 'graph_config.yaml')) as f:
            return kyaml.load(f) or {}
    except Exception:
        return {}


def base_dirs(workdir):
    """[{path, kind: custom|default}] — the pipeline's effective base-node dirs, in the order
    node types are looked up (custom first). Same resolution as KGraph.get_base_nodes_dirs."""
    cfg = _pipeline_cfg(workdir)
    load_default = cfg.get('load_default_base_nodes_dir', True) is not False
    dirs = resolve_base_nodes_dirs(config_dir(), load_default=load_default,
                                   custom_dirs=cfg.get('custom_base_nodes_dirs') or [],
                                   pipeline_dir=workdir)
    default = os.path.normpath(get_default_base_nodes_dir(config_dir()))
    return [{'path': d, 'kind': 'default' if os.path.normpath(d) == default else 'custom'} for d in dirs]


def _categories(base_dir):
    """Category sub-directories of a base-nodes dir (a dir that is not itself a node)."""
    out = []
    if os.path.isdir(base_dir):
        for entry in sorted(os.listdir(base_dir)):
            p = os.path.join(base_dir, entry)
            if entry[:1] in '_.' or not os.path.isdir(p) or os.path.isfile(os.path.join(p, CONFIG_FILE)):
                continue
            out.append(entry)
    return out


def _find_type(workdir, name):
    """(node dir, base dir it lives in) of node type `name` for this pipeline, or (None, None)."""
    dirs = [d['path'] for d in base_dirs(workdir)]
    info = scan_base_nodes(dirs).get(name)
    if not info:
        return None, None
    node_dir = os.path.normpath(info['dir'])
    for d in dirs:
        if node_dir.startswith(os.path.normpath(d) + os.sep):
            return node_dir, d
    return node_dir, os.path.dirname(node_dir)


# ── validation / writing ────────────────────────────────────────────────────

def check_config(cfg):
    """None when `cfg` can be written as node_config.yaml, else a message for the user."""
    if not isinstance(cfg, dict):
        return 'The node configuration must be a mapping.'
    for key in ('inputs', 'outputs'):
        items = cfg.get(key)
        if items is None:
            continue
        if not isinstance(items, list):
            return f'{key} must be a list.'
        seen = set()
        for it in items:
            name = it.get('name') if isinstance(it, dict) else None
            if not isinstance(name, str) or not NAME_RE.match(name):
                return f'{key[:-1].capitalize()} name {name!r}: use letters, digits and _ only.'
            if name in seen:
                return f'{key[:-1].capitalize()} {name!r} is listed twice.'
            seen.add(name)
    for key in ('underlying_nodes', 'underlying_groups'):
        items = cfg.get(key)
        if items is None:
            continue
        if not isinstance(items, list):
            return f'{key} must be a list.'
        seen = set()
        for it in items:
            name = it.get('name') if isinstance(it, dict) else it
            if not isinstance(name, str) or not NAME_RE.match(name):
                return f'{key} slot name {name!r}: use letters, digits and _ only.'
            if name in seen:
                return f'{key} slot {name!r} is listed twice.'
            seen.add(name)
    env = cfg.get('python_environment')
    if env is not None and not isinstance(env, dict):
        return 'python_environment must be a mapping.'
    return None


def _write_text_atomic(path, text):
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(text)
    if os.path.exists(path):
        try:
            shutil.copymode(path, tmp)
        except OSError:
            pass
    os.replace(tmp, path)


def _read(path):
    try:
        with open(path, encoding='utf-8') as f:
            return f.read()
    except OSError:
        return None


def new_node_defaults():
    """What the window starts from for a NEW node: the same files `kpl base_node create` copies.
    The template's node.py reads input `input_param` and saves output `result`, so the new
    node declares exactly those — it runs as created."""
    script = _read(os.path.join(PIPELINER_DIR, 'kpipeline', 'templates', 'node_template.py')) or ''
    cfg = {
        'author': '', 'date': datetime.date.today().isoformat(), 'version': '1.0', 'description': '',
        'inputs': [{'name': 'input_param', 'type': 'STRING', 'default': '', 'description': ''}],
        'outputs': [{'name': 'result', 'type': 'STRING'}],
    }
    return {'config': cfg, 'script': script}


# ── completion data for the Script tab ──────────────────────────────────────

# Attributes KNode sets at run time (not visible on the class) — documented like node_template.py.
_SELF_ATTRS = [
    ('inputs', "dict of the node's inputs: self.inputs['name'].value"),
    ('outputs', "dict of the node's declared outputs"),
    ('output_dir', 'directory for this node\'s output files (cache/<uuid>/<node>)'),
    ('data_dir', "the pipeline's shared data directory"),
    ('cache_dir', "the pipeline's cache directory"),
    ('uuid', 'pipeline uuid (extern/uuid.yaml) — names the cache folder'),
    ('name', 'this node instance\'s name in the pipeline'),
    ('node_dir', 'directory of this node type (where node.py lives)'),
    ('extern', "the pipeline's externs: self.extern['name'] (extern/<name>.yaml)"),
    ('ui', 'kwui panel of this node (kwui: true) — None without kwui'),
    ('nodes', "underlying node slots: self.nodes['slot'].run() / .inputs / .outputs"),
    ('groups', "underlying group slots: self.groups['slot'].run() / .inputs / .outputs"),
]


def _members(cls, skip=()):
    out = []
    for name, fn in inspect.getmembers(cls, predicate=inspect.isfunction):
        if name.startswith('_') or name in skip:
            continue
        try:
            sig = str(inspect.signature(fn)).replace('(self, ', '(').replace('(self)', '()')
        except (TypeError, ValueError):
            sig = '(...)'
        doc = (inspect.getdoc(fn) or '').strip().split('\n\n')[0]
        out.append({'name': name, 'kind': 'method', 'signature': sig, 'doc': doc})
    return out


_api_cache = {}


def completion_api():
    """{self, ui, ref}: completion entries read from the real classes (KNode, UIProxy,
    NodeRef/GroupRef) + kwebui's widget factories for self.ui.<widget>(...) when kwebui is here."""
    if _api_cache:
        return _api_cache
    from kpipeline.src import knode, kwui
    self_items = _members(knode.KNode, skip=('execute', 'install_env', 'get_output_value'))
    self_items += [{'name': n, 'kind': 'property', 'signature': '', 'doc': d} for n, d in _SELF_ATTRS]
    ui_items = _members(kwui.UIProxy)
    try:
        from kwebui.registry import WidgetRegistry
        reg = WidgetRegistry()
        reg.discover()
        for wname in reg.names():
            plugin = reg.get(wname)
            try:
                sig = str(inspect.signature(plugin.create)).replace('(widget_id: \'str\', ', '(') \
                    .replace('(widget_id: str, ', '(').replace('(widget_id, ', '(')
            except (TypeError, ValueError):
                sig = '(...)'
            ui_items.append({'name': wname, 'kind': 'widget', 'signature': sig,
                             'doc': (inspect.getdoc(plugin) or '').strip()[:400]})
    except Exception:
        pass   # no kwebui in this environment: only the UIProxy methods
    ref_items = _members(knode.NodeRef) + [
        {'name': 'inputs', 'kind': 'property', 'signature': '', 'doc': 'staged one-off input values'},
        {'name': 'outputs', 'kind': 'property', 'signature': '', 'doc': 'outputs of the last run (from cache)'}]
    _api_cache.update({'self': self_items, 'ui': ui_items, 'ref': ref_items})
    return _api_cache


# ── layout designer sessions + the bridge ───────────────────────────────────

_sessions = {}            # sid -> {'proc', 'port', 'draft', 'tail', 'node_type'}
_sessions_lock = threading.Lock()
_draft_root = None


def _port_open(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=0.3):
            return True
    except OSError:
        return False


def stop_layout_sessions():
    """Stop every designer this module started (GUI server shutdown)."""
    for s in list(_sessions.values()):
        if s['proc'].poll() is None:
            s['proc'].terminate()


def _start_session(workdir, node_type, find_free_port):
    global _draft_root
    if _draft_root is None:
        _draft_root = tempfile.mkdtemp(prefix='kpl-layout-drafts-')
    sid = secrets.token_urlsafe(12)
    draft_dir = os.path.join(_draft_root, sid)
    os.makedirs(draft_dir)
    draft = os.path.join(draft_dir, LAYOUT_FILE)
    if node_type:
        node_dir, _ = _find_type(workdir, node_type)
        src = os.path.join(node_dir, LAYOUT_FILE) if node_dir else None
        if src and os.path.isfile(src):
            shutil.copy2(src, draft)
    port = find_free_port('127.0.0.1', _FIRST_DESIGN_PORT)
    if port is None:
        return {'ok': False, 'error': 'No free port for the layout designer.'}
    cmd = kpl_command() + ['kwui', 'design', '--layout', draft, '--no-browser',
                           '--host', '127.0.0.1', '--port', str(port)]
    proc = subprocess.Popen(cmd, cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, env=dict(os.environ, PYTHONUNBUFFERED='1'))
    tail = []

    def pump():
        for line in proc.stdout:
            tail.append(line.rstrip())
            del tail[:-20]

    threading.Thread(target=pump, daemon=True).start()
    with _sessions_lock:
        _sessions[sid] = {'proc': proc, 'port': port, 'draft': draft, 'tail': tail, 'node_type': node_type}
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if _port_open(port):
            return {'ok': True, 'sid': sid, 'url': f'{LAYOUT_PREFIX}/{sid}/'}
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    if proc.poll() is None:
        proc.terminate()
    return {'ok': False, 'error': ' '.join(tail[-3:]) or 'The layout designer did not start.'}


def _shim(prefix):
    """Injected FIRST in the designer's <head>: kwebui's absolute paths -> the bridge prefix."""
    return """<script>(function(){var P=%s;
function fix(u){return (typeof u==='string'&&u.charAt(0)==='/'&&u.charAt(1)!=='/'&&u.indexOf(P+'/')!==0)?P+u:u}
var F=window.fetch;window.fetch=function(i,o){return F.call(this,typeof i==='string'?fix(i):i,o)};
var X=XMLHttpRequest.prototype.open;XMLHttpRequest.prototype.open=function(m,u){arguments[1]=fix(u);return X.apply(this,arguments)};
var W=window.WebSocket;function KW(u,p){try{var x=new URL(u,location.href);if(x.host===location.host&&x.pathname.indexOf(P+'/')!==0)x.pathname=P+x.pathname;u=x.toString()}catch(e){}return p===undefined?new W(u):new W(u,p)}
KW.prototype=W.prototype;['CONNECTING','OPEN','CLOSING','CLOSED'].forEach(function(k){KW[k]=W[k]});window.WebSocket=KW;
function fixEl(el){['src','href'].forEach(function(a){var v=el.getAttribute&&el.getAttribute(a);var f=fix(v);if(v&&f!==v)el.setAttribute(a,f)})}
new MutationObserver(function(ms){ms.forEach(function(m){var ns=m.type==='attributes'?[m.target]:Array.prototype.slice.call(m.addedNodes);
ns.forEach(function(n){if(n.nodeType!==1)return;fixEl(n);n.querySelectorAll('[src],[href]').forEach(fixEl)})})})
.observe(document.documentElement,{subtree:true,childList:true,attributes:true,attributeFilter:['src','href']});
})();</script>""" % json.dumps(prefix)


def _forward(port, method, path, query, body, ctype):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
    try:
        conn.request(method, '/' + path + (('?' + query) if query else ''), body=body,
                     headers={'Content-Type': ctype} if ctype else {})
        r = conn.getresponse()
        return r.status, r.getheader('Content-Type') or '', r.read()
    finally:
        conn.close()


# ── router ──────────────────────────────────────────────────────────────────

def build_router(get_workdir, find_free_port):
    router = APIRouter()

    def err(msg, code=400):
        return JSONResponse({'ok': False, 'msg': msg}, status_code=code)

    @router.get('/api/base-node/dirs')
    def get_dirs():
        dirs = base_dirs(get_workdir())
        for d in dirs:
            d['exists'] = os.path.isdir(d['path'])
            d['categories'] = _categories(d['path'])
        return JSONResponse({'ok': True, 'dirs': dirs, 'no_category': NO_CATEGORY})

    @router.get('/api/base-node/new')
    def get_new():
        return JSONResponse({'ok': True, **new_node_defaults()})

    @router.get('/api/base-node/api')
    def get_api():
        return JSONResponse({'ok': True, **completion_api()})

    @router.get('/api/base-node/type/{name}')
    def get_type(name: str):
        if not NAME_RE.match(name):
            return err(f'Invalid node type {name!r}.')
        node_dir, base = _find_type(get_workdir(), name)
        if not node_dir:
            return err(f'Node type {name!r} not found in this pipeline\'s base-node dirs.', 404)
        text = _read(os.path.join(node_dir, CONFIG_FILE)) or ''
        try:
            cfg = kyaml.load(text) or {}
        except Exception as e:
            return err(f'{CONFIG_FILE} of {name!r} cannot be read: {e}')
        rel = os.path.relpath(node_dir, base)
        category = os.path.dirname(rel) or ''
        default = os.path.normpath(get_default_base_nodes_dir(config_dir()))
        return JSONResponse({
            'ok': True, 'name': name, 'dir': node_dir, 'base_dir': base, 'category': category,
            'shared': os.path.normpath(base) == default,
            'config': cfg if isinstance(cfg, dict) else {},
            'script': _read(os.path.join(node_dir, SCRIPT_FILE)) or '',
            'has_layout': os.path.isfile(os.path.join(node_dir, LAYOUT_FILE)),
        })

    def _take_layout(sid, node_dir, cfg):
        """Copy a layout session's draft into the node (only with kwui: true and a draft)."""
        if not sid or not cfg.get('kwui'):
            return False
        s = _sessions.get(sid)
        if not s or not os.path.isfile(s['draft']):
            return False
        text = _read(s['draft'])
        if text is None or text == _read(os.path.join(node_dir, LAYOUT_FILE)):
            return False
        _write_text_atomic(os.path.join(node_dir, LAYOUT_FILE), text)
        return True

    @router.post('/api/base-node/create')
    async def create(body: dict):
        workdir = get_workdir()
        name = str(body.get('name') or '').strip()
        base = str(body.get('base_dir') or '')
        category = str(body.get('category') or '').strip()
        cfg = body.get('config')
        script = body.get('script')
        if not NAME_RE.match(name):
            return err('Node name: use letters, digits and _ only.')
        if category and (category == NO_CATEGORY or not CATEGORY_RE.match(category)):
            return err('Category: letters, digits, _ and - only (not starting with _ or -).')
        allowed = {os.path.normpath(d['path']) for d in base_dirs(workdir)}
        if os.path.normpath(base) not in allowed:
            return err('Pick one of this pipeline\'s base-node directories.')
        problem = check_config(cfg)
        if problem:
            return err(problem)
        if not isinstance(script, str):
            return err('The script is missing.')
        existing, _ = _find_type(workdir, name)
        if existing:
            return err(f'A node type named {name!r} already exists ({existing}). Pick another name.', 409)
        parent = os.path.join(base, category) if category else base
        target = os.path.join(parent, name)
        if os.path.exists(target):
            return err(f'{target} already exists. Pick another name.', 409)
        os.makedirs(parent, exist_ok=True)
        # Build it next to its final place, then one rename: never a half-written node type.
        tmp = tempfile.mkdtemp(prefix=f'.{name}.', dir=parent)
        _write_text_atomic(os.path.join(tmp, CONFIG_FILE), kyaml.dump(cfg))
        _write_text_atomic(os.path.join(tmp, SCRIPT_FILE), script)
        _take_layout(body.get('layout_session'), tmp, cfg)
        os.rename(tmp, target)
        return JSONResponse({'ok': True, 'name': name, 'dir': target})

    @router.post('/api/base-node/save/{name}')
    async def save(name: str, body: dict):
        if not NAME_RE.match(name):
            return err(f'Invalid node type {name!r}.')
        node_dir, _ = _find_type(get_workdir(), name)
        if not node_dir:
            return err(f'Node type {name!r} not found.', 404)
        cfg = body.get('config')
        script = body.get('script')
        problem = check_config(cfg)
        if problem:
            return err(problem)
        cfg_path = os.path.join(node_dir, CONFIG_FILE)
        old_text = _read(cfg_path) or ''
        try:
            old_cfg = kyaml.load(old_text) or {}
        except Exception:
            old_cfg = None
        # Only the changed top-level keys are rewritten: comments and order stay.
        how = kyaml.save_preserving(cfg_path, cfg, old_text=old_text, old_cfg=old_cfg)
        changed = [] if how == 'unchanged' else [CONFIG_FILE]
        if isinstance(script, str) and script != _read(os.path.join(node_dir, SCRIPT_FILE)):
            _write_text_atomic(os.path.join(node_dir, SCRIPT_FILE), script)
            changed.append(SCRIPT_FILE)
        if _take_layout(body.get('layout_session'), node_dir, cfg):
            changed.append(LAYOUT_FILE)
        return JSONResponse({'ok': True, 'name': name, 'dir': node_dir, 'changed': changed})

    @router.post('/api/base-node/layout-session')
    async def start_layout(body: dict):
        node_type = body.get('node_type') or None
        if node_type is not None and not NAME_RE.match(str(node_type)):
            return err('Invalid node type.')
        try:
            import importlib.util
            if importlib.util.find_spec('kwebui.editor') is None:
                raise ImportError
        except (ImportError, ValueError):
            return err('The layout designer needs kwebui >= 1.0.0: uv pip install -U "kpipeliner[kwui]"')
        result = await asyncio.to_thread(_start_session, get_workdir(), node_type, find_free_port)
        return JSONResponse(result, status_code=200 if result.get('ok') else 500)

    @router.delete('/api/base-node/layout-session/{sid}')
    @router.post('/api/base-node/layout-session/{sid}/stop')   # navigator.sendBeacon (page closed) can only POST
    async def stop_layout(sid: str):
        s = _sessions.pop(sid, None)
        if s and s['proc'].poll() is None:
            s['proc'].terminate()
        return JSONResponse({'ok': True})

    @router.api_route(LAYOUT_PREFIX + '/{sid}/{path:path}', methods=['GET', 'POST', 'HEAD'])
    async def layout_proxy(sid: str, path: str, request: Request):
        s = _sessions.get(sid)
        if not s:
            return Response('Layout designer session ended — reopen the UI layout tab.', status_code=404)
        body = await request.body()
        try:
            status, ctype, data = await asyncio.to_thread(
                _forward, s['port'], request.method, path, request.url.query, body or None,
                request.headers.get('content-type'))
        except OSError:
            return Response('The layout designer is not running.', status_code=502)
        if ctype.startswith('text/html'):
            prefix = f'{LAYOUT_PREFIX}/{sid}'
            text = data.decode('utf-8', 'replace')
            text = re.sub(r'((?:href|src)=")/(?!/)', r'\1' + prefix + '/', text)
            text = text.replace('<head>', '<head>' + _shim(prefix), 1)
            data = text.encode('utf-8')
        return Response(data, status_code=status, media_type=ctype or None)

    @router.websocket(LAYOUT_PREFIX + '/{sid}/ws')
    async def layout_ws(ws: WebSocket, sid: str):
        s = _sessions.get(sid)
        await ws.accept()
        if not s:
            await ws.close(code=1008)
            return
        prefix = f'{LAYOUT_PREFIX}/{sid}'
        try:
            async with websockets.connect(f'ws://127.0.0.1:{s["port"]}/ws', max_size=None) as up:
                async def down():
                    async for msg in up:
                        if isinstance(msg, str):
                            await ws.send_text(msg.replace('"/media/', f'"{prefix}/media/'))
                        else:
                            await ws.send_bytes(msg)

                async def upward():
                    while True:
                        m = await ws.receive()
                        if m['type'] == 'websocket.disconnect':
                            return
                        if m.get('text') is not None:
                            await up.send(m['text'])
                        elif m.get('bytes') is not None:
                            await up.send(m['bytes'])

                tasks = {asyncio.create_task(down()), asyncio.create_task(upward())}
                _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
        except Exception:
            pass
        try:
            await ws.close()
        except Exception:
            pass

    return router
