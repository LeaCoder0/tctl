"""Terminator plugin: snapshot a window so a launcher script can resume it later.

Only acts when Terminator was started with TCTL_RESUME_STATE set to the
snapshot file for that folder. Every few seconds, and when the window is
closed, it writes the window's full layout (tabs, splits, ratios, tab labels,
each pane's folder and profile) plus, per pane, what to restart:

  claude          -> `claude --resume <session-id>` in the session's folder
                     (session id from ~/.claude/sessions/<pid>.json), keeping
                     --dangerously-skip-permissions / --model if they were set;
                     a claude never used yet comes back as plain `claude`
  follow commands -> re-run as typed: tail -f/-F, journalctl -f, watch,
                     less +F, docker|podman|kubectl logs -f, optionally piped
                     through plain filters (grep, rg, awk, sed, jq, cut, ccze)
  anything else   -> plain shell in that folder (nothing else is replayed)

Your launcher turns the snapshot back into a layout. Toggle in Preferences >
Plugins ("SessionResume").
"""
import json
import os
import shlex
import time

from gi.repository import GLib

from terminatorlib import plugin
from terminatorlib.config import Config
from terminatorlib.terminator import Terminator

AVAILABLE = ['SessionResume']

STATE = os.environ.get('TCTL_RESUME_STATE')
INTERVAL = 5          # seconds between snapshots
WARMUP = 15           # don't snapshot before panes have started their commands
SESSIONS = os.path.expanduser('~/.claude/sessions')

SHELLS = {'fish', 'bash', 'zsh', 'sh', 'dash'}
FILTERS = {'grep', 'egrep', 'fgrep', 'rg', 'awk', 'gawk', 'sed', 'jq', 'cut',
           'tr', 'ccze', 'cat', 'column'}
_started = time.monotonic()
_closing = False


def _enabled():
    return STATE and 'SessionResume' in Config()['enabled_plugins']


# ---------------------------------------------------------------- /proc

def _argv(pid):
    try:
        with open('/proc/%d/cmdline' % pid, 'rb') as fh:
            return [a.decode(errors='replace') for a in fh.read().split(b'\0') if a]
    except OSError:
        return []


def _procs():
    """pid -> (ppid, pgrp, comm) for every process."""
    out = {}
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        try:
            with open('/proc/%s/stat' % entry) as fh:
                stat = fh.read()
        except OSError:
            continue
        comm = stat[stat.index('(') + 1:stat.rindex(')')]
        fields = stat[stat.rindex(')') + 2:].split()
        out[int(entry)] = (int(fields[1]), int(fields[2]), comm)
    return out


def _inspect(root, fg):
    """For the pane whose process is `root` (Terminator wraps a layout command
    as `$SHELL -c "<command>"`, so this is usually a wrapper shell):
    returns (job pids, innermost shell pid, job pids + all their descendants). The job is the processes in the
    foreground group `fg` started directly by a shell, minus shells, in pid
    (= pipeline) order."""
    procs = _procs()
    kids = {}
    for pid, (ppid, _pg, _c) in procs.items():
        kids.setdefault(ppid, []).append(pid)
    depth, stack = {root: 0}, [root]
    while stack:
        pid = stack.pop()
        for k in kids.get(pid, ()):
            depth[k] = depth[pid] + 1
            stack.append(k)
    is_shell = lambda p: p in procs and procs[p][2] in SHELLS
    shells = [p for p in depth if is_shell(p)]
    inner = max(shells, key=lambda p: depth[p]) if shells else root
    job = sorted(p for p in depth if p != root and procs[p][1] == fg
                 and not is_shell(p) and is_shell(procs[p][0]))
    under, stack = [], list(job)
    while stack:
        pid = stack.pop()
        under.append(pid)
        stack.extend(kids.get(pid, ()))
    return job, inner, under


# ---------------------------------------------------------------- classify

def _is_claude(argv):
    return bool(argv) and (os.path.basename(argv[0]) == 'claude'
                           or '/claude/versions/' in argv[0]
                           or (len(argv) > 1 and os.path.basename(argv[1]) == 'claude'))


def _claude(pids):
    """`claude ... [--resume <id>]` if a claude runs among `pids`, else None.
    The session file (~/.claude/sessions/<pid>.json) only exists once the
    session is in use; an unused claude comes back as a plain `claude`."""
    found = None
    for pid in sorted(pids):
        argv = _argv(pid)
        if not _is_claude(argv):
            continue
        found = found or argv
        try:
            with open(os.path.join(SESSIONS, '%d.json' % pid)) as fh:
                sess = json.load(fh)
        except (OSError, ValueError):
            continue
        if sess.get('pid') == pid and sess.get('sessionId'):
            return _claude_cmd(argv, sess['sessionId']), sess.get('cwd')
    return (_claude_cmd(found, None), None) if found else None


def _claude_cmd(argv, session):
    cmd = ['claude']
    if '--dangerously-skip-permissions' in argv:
        cmd.append('--dangerously-skip-permissions')
    if '--model' in argv[:-1]:
        cmd += ['--model', argv[argv.index('--model') + 1]]
    if session:
        cmd += ['--resume', session]
    return shlex.join(cmd)


def _is_follow(argv):
    if not argv:
        return False
    prog, args = os.path.basename(argv[0]), argv[1:]
    shortf = any(a.startswith('-') and not a.startswith('--')
                 and ('f' in a[1:] or 'F' in a[1:]) for a in args)
    follow = shortf or any(a.startswith('--follow') for a in args)
    if prog == 'tail':
        return follow
    if prog == 'journalctl':
        return '-f' in args or '--follow' in args or shortf
    if prog == 'watch':
        return True
    if prog == 'less':
        return '+F' in args
    if prog in ('docker', 'podman', 'kubectl'):
        return 'logs' in args and follow
    return False


def _follow(pids):
    stages = [_argv(p) for p in pids]
    if not stages or not _is_follow(stages[0]):
        return None
    if any(not s or os.path.basename(s[0]) not in FILTERS for s in stages[1:]):
        return None
    # fish's grep/ls wrappers add --color=auto themselves; don't stack it
    stages = [[a for a in s if a != '--color=auto'] for s in stages]
    return ' | '.join(shlex.join(s) for s in stages)


def _restart(term):
    """(init command or None, directory or None) for a pane."""
    try:
        root = int(term.pid)
        fg = os.tcgetpgrp(term.vte.get_pty().get_fd())
    except (OSError, AttributeError, TypeError, ValueError):
        return None, None
    job, inner, under = _inspect(root, fg)
    try:
        cwd = os.readlink('/proc/%d/cwd' % inner)
    except OSError:
        cwd = None
    hit = _claude(under)   # `claude` may be a wrapper around the real binary
    if hit:
        return hit[0], hit[1] or cwd
    return _follow(job), cwd


# ---------------------------------------------------------------- snapshot

def _plain(value):
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)   # uuid.UUID and friends


def snapshot():
    if _closing or not _enabled():
        return
    terminator = Terminator()
    if not terminator.terminals:
        return
    layout = _plain(terminator.describe_layout(save_cwd=True))
    by_uuid = {str(t.uuid): t for t in terminator.terminals}
    for item in layout.values():
        term = by_uuid.get(item.get('uuid')) if item.get('type') == 'Terminal' else None
        if term is None:
            continue
        init, directory = _restart(term)
        if init:
            item['init'] = init
        if directory:
            item['directory'] = directory
    data = json.dumps({'saved': time.time(), 'layout': layout}, indent=1,
                      sort_keys=True)
    try:
        with open(STATE) as fh:
            if json.load(fh).get('layout') == json.loads(data)['layout']:
                return
    except (OSError, ValueError):
        pass
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + '.tmp'
    with open(tmp, 'w') as fh:
        fh.write(data)
    os.replace(tmp, STATE)


def _tick():
    if time.monotonic() - _started >= WARMUP:
        snapshot()
    return True


def _on_delete(window, event):
    """Runs after Terminator's own delete handler, i.e. only once the close is
    confirmed (a cancelled close stops the signal before reaching us)."""
    global _closing
    if time.monotonic() - _started >= WARMUP:
        snapshot()
    _closing = True   # panes are about to die one by one; keep this snapshot
    return False


class SessionResume(plugin.Plugin):
    capabilities = []

    def __init__(self):
        plugin.Plugin.__init__(self)
        self.timer = None
        if not STATE:
            return
        self.timer = GLib.timeout_add_seconds(INTERVAL, _tick)
        # Terminator re-creates plugins whenever a terminal is made, so mark
        # windows already hooked.
        for window in Terminator().windows:
            if not getattr(window, '_session_resume_hooked', False):
                window.connect('delete-event', _on_delete)
                window._session_resume_hooked = True

    def unload(self):
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = None
