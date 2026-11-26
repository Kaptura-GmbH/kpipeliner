"""Pipeline externs: named values in `<pipeline>/extern/<name>.yaml` (`value: "..."`).

`uuid` is one of them (it names the cache folder, cache/<uuid>/). Node code reads them as
`self.extern['name']`; a node INPUT whose value is `extern.<name>` gets that extern's current
value when the node runs (resolved by the runner, no dependency, no cache) — that is what
an extern node on the GUI canvas wires into an input. Values are stored as text.
"""
import json
import os
import re

from kpipeline.src import kyaml

EXTERN_DIR = 'extern'
NAME_RE = re.compile(r'^\w+$')
REF_RE = re.compile(r'^extern\.(\w+)$')


def extern_ref(name):
    """The input value that stands for extern `name`."""
    return f'extern.{name}'


def extern_ref_name(value):
    """`name` when `value` is an `extern.<name>` reference, else None."""
    if isinstance(value, str):
        m = REF_RE.match(value.strip())
        if m:
            return m.group(1)
    return None


def _dir(pipeline_dir=None):
    return os.path.join(pipeline_dir or os.getcwd(), EXTERN_DIR)


def read_extern(name, pipeline_dir=None):
    """(True, value) or (False, None) when there is no such extern."""
    path = os.path.join(_dir(pipeline_dir), f'{name}.yaml')
    if not NAME_RE.match(str(name)) or not os.path.exists(path):
        return False, None
    try:
        with open(path) as f:
            data = kyaml.load(f) or {}
    except Exception:
        return False, None
    if not isinstance(data, dict) or 'value' not in data:
        return False, None
    return True, data['value']


def list_externs(pipeline_dir=None):
    """[{name, value}] of every extern of the pipeline, sorted by name (uuid first)."""
    d = _dir(pipeline_dir)
    out = []
    if os.path.isdir(d):
        for fname in sorted(os.listdir(d)):
            name, ext = os.path.splitext(fname)
            if ext != '.yaml' or not NAME_RE.match(name):
                continue
            found, value = read_extern(name, pipeline_dir)
            if found:
                out.append({'name': name, 'value': value})
    out.sort(key=lambda e: (e['name'] != 'uuid', e['name']))
    return out


def write_extern(name, value, pipeline_dir=None):
    """Create or change extern `name` (value stored as text, atomically)."""
    if not NAME_RE.match(str(name)):
        raise ValueError(f'Extern name {name!r} must be letters, digits or _ only.')
    d = _dir(pipeline_dir)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f'{name}.yaml')
    # A JSON string is a valid YAML double-quoted scalar: `value: "..."`, like uuid.yaml.
    text = f'value: {json.dumps("" if value is None else str(value), ensure_ascii=False)}\n'
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        f.write(text)
    os.replace(tmp, path)


def delete_extern(name, pipeline_dir=None):
    """Remove extern `name`; False when it did not exist."""
    if not NAME_RE.match(str(name)):
        return False
    path = os.path.join(_dir(pipeline_dir), f'{name}.yaml')
    if not os.path.exists(path):
        return False
    os.remove(path)
    return True
