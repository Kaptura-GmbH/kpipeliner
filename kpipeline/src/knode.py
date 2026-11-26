import yaml
import os
import sys
import json
import shlex
import shutil
import subprocess
import inspect
import argparse
import logging
import traceback
import queue
import re
import threading
import time
from datetime import datetime

from kpipeline.src import kyaml
from kpipeline.src.kparameter import KParameter

# ---------------------------------------------------------------------------
# Python version of a node's own environment (python_environment: python / pyproject's
# requires-python / environment.yml's python pin) — see KNode.install_env.
# ---------------------------------------------------------------------------

def _version_tuple(text):
    m = re.match(r'\s*(\d+(?:\.\d+)*)', str(text))
    return tuple(int(x) for x in m.group(1).split('.')) if m else ()


def _clause_ok(clause, version):
    """One `op version` clause of a requires-python specifier (PEP 440 subset that
    requires-python uses in practice). Unknown syntax never blocks (uv decides then)."""
    m = re.match(r'\s*(~=|===|==|!=|<=|>=|<|>)\s*(\d+(?:\.\d+)*)(\.\*)?\s*$', clause)
    if not m:
        return True
    op, ver, wild = m.group(1), m.group(2), m.group(3)
    target = _version_tuple(ver)
    if wild and op in ('==', '!='):
        same = version[:len(target)] == target
        return same if op == '==' else not same
    pad = lambda t: t + (0,) * (3 - len(t)) if len(t) < 3 else t
    v, t = pad(version), pad(target)
    if op in ('==', '==='):
        return v == t
    if op == '!=':
        return v != t
    if op == '>=':
        return v >= t
    if op == '<=':
        return v <= t
    if op == '>':
        return v > t
    if op == '<':
        return v < t
    # ~=X.Y  ->  >=X.Y, ==X.*      ~=X.Y.Z  ->  >=X.Y.Z, ==X.Y.*
    return v >= t and version[:len(target) - 1] == target[:-1]


def python_satisfies(spec, version):
    """Whether Python `version` ("3.11" or "3.11.4") is allowed by a requires-python
    `spec` (">=3.10,<3.13", "==3.11.*", "~=3.11"). A bare major.minor counts as
    allowed when some release of it could match (checked at x.y.0 and x.y.999)."""
    parts = _version_tuple(version)
    if not parts:
        return True
    candidates = [parts + (0,), parts + (999,)] if len(parts) == 2 else [parts]
    clauses = [c for c in str(spec).split(',') if c.strip()]
    return any(all(_clause_ok(c, v) for c in clauses) for v in candidates)


def read_requires_python(pyproject_path):
    """[project] requires-python of a pyproject.toml, or None."""
    try:
        import tomllib   # Python >= 3.11
        with open(pyproject_path, 'rb') as f:
            return (tomllib.load(f).get('project') or {}).get('requires-python')
    except ImportError:   # Python 3.10: the key is a plain one-line string in practice
        m = re.search(r'^\s*requires-python\s*=\s*["\']([^"\']+)["\']',
                      open(pyproject_path).read(), re.M)
        return m.group(1) if m else None
    except Exception:
        return None


def conda_python_pin(env_yml_path):
    """The `python...` entry of an environment.yml's dependencies (e.g. "python=3.11"),
    or None. `python-dateutil` and friends are not a pin."""
    try:
        with open(env_yml_path) as f:
            deps = (yaml.safe_load(f) or {}).get('dependencies') or []
    except Exception:
        return None
    for dep in deps:
        if isinstance(dep, str) and re.match(r'^python(\s*[=<>!~ ].*)?$', dep.strip()):
            return dep.strip()
    return None


def _env_python_version(python):
    """x.y.z of the interpreter at `python`, or '' if it can't be run."""
    try:
        return subprocess.run([python, '-c', 'import sys; print("%d.%d.%d" % sys.version_info[:3])'],
                              capture_output=True, text=True, timeout=60).stdout.strip()
    except Exception:
        return ''


#: Set by `kpl run/run_debug --ignore-node-env` to the interpreter every node must
#: run with (the python active in the user's shell); inherited by nested kpl runs.
IGNORE_NODE_ENV_VAR = 'KPL_IGNORE_NODE_ENV'
#: Set by `kpl gui` for its server: the python active in the shell `kpl gui` was started
#: from. The server hands it to a run started with the "Ignore node env" checkbox.
GUI_ACTIVE_PYTHON_VAR = 'KPL_GUI_ACTIVE_PYTHON'


class _LineReader:
    """`process.stdout.readline()` for a node of a kwui run.

    Plain readline() only returns '' (EOF) once EVERY holder of the pipe's write end
    has closed it. A node that starts a helper which inherits its stdout and keeps
    running (a daemonized service, a vendor tool) would therefore look "still running"
    after its own process has long exited — and the workflow could never leave the
    step. This reader gives up on the pipe once the node's own process has exited and
    nothing more has arrived for `grace` seconds; whatever the helper keeps running is
    left alone (a Reset / jump back stops it, see KwuiBridge.stop_leftovers).
    Used for kwui runs only — a plain `kpl run` still uses readline() unchanged."""

    def __init__(self, process, grace=1.0):
        self._process = process
        self._grace = grace
        self._lines = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        try:
            for line in iter(self._process.stdout.readline, ''):
                self._lines.put(line)
        except Exception:
            pass
        self._lines.put('')

    def readline(self):
        exited_at = None
        while True:
            try:
                return self._lines.get(timeout=0.2)
            except queue.Empty:
                if self._process.poll() is not None:
                    exited_at = exited_at or time.time()
                    if time.time() - exited_at >= self._grace:
                        return ''


class NodeState:
    PENDING = 'PENDING'
    WAITING = 'WAITING'
    RUNNING = 'RUNNING'
    COMPLETED = 'COMPLETED'
    FAILED = 'FAILED'
    SKIPPED = 'SKIPPED'


# self.log()'s levels, mapped onto Python's logging module. 'output' is a
# custom level (RESULT relays from execute()) sitting between INFO and
# WARNING; everything except the new 'debug' is >= INFO so a pipeline with no
# `log_level:` in graph_config.yaml filters nothing new — that's what keeps
# the default backward-compatible, not a special case.
OUTPUT_LEVEL = 25
logging.addLevelName(OUTPUT_LEVEL, 'OUTPUT')

_LEVEL_NAME_TO_NUM = {
    'DEBUG': logging.DEBUG, 'INFO': logging.INFO, 'OUTPUT': OUTPUT_LEVEL,
    'WARNING': logging.WARNING, 'ERROR': logging.ERROR,
}
_KPL_LEVEL_TO_NUM = {
    'debug': logging.DEBUG, 'info': logging.INFO, 'output': OUTPUT_LEVEL,
    'warning': logging.WARNING, 'error': logging.ERROR,
}
_KPL_COLORS = {
    'debug': '\033[90m', 'info': '\033[92m', 'warning': '\033[93m',
    'error': '\033[91m', 'output': '\033[96m',
}


class _KPLTerminalHandler(logging.Handler):
    """Renders self.log()'s legacy `<KPL>[level] <name> message` line, to a
    SAVED reference of the pristine stdout (self._node._real_stdout) — never
    to sys.stdout, which _PrintCapture below may have replaced by the time
    this runs. Splits multi-line messages (e.g. a traceback) into one <KPL>
    line per physical line: the parent's execute() reads one line at a time,
    so embedded raw newlines would silently drop everything past the first
    physical line instead of showing/logging the whole message."""

    def __init__(self, node):
        super().__init__()
        self._node = node

    def emit(self, record):
        kpl_level = getattr(record, 'kpl_level', record.levelname.lower())
        if kpl_level == 'status':
            # send_status_message() records: only meant for the log FILE
            # (the other handler on this logger) — the terminal/GUI already
            # gets the live <KPM> progress-bar line written straight to
            # _real_stdout; echoing it again here would just be noise.
            return
        color = _KPL_COLORS.get(kpl_level, '')
        reset = '\033[0m'
        stream = self._node._real_stdout or sys.stdout
        try:
            for line in record.getMessage().split('\n'):
                stream.write(f'<KPL>[{color}{kpl_level}{reset}] '
                             f'<\033[94m{self._node.name}{reset}> {line}\n')
            stream.flush()
        except Exception:
            pass


class _PrintCapture:
    """Replaces sys.stdout/sys.stderr inside the node subprocess so a bare
    print() (or an uncaught library warning on stderr) is captured and
    logged like a self.log() call, instead of becoming an untagged raw line
    that only reaches the terminal in debug mode and never reaches the log
    file. Line-buffers (logging records are per-line, not per-write()) and
    only ever calls into the logger — never touches sys.stdout itself — so
    it cannot recurse regardless of what sys.stdout currently is."""

    def __init__(self, logger, level, kpl_level):
        self._logger = logger
        self._level = level
        self._kpl_level = kpl_level
        self._buffer = ''

    def write(self, text):
        self._buffer += text
        while '\n' in self._buffer:
            line, self._buffer = self._buffer.split('\n', 1)
            if line:
                self._logger.log(self._level, line, extra={'kpl_level': self._kpl_level})
        return len(text)

    def flush(self):
        if self._buffer:
            self._logger.log(self._level, self._buffer, extra={'kpl_level': self._kpl_level})
            self._buffer = ''

    def isatty(self):
        return False


class SourceNodeRef:
    """Handle to the upstream node that produced a `nodes.X.Y`-reference input,
    exposed to node.py code as `self.inputs['name'].source_node` — identity
    only (`.name`), plus the lazy cache read backing `.value`. Deliberately
    does NOT expose control over the upstream node (no clear_cache/rerun):
    letting a node reach backward and force its own dependency to redo work
    mid-run questions the pipeline's declarative nodes.X.Y/DAG model, not just
    the plumbing. Only ever constructed inside a running node subprocess
    (KNode._init_argparser)."""

    def __init__(self, node_id, output_name, owner):
        self.name = node_id
        self._output_name = output_name
        self._owner = owner

    def get_value(self):
        """Read this input's current value from the source node's cache.
        Reuses KParameter.get_cached_value() rather than re-implementing the
        outputs.yaml read."""
        probe = KParameter(self._output_name)
        return probe.get_cached_value(self._owner.uuid, self.name, self._owner.cache_dir)


class GroupPortDict:
    """self.groups['slot_name'].inputs / .outputs — dict-like access to one
    bound group's declared ports, backed by the {name: ...} mapping the
    parent resolved (_group_input_map/_group_output_map in kpipeline.py, via
    _resolve_underlying_groups). Inputs are settable (staged; GroupRef.run()
    applies them as one-off `kpl run <inner_node> --<inner_input> <value>`
    overrides — never written to graph_config.yaml, exactly like any
    existing `kpl run <node> --key value` CLI override). Outputs are
    read-only, lazily read from cache after a run — reuses
    KParameter.get_cached_value(), same mechanism as SourceNodeRef."""

    # Word used in error messages; NodePortDict (underlying nodes) overrides it.
    _kind = 'group'

    def __init__(self, port_map, owner, readonly, group_ref):
        self._port_map = port_map or {}
        self._owner = owner
        self._readonly = readonly
        self._group_ref = group_ref
        self._staged = {}

    def __contains__(self, name):
        return name in self._port_map

    def keys(self):
        return list(self._port_map.keys())

    def __getitem__(self, name):
        # Checked here, not just in GroupRef.run(): an unbound group has no
        # port_map at all, so without this an access would surface as a
        # confusing "not a declared port" instead of the real problem.
        self._group_ref._require_bound()
        if name not in self._port_map:
            raise KeyError(f"'{name}' is not a declared port on this {self._kind}")
        if self._readonly:
            node_id, port_name = self._port_map[name]
            probe = KParameter(port_name)
            return probe.get_cached_value(self._owner.uuid, node_id, self._owner.cache_dir)
        return self._staged.get(name)

    def __setitem__(self, name, value):
        self._group_ref._require_bound()
        if self._readonly:
            raise TypeError(f'{self._kind} outputs are read-only')
        if name not in self._port_map:
            raise KeyError(f"'{name}' is not a declared input on this {self._kind}")
        self._staged[name] = value


class NodePortDict(GroupPortDict):
    """self.nodes['slot_name'].inputs / .outputs — same behavior as
    GroupPortDict (staged settable inputs, read-only cache-backed outputs),
    except the port map is just {port_name: [bound_node_id, port_name]} of ONE
    node rather than a group's resolved inner-node mapping."""
    _kind = 'node'


class GroupRef:
    """self.groups['slot_name'] inside node.py — only for a node type that
    declares a matching slot in its node_config.yaml's `underlying_groups`,
    bound (via this node's Properties panel) to a real group in this
    pipeline. Lets a node treat that group like a subroutine: stage input
    overrides, run it (blocking, like `kpl group run`), read its outputs,
    and clear its cache (blocking, like `kpl group clean`).

    This DOES expose control over another part of the graph — unlike
    SourceNodeRef above (deliberately read-only: an upstream `nodes.X.Y`
    reference is an IMPLICIT relationship the pipeline's declarative model
    already owns the execution order of). A node's underlying_groups is the
    opposite: an EXPLICIT, node-type-declared relationship to a group the
    node itself is meant to drive — closer to calling a subroutine than
    reaching backward into an unrelated dependency, which is why control
    (run/set-inputs) is the point here rather than something to avoid.

    Only ever constructed inside a running node subprocess
    (KNode._init_argparser)."""

    def __init__(self, name, info, owner):
        self.name = name
        self.group_id = info.get('group_id')
        self._owner = owner
        self.inputs = GroupPortDict(info.get('inputs'), owner, readonly=False, group_ref=self)
        self.outputs = GroupPortDict(info.get('outputs'), owner, readonly=True, group_ref=self)

    def _require_bound(self):
        if not self.group_id:
            raise RuntimeError(
                f"Group '{self.name}' is not bound to any group in this "
                f"pipeline yet — bind it in this node's Properties panel."
            )

    def run(self):
        """Blocking: `kpl group run <group_id> --set name=value ...` for any
        staged self.inputs[...] = value overrides — a SINGLE call, resolved
        by run_group() itself (kpipeline.py) to whichever inner node/port
        each override actually feeds. Deliberately not two separate calls
        (apply overrides, then run the group): when the override's target
        node is ALSO one of the group's own output-producing nodes (a
        single-node group, a common shape) that would run it twice, and the
        second (un-overridden) run would silently stomp the first's result —
        run_group() folds the override into that same node's one run instead.
        Clears staged inputs afterward either way. Returns True on success,
        False on failure."""
        self._require_bound()
        try:
            cmd = ['kpl', 'group', 'run', self.group_id]
            for name, value in self.inputs._staged.items():
                cmd += ['--set', f'{name}={value}']
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                # Without this, a GroupRef.run() failure from inside a kwui
                # node is a silent False with zero diagnostic — the inner
                # `kpl group run` subprocess's own stdout/stderr (which node
                # in the group actually failed, and why) went to whatever fd
                # this process inherited, never to the caller. Print AND log
                # it so it's visible in both a plain terminal run and a kwui
                # session's run.log.
                output = (r.stdout or '') + (r.stderr or '')
                print(f"[GroupRef.run] 'kpl group run {self.group_id}' failed "
                      f"(exit {r.returncode}):\n{output}", flush=True)
                if hasattr(self._owner, 'log'):
                    self._owner.log(
                        f"GroupRef.run('{self.group_id}') failed (exit {r.returncode}): {output}",
                        level='error',
                    )
            return r.returncode == 0
        finally:
            self.inputs._staged.clear()

    def remove_cache(self):
        """Blocking: `kpl group clean <group_id>` — clears the cache of
        every member node in this group (frozen members are skipped, same as
        `kpl group clean` on the CLI). Returns True on success, False on
        failure (e.g. the group no longer resolves)."""
        self._require_bound()
        r = subprocess.run(['kpl', 'group', 'clean', self.group_id])
        return r.returncode == 0


#: Env var carrying the chain of node names currently running via NodeRef.run(),
#: comma-separated, outermost first. Inherited by every nested `kpl` process, so
#: a node bound (directly or through others) back to one already in the chain is
#: refused instead of nesting forever.
UNDERLYING_STACK_ENV = 'KPL_UNDERLYING_STACK'


class NodeRef:
    """self.nodes['slot_name'] inside node.py — only for a node type that
    declares a matching slot in its node_config.yaml's `underlying_nodes`,
    bound (per instance, in graph_config.yaml) to a real node in this
    pipeline. The node can then treat that node like a subroutine: stage input
    overrides, run it WHEN IT WANTS (blocking, as many times as it wants), read
    its outputs.

    Same idea as GroupRef above, one node instead of a group. Like GroupRef —
    and unlike SourceNodeRef — this is an EXPLICIT, node-type-declared
    relationship the node itself drives. The bound node is deliberately NOT a
    `nodes.X.Y` data dependency of the owner: the scheduler never runs it on
    its own, only this node's code decides if/when/how often it runs.

    Only ever constructed inside a running node subprocess
    (KNode._init_argparser)."""

    def __init__(self, name, info, owner):
        self.name = name
        self.node_id = info.get('node_id')
        self.node_type = info.get('type')
        self._owner = owner
        self.inputs = NodePortDict(
            {p: [self.node_id, p] for p in info.get('inputs') or []},
            owner, readonly=False, group_ref=self)
        self.outputs = NodePortDict(
            {p: [self.node_id, p] for p in info.get('outputs') or []},
            owner, readonly=True, group_ref=self)

    def _require_bound(self):
        if not self.node_id:
            raise RuntimeError(
                f"Underlying node '{self.name}' is not bound to any node in "
                f"this pipeline yet — bind it in this node's Properties panel "
                f"(or `underlying_nodes:` in graph_config.yaml)."
            )

    @staticmethod
    def _cli_value(value):
        if value is True:
            return 'true'
        if value is False:
            return 'false'
        return str(value)

    def run(self, use_cache=True):
        """Blocking: run the bound node now via `kpl run`, applying staged
        self.inputs[...] = value overrides as one-off `--key value` params
        (never written to graph_config.yaml). The node itself ALWAYS
        re-executes; `use_cache` only controls whether ITS OWN upstream
        dependencies may be taken from cache (same as `kpl run <node>`).
        Its jump-link successors are NOT run (`--no-jump-forward`) — a
        subroutine call must not trigger whatever merely comes after it.
        Returns True on success, False on failure (also logged). Raises
        RuntimeError if unbound, or if running it would nest back into a node
        that is already running further up the chain."""
        self._require_bound()
        owner_name = getattr(self._owner, 'name', None)
        stack = [s for s in os.environ.get(UNDERLYING_STACK_ENV, '').split(',') if s]
        if owner_name:
            stack = stack if owner_name in stack else stack + [owner_name]
        if self.node_id in stack:
            raise RuntimeError(
                f"Refusing to run '{self.node_id}' from '{owner_name}': it is "
                f"already running in this chain ({' -> '.join(stack)}).")
        env = dict(os.environ)
        env[UNDERLYING_STACK_ENV] = ','.join(stack)
        # Flags BEFORE the node id: `kpl run` collects everything after it
        # (argparse.REMAINDER) as node parameters.
        cmd = ['kpl', 'run', '--no-jump-forward', '--exit-status']
        if not use_cache:
            cmd.append('--no-use-cache')
        cmd.append(self.node_id)
        for key, value in self.inputs._staged.items():
            cmd += [f'--{key}', self._cli_value(value)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, env=env)
            if r.returncode != 0:
                output = (r.stdout or '') + (r.stderr or '')
                print(f"[NodeRef.run] 'kpl run {self.node_id}' failed "
                      f"(exit {r.returncode}):\n{output}", flush=True)
                if hasattr(self._owner, 'log'):
                    self._owner.log(
                        f"NodeRef.run('{self.node_id}') failed (exit {r.returncode}): {output}",
                        level='error',
                    )
            return r.returncode == 0
        finally:
            self.inputs._staged.clear()

    def remove_cache(self):
        """Blocking: `kpl clean <node_id>` — clears this node's cache (a frozen
        node is skipped, same as on the CLI). True on success."""
        self._require_bound()
        r = subprocess.run(['kpl', 'clean', '--exit-status', self.node_id])
        return r.returncode == 0


class KNode:
    def __init__(self, name=None, node_type=None, arg_parser=False, verbose=False, externals=None):
        self.name = name
        self.type = node_type
        self._verbose = verbose
        self.inputs = {}
        self.outputs = {}
        self.groups = {}
        # Declared underlying-node slots (name -> KParameter holding the bound
        # node id, same shape as self.groups above); inside a running node
        # subprocess, `self.nodes` holds the usable NodeRef objects.
        self.underlying_nodes = {}
        self.nodes = {}
        self.state = NodeState.PENDING
        self.error = None
        self.description = ''
        self.category = 'General'
        self.env_manager = None
        self.env_directory = '.venv'
        self.requirements = None
        self.log_level = 'INFO'
        self.kwui = False
        self.on_error = 'stop'
        self.ui = None
        self._logger = None
        self._real_stdout = None
        self._real_stderr = None
        self.gui = {'position': [0, 0], 'color': None}

        # Determine node directory
        caller_file = inspect.stack()[1].filename
        self.node_dir = os.path.dirname(os.path.abspath(caller_file))

        if node_type is not None:
            from kpipeline.src.kbase_nodes import find_node_dir
            from kpipeline.src.kpaths import config_dir
            pipeliner_dir = config_dir()
            resolved = find_node_dir(node_type, pipeliner_dir)
            if resolved:
                self.node_dir = resolved

        # The pipeline's externs, {name: value} from extern/<name>.yaml — self.extern['uuid'] etc.
        # (an input wired to an extern, `extern.<name>`, is resolved by the runner instead).
        if externals is not None:
            self.extern = externals
        else:
            self.extern = self._load_extern()

        self.uuid = self.extern.get('uuid', '123456789') if self.extern else '123456789'

        # Load node config from the node directory
        config_path = os.path.join(self.node_dir, 'node_config.yaml')
        if os.path.exists(config_path):
            self._load_from_yaml(config_path)

        if externals is not None:
            self.uuid = externals.get('uuid', self.uuid)
            self.name = externals.get('node_id', self.name)

        if self.name:
            self._make_output_dir()

        if arg_parser:
            self._init_argparser()

        if hasattr(self, 'run'):
            try:
                self.run()
            except Exception:
                self.log(traceback.format_exc(), 'error')
                self._teardown_logging()
                sys.exit(1)   # not `raise` — self.log() above already put the
                               # traceback through the file + <KPL> terminal
                               # output; re-raising would make Python's default
                               # excepthook print the SAME traceback a second
                               # time (raw, untagged) after teardown restores
                               # the real stderr. sys.exit(1) still fails the
                               # node with a non-zero exit code, same as an
                               # uncaught exception would have.
            else:
                self._teardown_logging()

    def __str__(self):
        return f"KNode(name={self.name}, type={self.type})"

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _load_extern(self):
        externals = {}
        extern_dir = os.path.join(os.getcwd(), 'extern')
        if not os.path.exists(extern_dir):
            return externals
        for fname in os.listdir(extern_dir):
            if not fname.endswith('.yaml'):
                continue
            path = os.path.join(extern_dir, fname)
            name = os.path.splitext(fname)[0]
            try:
                data = yaml.safe_load(open(path)) or {}
                if 'value' in data:
                    externals[name] = data['value']
            except Exception:
                pass
        return externals

    def _load_from_yaml(self, yaml_path):
        with open(yaml_path) as f:
            cfg = kyaml.load(f)   # libyaml when available: read once per graph node
        if not cfg:
            return

        self.name = cfg.get('name', self.name)
        self.type = cfg.get('type', self.type)
        self.description = cfg.get('description', '')
        self.category = cfg.get('category', 'General')
        self.kwui = bool(cfg.get('kwui', False))
        # `on_error: skip` — in a kwui run a CRASH of this node type (exit code != 0)
        # is shown on its step but the workflow carries on, like end("ERROR_SKIP").
        # Anything else (default) stops the workflow at the failing step.
        self.on_error = str(cfg.get('on_error', 'stop')).strip().lower()
        # Declared group SLOTS for this node TYPE — same shape as self.inputs/
        # self.outputs above: a name declared here, a per-INSTANCE value
        # merged in from graph_config.yaml's `groups: [{name, value}]` list
        # by KGraph.load_from_yaml (exactly like it already merges `inputs`
        # values into KParameter.value, right below where that happens).
        # value = the bound group's id, or None if this slot isn't bound yet
        # (bound via this node's Properties panel). Reachable from this
        # node's own code as self.groups[name] — see GroupRef in this file
        # (which is what self.groups actually holds once running as a
        # subprocess — richer than a plain KParameter, see there) and
        # kpipeline.py's _resolve_underlying_groups.
        # Same declaration shape as inputs/outputs above ({name: ...} dicts),
        # but tolerate a bare string too (accepted since this was introduced,
        # and cheap to keep accepting).
        _group_slot_names = [
            (g.get('name') if isinstance(g, dict) else g)
            for g in (cfg.get('underlying_groups', []) or [])
        ]
        self.groups = {name: KParameter(name) for name in _group_slot_names if name}

        # Declared underlying-NODE slots — same declaration shape/tolerance as
        # underlying_groups above; bound per instance in graph_config.yaml's
        # `underlying_nodes: [{name, value}]` (see KGraph.load_from_yaml).
        # Reachable from this node's own code as self.nodes[name] — see NodeRef.
        _node_slot_names = [
            (n.get('name') if isinstance(n, dict) else n)
            for n in (cfg.get('underlying_nodes', []) or [])
        ]
        self.underlying_nodes = {name: KParameter(name) for name in _node_slot_names if name}

        py_env = cfg.get('python_environment', {}) or {}
        self.env_manager = py_env.get('env_manager')
        self.env_directory = py_env.get('env_directory', '.venv')
        self.requirements = py_env.get('requirements')
        # env_manager: uv only — the env's Python version, e.g. "3.11" (uv downloads it if missing)
        self.python_version = py_env.get('python')

        for item in cfg.get('inputs', []) or []:
            name = item['name']
            value = item.get('default', item.get('Default'))
            param = KParameter(
                name, value,
                ptype=item.get('type'),
                format=item.get('format'),
                description=item.get('description')
            )
            self.inputs[name] = param

        for item in cfg.get('outputs', []) or []:
            name = item['name']
            param = KParameter(
                name, item.get('default'),
                ptype=item.get('type'),
                format=item.get('format'),
                description=item.get('description')
            )
            self.outputs[name] = param

    def _make_output_dir(self, cache_dir=None, data_dir=None):
        current_dir = os.getcwd()
        data_dir = data_dir or 'data'
        cache_dir = cache_dir or 'cache'
        self.data_dir = data_dir if os.path.isabs(data_dir) else os.path.join(current_dir, data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.cache_dir = cache_dir if os.path.isabs(cache_dir) else os.path.join(current_dir, cache_dir)
        self.output_dir = os.path.join(self.cache_dir, self.uuid, self.name)
        os.makedirs(self.output_dir, exist_ok=True)
        return self.output_dir

    def _setup_logging(self):
        """Wires self.log()/print()/uncaught-exceptions to a per-run log file
        under output_dir/log/, in addition to the existing <KPL> terminal/GUI
        output. self.log_level (set from graph_config.yaml's `log_level` via
        the --log_level CLI arg, pipeline-wide — not per node) is the single
        threshold for both destinations."""
        log_dir = os.path.join(self.output_dir, 'log')
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, 'run.log')

        self._real_stdout = sys.stdout
        self._real_stderr = sys.stderr

        self._logger = logging.getLogger(f'kpl.node.{self.uuid}.{self.name}')
        self._logger.handlers.clear()  # idempotency safety net
        self._logger.propagate = False

        requested = (self.log_level or 'INFO').strip().upper()
        numeric_level = _LEVEL_NAME_TO_NUM.get(requested)
        invalid_level = None if numeric_level is not None else self.log_level
        self._logger.setLevel(numeric_level if numeric_level is not None else logging.INFO)

        file_handler = logging.FileHandler(log_path, mode='a', encoding='utf-8')
        file_handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))
        sep = f"===== RUN START pid={os.getpid()} {datetime.now().isoformat(timespec='seconds')} ====="
        file_handler.stream.write(sep + '\n')
        file_handler.stream.flush()
        self._logger.addHandler(file_handler)

        self._logger.addHandler(_KPLTerminalHandler(self))

        if invalid_level:
            self._logger.warning(f"Invalid log_level '{invalid_level}' in graph_config.yaml, "
                                  f"using INFO.", extra={'kpl_level': 'warning'})

        sys.stdout = _PrintCapture(self._logger, logging.INFO, 'info')
        sys.stderr = _PrintCapture(self._logger, logging.ERROR, 'error')

    def _teardown_logging(self):
        if self._logger is None:
            return
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        if self._real_stdout is not None:
            sys.stdout = self._real_stdout
        if self._real_stderr is not None:
            sys.stderr = self._real_stderr
        for h in list(self._logger.handlers):
            try:
                h.flush()
                h.close()
            except Exception:
                pass
            self._logger.removeHandler(h)

    def _init_argparser(self):
        p = argparse.ArgumentParser(prog=self.name or 'node',
                                    description=f'Node of type {self.type}')
        type_map = {'INT': int, 'FLOAT': float}
        for name, param in self.inputs.items():
            if param.type == 'BOOL':
                # BooleanOptionalAction (adds --name / --no-name) instead of a
                # plain store_true flag: a bare store_true flag has no way to
                # explicitly pass False — the caller can only omit the flag,
                # which falls back to THIS default (the node type's declared
                # default), silently ignoring a pipeline's explicit `false`
                # override whenever that default is `true`.
                p.add_argument(f'--{name}', action=argparse.BooleanOptionalAction, default=param.value)
            else:
                p.add_argument(f'--{name}',
                               type=type_map.get(param.type, str),
                               default=param.value)
        p.add_argument('--uuid', default='123456789')
        p.add_argument('--node_id', required=True)
        p.add_argument('--node_type', default=None)
        p.add_argument('--cache_dir', default='cache')
        p.add_argument('--data_dir', default='data')
        p.add_argument('--log_level', default='INFO')
        p.add_argument('--no_file_log', action='store_true')
        p.add_argument('--kwui_bridge', action='store_true')
        # Reserved input name: {input_name: {"node": ..., "output": ...}} for
        # every input whose value is a `nodes.X.Y` reference. The parent no
        # longer resolves these to a literal value before spawning us (it
        # still runs the source node first if it isn't cached yet - only the
        # value READ moves here); see kpipeline.py's _run_node_inner.
        p.add_argument('--input_sources', default='{}')
        # {slot_name: {"group_id": id-or-null, "inputs": {...}, "outputs": {...}}}
        # for every group slot this node type declares (underlying_groups in
        # its node_config.yaml), resolved by the parent against THIS
        # pipeline's actual groups/group_links; see kpipeline.py's
        # _resolve_underlying_groups. Empty for every node type that
        # declares no slots (the default).
        p.add_argument('--groups', default='{}')
        # {slot_name: {"node_id": id-or-null, "type": ..., "inputs": [...],
        # "outputs": [...]}} for every underlying-node slot this node type
        # declares (underlying_nodes in its node_config.yaml), resolved by the
        # parent against THIS pipeline's graph; see kpipeline.py's
        # _resolve_underlying_nodes. Empty for every node type that declares no
        # slots (the default).
        p.add_argument('--underlying_nodes', default='{}')
        args = p.parse_args()

        self.uuid = args.uuid
        self.name = args.node_id
        if args.node_type:
            self.type = args.node_type

        ref_sources = json.loads(args.input_sources or '{}')
        for name, info in ref_sources.items():
            param = self.inputs.get(name)
            if param is not None:
                param.set_source_node(SourceNodeRef(info['node'], info['output'], self))

        for name, param in self.inputs.items():
            if name in ref_sources:
                continue
            if hasattr(args, name):
                param.value = getattr(args, name)

        # Upgrades self.groups from the plain {name: KParameter(value=bound_id)}
        # dict _load_from_yaml built (fine for the orchestrator, which only
        # ever needs the declared name + bound id) into real GroupRef objects
        # — the run()/inputs/outputs capability only makes sense inside an
        # actual running node subprocess, which is exactly where we are now.
        groups_info = json.loads(args.groups or '{}')
        self.groups = {name: GroupRef(name, info, self) for name, info in groups_info.items()}

        # Same upgrade for underlying-node slots: plain KParameter dict ->
        # runnable NodeRef objects, only meaningful inside the real subprocess.
        nodes_info = json.loads(args.underlying_nodes or '{}')
        self.nodes = {name: NodeRef(name, info, self) for name, info in nodes_info.items()}

        self._make_output_dir(cache_dir=args.cache_dir, data_dir=args.data_dir)
        self.log_level = args.log_level
        # graph_config.yaml's `log_enabled: false` -> --no_file_log: skip
        # setup entirely, so log()/send_status_message() fall back to their
        # pre-existing raw-print behavior (no file, no stdout/stderr capture).
        if not args.no_file_log:
            self._setup_logging()
        # After _setup_logging(): UIProxy writes to the saved _real_stdout.
        if self.kwui:
            from kpipeline.src.kwui import NoopUI, UIProxy
            self.ui = UIProxy(self) if args.kwui_bridge else NoopUI(self)
        return args

    # ------------------------------------------------------------------
    # Output helpers (called from inside node.py)
    # ------------------------------------------------------------------

    def make_dir(self, subdir):
        path = os.path.join(self.output_dir, subdir)
        os.makedirs(path, exist_ok=True)
        return path

    def save_output(self, out_name, value, verbose=True):
        outputs_yaml = os.path.join(self.output_dir, 'outputs.yaml')
        existing = {}
        if os.path.exists(outputs_yaml):
            with open(outputs_yaml) as f:
                existing = yaml.safe_load(f) or {}
        existing[out_name] = value
        with open(outputs_yaml, 'w') as f:
            yaml.dump(existing, f)
        if out_name in self.outputs:
            self.outputs[out_name].value = value
        if verbose:
            self.send_status_message(status='RESULT', message=json.dumps({out_name: value}))

    def save_image(self, out_name, image):
        """Save a numpy image (via cv2) to the output dir."""
        try:
            import cv2
            path = os.path.join(self.output_dir, f'{out_name}.jpg')
            cv2.imwrite(path, image)
            self.save_output(out_name, path)
        except ImportError:
            self.log('cv2 not available for save_image', 'warning')

    # ------------------------------------------------------------------
    # Messaging
    # ------------------------------------------------------------------

    def send_status_message(self, status='none', progress=0, max=100, message=''):
        data = {'status': status, 'progress': progress, 'max': max, 'message': message}
        # Write straight to the SAVED real stdout, never through print()/the
        # current sys.stdout: once _setup_logging() has installed
        # _PrintCapture there, a bare print() here would get swallowed into
        # the log file as an "info" line instead of reaching the parent's
        # <KPM> parser, breaking progress bars and save_output's RESULT relay.
        # Bypass-path objects (no _setup_logging() call) never set
        # _real_stdout, so this falls back to sys.stdout — identical to today.
        stream = getattr(self, '_real_stdout', None) or sys.stdout
        stream.write(f'<KPM> {json.dumps(data)} </KPM>\n')
        stream.flush()

        # Also record it in the log file (kpl_level='status' makes
        # _KPLTerminalHandler skip it — it's already visible above, on the
        # real terminal, via the <KPM> line itself/progress bars; no need
        # for a second, differently-formatted echo of the same event there).
        if getattr(self, '_logger', None) is not None:
            self._logger.info(
                f'STATUS status={status} progress={progress}/{max} message={message}',
                extra={'kpl_level': 'status'})

    def log(self, message, level='info'):
        if getattr(self, '_logger', None) is not None:
            numeric = _KPL_LEVEL_TO_NUM.get(level, logging.INFO)
            self._logger.log(numeric, message, extra={'kpl_level': level})
            return
        # Bypass path (KNode.__new__ objects — e.g. the parent-process runner
        # relaying a RESULT message via execute(), or log_enabled: false)
        # never calls _setup_logging(): preserve today's raw-print behavior,
        # just reusing the same color table _KPLTerminalHandler uses so the
        # new 'debug' level is styled consistently either way.
        color = _KPL_COLORS.get(level, '')
        reset = '\033[0m'
        print(f'<KPL>[{color}{level}{reset}] <\033[94m{self.name}{reset}> {message}', flush=True)

    # ------------------------------------------------------------------
    # Execution (called from the graph runner, not from inside node.py)
    # ------------------------------------------------------------------

    def _default_python(self):
        """Python used when a node declares no environment of its own: the
        interpreter kpl itself is running under. That's already resolved to
        the installation's configured `python_env` (config.yaml) — or, if
        none is configured, the default python environment kpl was invoked
        with — by kpipeline.py's `_ensure_venv_python()` at CLI startup, so
        reusing `sys.executable` here (rather than re-deriving it) keeps a
        single source of truth instead of a second, possibly stale one."""
        return sys.executable or 'python'

    def _resolve_env_dir(self):
        """self.env_directory, anchored at this node's own directory.

        A node runs as a subprocess launched from wherever the pipeline
        itself was invoked (the pipeline dir), not from node_dir - so a
        relative env_directory must be resolved against node_dir explicitly
        here, rather than left for the OS to resolve against the wrong
        working directory. '.venv' (single node's own env) and '../.venv'
        (shared with sibling node types in the parent/category directory)
        both fall out of this the same way; an absolute path is returned
        unchanged.
        """
        env_dir = self.env_directory
        if not os.path.isabs(env_dir):
            env_dir = os.path.normpath(os.path.join(self.node_dir, env_dir))
        return env_dir

    def _python_prefix(self):
        # `kpl run/run_debug --ignore-node-env`: one interpreter for EVERY node,
        # whatever env its node_config.yaml declares. An env var (not an attribute)
        # so the nested `kpl` runs of GroupRef/NodeRef started by a node follow it too.
        forced = os.environ.get(IGNORE_NODE_ENV_VAR)
        if forced:
            return forced
        if not self.env_manager:
            return self._default_python()
        if self.env_manager in ('venv', 'uv'):   # a uv env IS a venv: it runs the same way
            env_dir = self._resolve_env_dir()
            prefix = os.path.join(env_dir, 'bin', 'python')
            if not os.path.exists(prefix):
                raise FileNotFoundError(
                    f'venv not found at {prefix}. Run: kpl node_env install'
                )
            return prefix
        if self.env_manager == 'conda':
            env_dir = self._resolve_env_dir()
            prefix = os.path.join(env_dir, 'bin', 'python3')
            if not os.path.exists(prefix):
                raise FileNotFoundError(
                    f'conda env not found at {env_dir}. Run: kpl node_env install'
                )
            return prefix
        if self.env_manager == 'pixi':
            return f'pixi run --manifest-path {self.env_directory}/pixi.toml python'
        return self._default_python()

    def execute(self, params=None, show_progress=True, show_kpl=True,
                show_kpm=False, debug=False, line_callback=None):
        """
        Execute this node as a subprocess.

        Returns 0 on success, non-zero on failure.
        line_callback(line: str) is called for each stdout line (used by GUI).
        """
        if params is None:
            params = {}

        # uuid, node_id, node_type are already in the base command – skip them
        _skip = {'uuid', 'node_id', 'node_type'}
        in_params = ''
        for key, value in params.items():
            if key in _skip:
                continue
            param = self.inputs.get(key)
            if param is not None and (param.type or '').upper() == 'BOOL':
                # argparse declares BOOL inputs via BooleanOptionalAction
                # (--key / --no-key): always pass one of the two explicitly.
                # Omitting the flag on a falsy value (as a plain store_true
                # flag would require) would fall back to the node type's
                # declared default instead of this explicit override.
                truthy = value is True or str(value).strip().lower() in ('true', '1', 'yes')
                in_params += f'--{key} ' if truthy else f'--no-{key} '
                continue
            if value is not None and str(value).strip() != '':
                in_params += f'--{key}={shlex.quote(str(value))} '

        try:
            python_prefix = self._python_prefix()
        except FileNotFoundError as e:
            self.log(str(e), 'error')
            return 1

        uuid_val = params.get('uuid', self.uuid)
        node_id_val = params.get('node_id', self.name)
        cache_dir_val = getattr(self, 'cache_dir', None) or 'cache'
        data_dir_val = getattr(self, 'data_dir', None) or 'data'
        log_level_val = getattr(self, 'log_level', None) or 'INFO'
        no_file_log_flag = '' if getattr(self, 'log_enabled', True) else '--no_file_log '

        # kwui mode: only wire up the bridge for a node that declares
        # `kwui: true` AND a live workflow UI to talk to. Without both, nothing
        # below changes — no --kwui_bridge flag, no stdin pipe, no repeat loop.
        bridge = None
        run_env = None
        if getattr(self, 'kwui', False):
            from kpipeline.src.kwui import (STATUS_ERROR, STATUS_REPEAT, WIDGETS_ENV,
                                            available_widget_names, get_active_bridge)
            bridge = get_active_bridge()
            # Let the node validate self.ui.<name> against the real widget list
            # (it may run in a venv without kwebui, so it can't look it up).
            widget_names = available_widget_names()
            if widget_names:
                run_env = dict(os.environ, **{WIDGETS_ENV: ','.join(widget_names)})

        # kwui run CONTROL (Reset / jump / stop): applies to EVERY node of a kwui run —
        # UI or not, a data-dependency helper too — unlike the UI wiring above, which
        # exists only for `kwui: true` nodes. Each run's process gets a unique marker
        # in its environment, inherited by everything it starts (even a child that
        # detaches or is re-parented to init), so the whole lot can be found and
        # stopped. The module is only loaded during a kwui run, so a plain
        # `kpl run` never gets here (control stays None) and is unchanged.
        control = None
        run_token = None
        kwui_module = sys.modules.get('kpipeline.src.kwui')
        if kwui_module is not None:
            control = kwui_module.get_active_bridge()
        if control is not None:
            import uuid
            run_token = uuid.uuid4().hex
            run_env = dict(run_env if run_env is not None else os.environ,
                           **{kwui_module.RUN_TOKEN_ENV: run_token})

        # A node in its own venv/conda/pixi env can't import `kpipeline` by itself (nodes do
        # `from kpipeline import KNode`): hand it a directory that holds just that package.
        if python_prefix != sys.executable:
            from kpipeline.src.kpaths import node_import_path
            import_path = node_import_path()
            if import_path:
                base_env = run_env if run_env is not None else os.environ
                run_env = dict(base_env, PYTHONPATH=import_path + (
                    os.pathsep + base_env['PYTHONPATH'] if base_env.get('PYTHONPATH') else ''))

        cmd = (
            f'{python_prefix} {self.node_dir}/node.py '
            f'--uuid {uuid_val} '
            f'--node_id {node_id_val} '
            f'--node_type {self.type} '
            f'--cache_dir "{cache_dir_val}" '
            f'--data_dir "{data_dir_val}" '
            f'--log_level "{log_level_val}" '
            f'{no_file_log_flag}'
            f'{"--kwui_bridge " if bridge is not None else ""}'
            f'{in_params.strip()}'
        )

        if debug:
            print(f'[DEBUG] {cmd}', flush=True)

        while True:
            process = subprocess.Popen(
                cmd, shell=True,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE if bridge is not None else None,
                env=run_env,   # None -> inherit, exactly as before kwui existed
                universal_newlines=True
            )
            if control is not None:
                control.track_process(process, run_token, self.name)
            if bridge is not None:
                bridge.attach(self.name, process.stdin)

            progress_bars = {}
            reader = _LineReader(process) if control is not None else None
            try:
                while True:
                    line = reader.readline() if reader is not None else process.stdout.readline()
                    if line == '' and process.poll() is not None:
                        break
                    if not line:
                        continue
                    line = line.rstrip()

                    if '<KWUI>' in line:
                        # UI traffic, not node output: never printed and never
                        # relayed to line_callback (the GUI would show raw JSON).
                        if bridge is not None:
                            bridge.handle_line(self.name, line)
                        continue

                    if line_callback:
                        line_callback(line)

                    is_kpm = '<KPM>' in line
                    is_kpl = '<KPL>' in line

                    if is_kpm:
                        parsed = self._parse_kpm(line)
                        if parsed:
                            status = parsed.get('status', '')
                            if status == 'RUNNING' and show_progress:
                                self._update_progress_bar(parsed, progress_bars)
                            if show_kpm:
                                print(f'KPM: {parsed}', flush=True)
                            if status in ('COMPLETED', 'FAILED', 'RESULT'):
                                for pb in progress_bars.values():
                                    pb.close()
                                progress_bars.clear()
                            if status == 'RESULT':
                                msg = self._parse_message(parsed.get('message', ''))
                                if msg:
                                    self.log(str(msg), 'output')
                    elif is_kpl:
                        if show_kpl or debug:
                            print(line, flush=True)
                    else:
                        if debug:
                            print(line, flush=True)
            finally:
                for pb in progress_bars.values():
                    pb.close()
                if control is not None:
                    control.untrack_process()
                if bridge is not None:
                    bridge.detach(self.name)
                    try:
                        process.stdin.close()
                    except Exception:
                        pass

            ret = process.poll()
            if bridge is None:
                return self._maybe_skip_error(control, ret)

            ui_status = bridge.consume_status(self.name)
            if ret == 0 and ui_status == STATUS_REPEAT:
                self.log('kwui: repeating node on request', 'info')
                # Same reset a fresh RUNNING state does: drop the previous
                # run's widgets (and show the "Working ..." placeholder) so
                # the repeated run starts from a clean page.
                try:
                    bridge.on_node_state(self.name, 'RUNNING')
                except Exception:
                    pass
                continue
            if ret == 0 and ui_status == STATUS_ERROR:
                return 1  # an explicit end("ERROR"): the node's own choice is to stop
            return self._maybe_skip_error(control, ret)

    def _maybe_skip_error(self, control, ret):
        """`on_error: skip` (kwui runs only): a crashed node counts as done — the step
        shows the error, the workflow goes on. A node stopped on purpose (Reset /
        jump) is not a crash, and everything else keeps its exit code."""
        if (ret != 0 and control is not None and getattr(self, 'on_error', 'stop') == 'skip'
                and not control._user_abort_pending()):
            control.note_error_skip(self.name, f'crashed (exit code {ret})')
            return 0
        return ret

    def install_env(self):
        """Install the node's Python environment."""
        if not self.env_manager or self.env_manager == 'null':
            print('No environment manager specified.')
            return True

        if self.env_manager == 'venv':
            env_dir = self._resolve_env_dir()
            if not os.path.exists(env_dir):
                print(f'Creating venv at {env_dir}...')
                subprocess.run([sys.executable, '-m', 'venv', env_dir], check=True)
            pip = os.path.join(env_dir, 'bin', 'pip')
            if self.requirements:
                req_file = os.path.join(self.node_dir, self.requirements)
                if os.path.exists(req_file):
                    print(f'Installing requirements from {req_file}...')
                    subprocess.run([pip, 'install', '-r', req_file], check=True)
            return True

        if self.env_manager == 'uv':
            return self._install_uv_env()

        if self.env_manager == 'conda':
            return self._install_conda_env()

        print(f'Environment manager "{self.env_manager}" install not automated. Please set it up manually.')
        return False

    def _install_uv_env(self):
        """env_manager: uv — a normal venv (so a node runs exactly as with `venv`), created
        and filled by uv: much faster, `requirements` may also be a pyproject.toml, and
        `python: "3.11"` picks the env's Python version (uv downloads it if missing).
        Without `python`, the env gets kpl's own interpreter version, like `venv` does."""
        uv = shutil.which('uv')
        if not uv:
            print('env_manager "uv" needs the uv tool, which is not on PATH. '
                  'Install it: https://docs.astral.sh/uv/  (or: pip install uv)')
            return False
        req = None
        if self.requirements:
            req = os.path.join(self.node_dir, str(self.requirements))
            name = os.path.basename(req)
            # uv tells the format from the FILE NAME: any other *.toml is taken for a
            # pylock file and refused with a confusing message — say it plainly here.
            if name.endswith('.toml') and name != 'pyproject.toml' and not name.startswith('pylock.'):
                print(f"requirements: {self.requirements} — uv reads project dependencies only "
                      f"from a file named exactly 'pyproject.toml' (or a requirements .txt file).")
                return False
            if not os.path.exists(req):
                print(f'Warning: requirements file {req} not found — nothing to install.')
                req = None
        version = self._python_version_setting()
        # A pyproject's requires-python is the standard place for the version. uv does
        # NOT check it when installing into an env (probed: a >=3.13 project installs
        # into 3.12 without a word), so kpl applies it when the env is created.
        requires = (read_requires_python(req)
                    if req and os.path.basename(req) == 'pyproject.toml' else None)
        if version and requires and not python_satisfies(requires, version):
            print(f'python: "{version}" in node_config.yaml is outside requires-python '
                  f'"{requires}" of {self.requirements} — set the version in one place.')
            return False
        want = version or requires
        env_dir = self._resolve_env_dir()
        py = os.path.join(env_dir, 'bin', 'python')
        # Optional: a uv.lock next to the pyproject.toml -> install EXACTLY the locked versions.
        lock = (os.path.join(os.path.dirname(req), 'uv.lock')
                if req and os.path.basename(req) == 'pyproject.toml' else None)
        if lock and not os.path.exists(lock):
            lock = None
        if lock:
            # uv sync makes the env match the lock exactly: it UNINSTALLS everything else
            # (probed). An env outside the node folder may be shared with other nodes,
            # whose packages it would remove -> refused before anything is created.
            node_real = os.path.realpath(self.node_dir)
            if not os.path.realpath(env_dir).startswith(node_real + os.sep):
                print(f'{lock} makes uv install exactly the locked packages and remove all '
                      f'others, but env_directory {self.env_directory!r} is outside the node '
                      f'folder (it may be shared with other nodes). Put the env inside the node '
                      f'folder (e.g. env_directory: .venv), or remove uv.lock to install without it.')
                return False
        try:
            if not os.path.exists(py):
                source = ('python: in node_config.yaml' if version else
                          f'requires-python of {self.requirements}' if requires else 'kpl\'s own')
                print(f'Creating uv env at {env_dir} (Python {want or sys.executable}, {source}) ...')
                subprocess.run([uv, 'venv', env_dir, '--python', want or sys.executable], check=True)
            elif want:
                have = _env_python_version(py)
                ok = ((have == version or have.startswith(version + '.')) if version
                      else python_satisfies(requires, have))
                if have and not ok:
                    print(f'Note: the env at {env_dir} has Python {have}, but {want!r} is asked for. '
                          f'Delete that folder and install again to switch.')
            if lock:
                print(f'Installing exactly the versions in {lock} (uv sync --locked) ...')
                env = dict(os.environ, UV_PROJECT_ENVIRONMENT=os.path.abspath(env_dir))
                env.pop('VIRTUAL_ENV', None)   # an activated shell env would only add a uv warning
                # --python = the env's OWN interpreter: with any other request (a different
                # version, or a .python-version file in the node folder) uv sync DELETES the
                # env and builds a new one (probed) — kpl never deletes an env.
                # --no-install-project: node.py runs as a script; the node is no package.
                subprocess.run([uv, 'sync', '--locked', '--no-install-project',
                                '--project', os.path.dirname(req), '--python', py],
                               check=True, env=env)
            elif req:
                print(f'Installing {self.requirements} with uv ...')
                # --directory = the requirements file's folder: uv reads its SETTINGS
                # ([tool.uv] extra-build-dependencies, index-url, ... / uv.toml) only from
                # the folder it runs in, not from the -r file (probed: from the pipeline dir
                # a package needing an extra build dependency failed to build).
                # Absolute paths: with --directory, relative ones would resolve from there.
                req_abs = os.path.abspath(req)
                subprocess.run([uv, 'pip', 'install', '--directory', os.path.dirname(req_abs),
                                '-r', req_abs, '--python', os.path.abspath(py)], check=True)
        except subprocess.CalledProcessError as exc:
            print(f'uv failed (exit code {exc.returncode}) — see its message above.')
            if lock:
                print(f'If uv.lock is out of date with pyproject.toml: run `uv lock` in '
                      f'{os.path.dirname(req)} and install again.')
            return False
        # Every node imports kpipeline, which needs pyyaml — and a locked sync removes
        # anything not in the lock, so check it rather than fail at the first run.
        if req and subprocess.run([py, '-c', 'import yaml'], capture_output=True).returncode != 0:
            print(f'Warning: the env at {env_dir} has no pyyaml, but every node imports kpipeline, '
                  f'which needs it — add pyyaml to {self.requirements}'
                  + (' and run `uv lock`.' if lock else '.'))
        return True

    def _python_version_setting(self):
        """python_environment's `python:` as text, or None. Warns about an unquoted
        version, which YAML reads as a number (3.10 -> 3.1)."""
        version = getattr(self, 'python_version', None)
        if isinstance(version, float):
            print(f'Warning: python: {version} is a number in YAML (3.10 reads as 3.1) — '
                  f'write it in quotes, e.g. python: "3.10".')
        return str(version).strip() if version not in (None, '') else None

    def _install_conda_env(self):
        """env_manager: conda — a prefix env at env_directory (conda/mamba create -p).

        requirements:
          environment.yml (.yaml) — conda packages; its `python=...` pin, if any, IS the
                                    version (then `python:` must not be set as well)
          requirements.txt        — pip packages, installed into the conda env's python
        Version without a pin in the file: `python:`, else kpl's own major.minor.
        An existing env is reused (environment.yml: `conda env update`), never deleted."""
        conda = os.environ.get('CONDA_EXE') or shutil.which('conda') or shutil.which('mamba')
        if not conda:
            print('env_manager "conda" needs conda (or mamba), which was not found '
                  '(no CONDA_EXE, not on PATH). Install Miniforge: https://conda-forge.org/download/')
            return False
        req, kind = None, None
        if self.requirements:
            req = os.path.join(self.node_dir, str(self.requirements))
            name = os.path.basename(req).lower()
            if name.endswith(('.yml', '.yaml')):
                kind = 'yml'
            elif name.endswith('.txt'):
                kind = 'txt'
            else:
                print(f'requirements: {self.requirements} — for conda use an environment.yml '
                      f'(conda packages) or a requirements .txt file (pip packages).')
                return False
            if not os.path.exists(req):
                print(f'Warning: requirements file {req} not found — creating the env without it.')
                req, kind = None, None
        version = self._python_version_setting()
        pin = conda_python_pin(req) if kind == 'yml' else None
        if version and pin:
            print(f"python: \"{version}\" in node_config.yaml and '{pin}' in {self.requirements} — "
                  f"set the version in one place (preferably the environment.yml).")
            return False
        if not version and not pin:
            version = '%d.%d' % sys.version_info[:2]   # same version as kpl, like venv/uv
        env_dir = self._resolve_env_dir()
        py = os.path.join(env_dir, 'bin', 'python3')
        try:
            if not os.path.exists(py):
                if pin:
                    print(f"Creating conda env at {env_dir} from {self.requirements} ({pin}) ...")
                    subprocess.run([conda, 'env', 'create', '-p', env_dir, '-f', req], check=True)
                else:
                    print(f'Creating conda env at {env_dir} (python={version}) ...')
                    subprocess.run([conda, 'create', '-p', env_dir, f'python={version}', '-y'], check=True)
                    if kind == 'yml':
                        subprocess.run([conda, 'env', 'update', '-p', env_dir, '-f', req], check=True)
            else:
                have = _env_python_version(py)
                if have and version and not (have == version or have.startswith(version + '.')):
                    print(f'Note: the env at {env_dir} has Python {have}, but {version!r} is asked for. '
                          f'Delete that folder and install again to switch.')
                if kind == 'yml':
                    print(f'Updating the conda env at {env_dir} from {self.requirements} ...')
                    subprocess.run([conda, 'env', 'update', '-p', env_dir, '-f', req], check=True)
            if kind == 'txt':
                print(f'Installing {self.requirements} with pip into the conda env ...')
                subprocess.run([py, '-m', 'pip', 'install', '-r', req], check=True)
        except subprocess.CalledProcessError as exc:
            print(f'conda failed (exit code {exc.returncode}) — see its message above.')
            return False
        return True

    # ------------------------------------------------------------------
    # Parsing helpers
    # ------------------------------------------------------------------

    def _parse_kpm(self, line):
        if '<KPM>' not in line:
            return None
        try:
            data = line.split('<KPM> ')[1].split(' </KPM>')[0].strip()
            return json.loads(data)
        except Exception:
            return None

    def _parse_message(self, message):
        try:
            return json.loads(message)
        except Exception:
            return message

    def _update_progress_bar(self, data, bars):
        from tqdm import tqdm
        status = data.get('status', 'RUNNING')
        progress = data.get('progress', 0)
        max_val = data.get('max', 100)
        message = data.get('message', '')

        for k in list(bars.keys()):
            if k != status:
                bars[k].close()
                del bars[k]

        if status not in bars:
            bars[status] = tqdm(
                total=max_val,
                desc=f'{self.name}',
                position=0, leave=True,
                bar_format='{desc}: {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}] {postfix}',
                file=sys.stdout
            )

        pb = bars[status]
        pb.total = max_val
        pb.n = progress
        pb.set_postfix_str(message)
        pb.refresh()

    # ------------------------------------------------------------------
    # Output value access
    # ------------------------------------------------------------------

    def get_output_value(self, out_name):
        param = self.outputs.get(out_name)
        return param.value if param else None
