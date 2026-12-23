"""Terminator plugin: a control socket, so the `tctl` CLI can script Terminator.

Each Terminator process listens on $XDG_RUNTIME_DIR/terminator-ctl/<pid>.sock
(directory 0700, socket 0600: only you can reach it, nothing on the network).
Protocol: one JSON object per line in, one JSON object per line out:
    {"op": "ls"}  ->  {"ok": true, "result": ...}  or  {"ok": false, "error": "..."}
`events` keeps the connection open and streams one JSON object per line.

The listener sits in Terminator's own GLib main loop: no thread, no CPU while
idle. A 300 ms poller and VTE output signals run only while some `wait` or
`events` client is connected.

Ops
  ls, send, capture, run (wait via the fish hook, or a generic fallback),
  split, tab_new, tab_rename, focus, swap, close        panes and tabs
  wait (match / quiet / done / claude), events          event-style scripting
  tree, layout_apply                                    layout as code
  reload                                                re-import plugin code
  _hook                                                 fish hook for run --wait
Pane specs: "" / "." = the caller's pane (TERMINATOR_UUID), else the focused
pane; "T.P" = tab T, pane P (1-based, as `tctl ls` prints); a hex prefix of a
pane id; anything else = exact pane title.

Reload-safe: state lives in module globals that survive importlib.reload
(the module dict is reused), and every GLib callback dispatches by name to
the newest code. Toggle in Preferences > Plugins ("TermCtl").
The command-line side is tctl.py.
"""
import atexit
import importlib
import json
import os
import pwd
import re
import shlex
import socket
import sys
import time

from gi.repository import GLib, Gtk, Vte

from terminatorlib import plugin
from terminatorlib.config import Config
from terminatorlib.factory import Factory
from terminatorlib.terminator import Terminator
from terminatorlib.util import enumerate_descendants, get_config_dir

AVAILABLE = ['TermCtl']

MOD = __name__
RUN_DIR = os.path.join(os.environ.get('XDG_RUNTIME_DIR') or '/run/user/%d' % os.getuid(),
                       'terminator-ctl')
SOCK = os.path.join(RUN_DIR, '%d.sock' % os.getpid())
HOOK_FILE = os.path.expanduser('~/.config/fish/conf.d/tctl.fish')
SESSIONS = os.path.expanduser('~/.claude/sessions')
MAX_REQUEST = 1 << 20
POLL_MS = 300
OUTPUT_EVENT_MS = 500
MATCH_CHECK_MS = 120
MATCH_MAX_ROWS = 3000

# typed before a `run` command: end-of-line, then kill to line start, so text
# already sitting at the prompt (fish keeps a line that failed to parse) is
# not glued onto the command. Same keys in fish, bash and zsh (emacs mode).
CLEAR_LINE = '\x05\x15'

KEYS = {'enter': '\r', 'tab': '\t', 'esc': '\x1b', 'escape': '\x1b',
        'backspace': '\x7f', 'space': ' ', 'up': '\x1b[A', 'down': '\x1b[B',
        'right': '\x1b[C', 'left': '\x1b[D', 'home': '\x1b[H', 'end': '\x1b[F',
        'pageup': '\x1b[5~', 'pagedown': '\x1b[6~', 'delete': '\x1b[3~'}

# ---- state that must survive `tctl reload` (module dict is reused) --------
_server = globals().get('_server')
_waiters = globals().get('_waiters', {})        # run --wait via fish hook
_watches = globals().get('_watches', [])        # wait / run fallback
_subs = globals().get('_subs', [])              # events subscribers
_poll = globals().get('_poll', {'id': None, 'seen': None})
_disk = globals().get('_disk', {'mtime': None, 'plugins': []})
_atexit_done = globals().get('_atexit_done', False)
_holds = globals().get('_holds', {})            # id(conn) -> GLib source id


def _cb(name):
    """A GLib callback that always runs the newest version of `name`."""
    return lambda *a: getattr(sys.modules[MOD], name)(*a)


class CtlError(Exception):
    pass


# ---------------------------------------------------------------- helpers

def _bare(uuid):
    return str(uuid).replace('urn:uuid:', '')


def _windows():
    return Terminator().windows


def _tabs(window):
    """[(label, page widget)] for a window; a window without tabs is one tab."""
    child = window.get_child()
    if child is None:
        return []
    if Factory().isinstance(child, 'Notebook'):
        out = []
        for i in range(child.get_n_pages()):
            page = child.get_nth_page(i)
            label = child.get_tab_label(page)
            text = label.get_custom_label() if label else None
            out.append((text or (label.label.get_text() if label else ''), page))
        return out
    return [('', child)]


def _panes(page):
    if Factory().isinstance(page, 'Terminal'):
        return [page]
    return enumerate_descendants(page)[1]


def _layout():
    """[(window index, tab index, pane index, label, terminal)], 1-based."""
    out = []
    for w, window in enumerate(_windows(), 1):
        for t, (label, page) in enumerate(_tabs(window), 1):
            for p, term in enumerate(_panes(page), 1):
                out.append((w, t, p, label, term))
    return out


def _focused():
    term = Terminator().last_focused_term
    return term if term in Terminator().terminals else None


def _pane(spec, caller=None):
    spec = (spec or '').strip()
    terms = Terminator().terminals
    if spec in ('', '.'):
        if caller:
            for term in terms:
                if _bare(term.uuid) == _bare(caller):
                    return term
        term = _focused()
        if term:
            return term
        raise CtlError('no current pane (not called from a pane, nothing focused)')
    layout = _layout()
    parts = spec.split('.')
    if all(x.isdigit() for x in parts) and len(parts) in (2, 3):
        nums = [int(x) for x in parts]
        if len(nums) == 2:
            nums = [1] + nums
        for w, t, p, _l, term in layout:
            if [w, t, p] == nums:
                return term
        raise CtlError('no pane %s (see `tctl ls`)' % spec)
    hexs = spec.lower().replace('-', '')
    if len(hexs) >= 4 and all(c in '0123456789abcdef' for c in hexs):
        hits = [t for t in terms if t.uuid.hex.startswith(hexs)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise CtlError('pane id %s is ambiguous' % spec)
    hits = [t for t in terms if (t.titlebar.get_custom_string() or '') == spec]
    if len(hits) == 1:
        return hits[0]
    raise CtlError('no pane matches %r' % spec if not hits else 'title %r is ambiguous' % spec)


def _position(term):
    for w, t, p, label, other in _layout():
        if other is term:
            return w, t, p, label
    return None, None, None, None


def _pos_str(term):
    w, t, p, _l = _position(term)
    if w is None:
        return None
    return '%d.%d' % (t, p) if w == 1 else '%d.%d.%d' % (w, t, p)


def _inspect(term):
    """(job pids, innermost shell pid, job pids + descendants) or None."""
    import session_resume as ar  # shares the /proc logic; sits in this directory
    try:
        root = int(term.pid)
        fg = os.tcgetpgrp(term.vte.get_pty().get_fd())
    except (OSError, AttributeError, TypeError, ValueError):
        return None
    return ar._inspect(root, fg)


def _proc_info(term):
    """(cwd, foreground command or None, claude session or None, shell, idle)."""
    import session_resume as ar
    info = _inspect(term)
    if info is None:
        return None, None, None, None, False
    job, inner, under = info
    try:
        cwd = os.readlink('/proc/%d/cwd' % inner)
    except OSError:
        cwd = None
    command = ' | '.join(shlex.join(ar._argv(p)) for p in job) or None
    session = None
    hit = ar._claude(under)
    if hit and '--resume' in hit[0]:
        session = shlex.split(hit[0])[-1]
    return cwd, command, session, inner, not job


def _claude_proc(under):
    """(pid, session id) of a claude among `under` that has a session file."""
    for pid in sorted(under):
        try:
            with open(os.path.join(SESSIONS, '%d.json' % pid)) as fh:
                sess = json.load(fh)
        except (OSError, ValueError):
            continue
        if sess.get('pid') == pid and sess.get('sessionId'):
            return pid, sess['sessionId']
    return None


def _claude_status(pid):
    try:
        with open(os.path.join(SESSIONS, '%d.json' % pid)) as fh:
            return json.load(fh).get('status')
    except (OSError, ValueError):
        return None


def _drain():
    """Let VTE read everything already written to its pty."""
    for _ in range(200):
        if not Gtk.events_pending():
            break
        Gtk.main_iteration_do(False)


def _rows(vte, start, end_row, end_col=None):
    cols = vte.get_column_count()
    text, _len = vte.get_text_range_format(Vte.Format.TEXT, start, 0, end_row,
                                           cols if end_col is None else end_col)
    lines = (text or '').split('\n')
    while lines and not lines[-1].strip():
        lines.pop()
    return '\n'.join(l.rstrip() for l in lines)


def _bottom(vte):
    adj = vte.get_vadjustment()
    _col, cur = vte.get_cursor_position()
    return max(cur, int(adj.get_value()) + vte.get_row_count() - 1)


def _login_shell():
    return pwd.getpwuid(os.getuid()).pw_shell or '/bin/sh'


def _argv_for(cmd):
    """argv for a new pane: the login shell, running `cmd` first if given and
    staying open afterwards (fish -C). Handy for launchers."""
    shell = _login_shell()
    if not cmd:
        return None
    if os.path.basename(shell) == 'fish':
        return [shell, '-C', cmd]
    return [shell, '-c', cmd + '; exec ' + shlex.quote(shell) + ' -i']


def _new_terminal(cwd, cmd, profile, title=None):
    term = Factory().make('Terminal')
    if cwd:
        term.set_cwd(os.path.expanduser(cwd))
    if profile:
        term.force_set_profile(None, profile)
    if title:
        term.titlebar.set_custom_string(title)
    term.spawn_child(init_command=_argv_for(cmd))
    return term


def _start_time(pid):
    try:
        with open('/proc/%d/stat' % pid) as fh:
            ticks = int(fh.read().rsplit(')', 1)[1].split()[19])
        with open('/proc/stat') as fh:
            btime = int(next(l for l in fh if l.startswith('btime')).split()[1])
        return btime + ticks / os.sysconf('SC_CLK_TCK')
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def _fish_hooked(shell):
    """True if `shell` is a fish that started after the tctl hook existed."""
    try:
        if os.path.basename(os.readlink('/proc/%d/exe' % shell)) != 'fish':
            return False
    except (OSError, TypeError):
        return False
    if not os.path.exists(HOOK_FILE):
        return False
    started = _start_time(shell)
    return started is not None and started >= os.path.getmtime(os.path.realpath(HOOK_FILE))


# ---------------------------------------------------------------- pane ops

def op_ls(req):
    out = []
    focused = _focused()
    for w, t, p, label, term in _layout():
        cwd, command, session, _shell, _idle = _proc_info(term)
        out.append({
            'pos': '%d.%d' % (t, p) if w == 1 else '%d.%d.%d' % (w, t, p),
            'window': w, 'tab': t, 'pane': p, 'tab_label': label,
            'id': _bare(term.uuid), 'title': term.titlebar.get_custom_string() or '',
            'window_title': term.get_window_title() or '',
            'cwd': cwd, 'command': command, 'claude_session': session,
            'focused': term is focused,
            'window_active': bool(term.get_toplevel().is_active()),
            'visible': term in term.get_toplevel().get_visible_terminals(),
            'size': [term.vte.get_column_count(), term.vte.get_row_count()],
        })
    return {'pid': os.getpid(), 'panes': out}


def op_send(req):
    term = _pane(req.get('pane'), req.get('caller'))
    data = req.get('text') or ''
    for key in req.get('keys') or []:
        k = key.lower()
        if k in KEYS:
            data += KEYS[k]
        elif k.startswith(('c-', 'ctrl-')) and len(k.split('-', 1)[1]) == 1:
            data += chr(ord(k[-1]) & 0x1f)
        else:
            raise CtlError('unknown key %r (C-x, enter, tab, esc, up/down/left/right, '
                           'home, end, pageup, pagedown, delete, backspace, space)' % key)
    if req.get('enter'):
        data += '\r'
    term.vte.feed_child(data.encode())
    return {'id': _bare(term.uuid), 'bytes': len(data.encode())}


def op_capture(req):
    term = _pane(req.get('pane'), req.get('caller'))
    vte = term.vte
    _drain()
    adj = vte.get_vadjustment()
    lower, top = int(adj.get_lower()), int(adj.get_value())
    rows = vte.get_row_count()
    bottom = _bottom(vte)
    if req.get('all'):
        start = lower
    elif req.get('lines'):
        lines = _rows(vte, lower, bottom).split('\n')
        return {'id': _bare(term.uuid), 'text': '\n'.join(lines[-int(req['lines']):])}
    else:
        start, bottom = top, top + rows - 1
    return {'id': _bare(term.uuid), 'text': _rows(vte, start, bottom)}


def _marker(term):
    return os.path.join(RUN_DIR, 'hook-' + _bare(term.uuid))


def op_run(req, conn):
    term = _pane(req.get('pane'), req.get('caller'))
    cmd = req.get('cmd') or ''
    if not cmd.strip() or '\n' in cmd or '\r' in cmd:
        raise CtlError('run takes a single-line command')
    if not req.get('wait'):
        term.vte.feed_child((CLEAR_LINE + cmd + '\r').encode())
        return {'id': _bare(term.uuid), 'waiting': False}
    _cwd, command, _s, shell, idle = _proc_info(term)
    if not idle:
        raise CtlError('pane is busy running %r; --wait needs an idle shell prompt' % command)
    key = _bare(term.uuid)
    if key in _waiters or any(w['term'] is term and w['kind'] == 'run' for w in _watches):
        raise CtlError('another `run --wait` is already waiting on this pane')
    if _fish_hooked(shell):
        with open(_marker(term), 'w'):
            pass
        _waiters[key] = {'conn': conn, 'start': None, 'term': term}
        _hold(conn)
        term.vte.feed_child((CLEAR_LINE + cmd + '\r').encode())
        return None   # reply comes from the hook
    # Generic fallback (bash, zsh, an old fish): watch the pane's process
    # tree; output = rows after the typed command up to the new prompt. The
    # exit status is unknown here.
    vte = term.vte
    _drain()
    col, row = vte.get_cursor_position()
    cols = max(vte.get_column_count(), 1)
    start = row + 1 + (col + len(cmd)) // cols
    _add_watch({'kind': 'run', 'conn': conn, 'term': term, 'start': start,
                'grace': 1.0, 't0': time.monotonic(), 'seen_busy': False})
    vte.feed_child((CLEAR_LINE + cmd + '\r').encode())
    return None


def op_hook(req):
    key = _bare(req.get('uuid', ''))
    waiter = _waiters.get(key)
    if waiter is None:          # a waiter that gave up; just clear its marker
        try:
            os.unlink(os.path.join(RUN_DIR, 'hook-' + key))
        except OSError:
            pass
        return {'stale': True}
    vte = waiter['term'].vte
    _drain()
    col, row = vte.get_cursor_position()
    if req.get('event') == 'preexec':
        # the cursor is either still at the end of the typed command or
        # already at the start of the next line, depending on timing
        waiter['start'] = row + 1 if col else row
        return {}
    # fish runs postexec before drawing the prompt, so the cursor sits right
    # after the command's output: rows [start, row), plus row up to col.
    start = waiter['start'] if waiter['start'] is not None else row
    if col:
        output = _rows(vte, start, row, col)
    else:
        output = _rows(vte, start, row - 1) if row > start else ''
    del _waiters[key]
    try:
        os.unlink(_marker(waiter['term']))
    except OSError:
        pass
    _reply(waiter['conn'], {'ok': True, 'result': {
        'id': key, 'status': int(req.get('status', 0)), 'output': output}})
    return {}


def op_split(req):
    term = _pane(req.get('pane'), req.get('caller'))
    where = req.get('where', 'right')
    if where not in ('right', 'left', 'below', 'above'):
        raise CtlError('split where: right, left, below or above')
    cwd = req.get('cwd') or _proc_info(term)[0] or term.get_cwd()
    sibling = _new_terminal(cwd, req.get('cmd'), term.get_profile(), req.get('title'))
    term.get_parent().split_axis(term, where in ('below', 'above'), cwd, sibling,
                                 where in ('right', 'below'))
    return {'id': _bare(sibling.uuid), 'pos': _pos_str(sibling)}


def _window(idx):
    windows = _windows()
    idx = int(idx or 1)
    if not 1 <= idx <= len(windows):
        raise CtlError('no window %d' % idx)
    return windows[idx - 1]


def _add_tab(window, term, label):
    if not window.is_child_notebook():
        Factory().make('Notebook', window=window)
    notebook = window.get_child()
    notebook.newtab(widget=term)
    if label:
        notebook.get_tab_label(term).set_custom_label(label, force=True)
    return notebook.page_num(term) + 1


def op_tab_new(req):
    window = _window(req.get('window'))
    ref = _focused() if _focused() in window.get_terminals() else window.get_terminals()[0]
    cwd = req.get('cwd') or _proc_info(ref)[0]
    term = _new_terminal(cwd, req.get('cmd'), ref.get_profile())
    tab = _add_tab(window, term, req.get('title'))
    return {'id': _bare(term.uuid), 'tab': tab}


def op_tab_rename(req):
    term = _pane(req.get('pane'), req.get('caller')) if not req.get('tab') else None
    tab = req.get('tab')
    if term is not None:
        _w, tab, _p, _l = _position(term)
        window = term.get_toplevel()
    else:
        window = _window(req.get('window'))
    notebook = window.get_child()
    if not Factory().isinstance(notebook, 'Notebook'):
        raise CtlError('that window has no tabs')
    tab = int(tab)
    if not 1 <= tab <= notebook.get_n_pages():
        raise CtlError('no tab %d' % tab)
    notebook.get_tab_label(notebook.get_nth_page(tab - 1)).set_custom_label(req['title'], force=True)
    return {'tab': tab, 'title': req['title']}


def _show(term):
    window = term.get_toplevel()
    child = window.get_child()
    if Factory().isinstance(child, 'Notebook'):
        for i in range(child.get_n_pages()):
            if term in _panes(child.get_nth_page(i)):
                child.set_current_page(i)
    window.present()
    term.grab_focus()


def op_focus(req):
    term = _pane(req.get('pane'), req.get('caller'))
    _show(term)
    return {'id': _bare(term.uuid)}


def op_swap(req):
    import pane_swap as ps
    term = _pane(req.get('pane'), req.get('caller'))
    other_spec = req.get('other', '')
    if other_spec in ('left', 'right', 'up', 'down'):
        other = ps._neighbour(term.get_toplevel(), term, other_spec)
        if other is None:
            raise CtlError('no pane %s of that one' % other_spec)
    else:
        other = _pane(other_spec)
    if other is term:
        raise CtlError('cannot swap a pane with itself')
    if not ps._swap(term, other):
        raise CtlError('both panes must be inside splits')
    return {'swapped': [_bare(term.uuid), _bare(other.uuid)]}


def op_close(req):
    term = _pane(req.get('pane'), req.get('caller'))
    _cwd, command, _s, _sh, idle = _proc_info(term)
    if not idle and not req.get('force'):
        raise CtlError('pane is running %r; add --force to close it anyway' % command)
    key = _bare(term.uuid)
    term.close()
    return {'closed': key}


# ---------------------------------------------------------------- wait / events
#
# Per-pane tracking (attributes on the Terminal, refreshed by the poller):
#   _tc_fg      foreground process group      _tc_jobs   foreground job pids
#   _tc_cmd     foreground command string      _tc_claude (pid, session) or None
#   _tc_cstat   claude status (busy/idle)      _tc_title  window title
#   _tc_out     monotonic time of last output  _tc_cc     contents-changed id

def _track(term, full=False):
    """Refresh a pane's tracking; returns a list of (type, extra) changes."""
    changes = []
    try:
        fg = os.tcgetpgrp(term.vte.get_pty().get_fd())
    except (OSError, AttributeError):
        return changes
    jobs = getattr(term, '_tc_jobs', None)
    gone = jobs and any(not os.path.exists('/proc/%d' % p) for p in jobs)
    if full or jobs is None or fg != getattr(term, '_tc_fg', None) or gone:
        import session_resume as ar
        info = _inspect(term)
        if info is not None:
            job, _inner, under = info
            cmd = ' | '.join(shlex.join(ar._argv(p)) for p in job) or None
            old = getattr(term, '_tc_cmd', None)
            if jobs is not None and cmd != old:
                if old:
                    changes.append(('command-done', {'command': old}))
                if cmd:
                    changes.append(('command-start', {'command': cmd}))
            term._tc_jobs, term._tc_cmd = job, cmd
            term._tc_claude = _claude_proc(under)
        term._tc_fg = fg
    claude = getattr(term, '_tc_claude', None)
    status = _claude_status(claude[0]) if claude else None
    old = getattr(term, '_tc_cstat', None)
    if status != old and status in ('busy', 'idle') and old is not None:
        changes.append(('claude-' + status, {'session': claude[1]}))
    term._tc_cstat = status if status in ('busy', 'idle') else old if claude else None
    title = term.get_window_title() or ''
    if getattr(term, '_tc_title', None) not in (None, title):
        changes.append(('title', {'title': title}))
    term._tc_title = title
    return changes


def _send(conn, obj):
    try:
        conn.setblocking(True)
        conn.sendall((json.dumps(obj) + '\n').encode())
        return True
    except OSError:
        return False


def _emit(etype, term=None, **extra):
    ev = dict({'type': etype, 'time': time.time()}, **extra)
    if term is not None:
        ev.update(id=_bare(term.uuid), pos=_pos_str(term))
    for sub in list(_subs):
        if sub['types'] and etype not in sub['types']:
            continue
        if sub['panes'] and (term is None or _bare(term.uuid) not in sub['panes']):
            continue
        if not _send(sub['conn'], ev):
            _drop(sub['conn'])
        elif sub.get('once'):
            _drop(sub['conn'])


def _hold(conn):
    """Watch a held-open connection so a client that goes away is dropped."""
    if id(conn) not in _holds:
        _holds[id(conn)] = GLib.io_add_watch(
            conn.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
            _cb('_on_held'), conn)


def _unhold(conn):
    """Remove the watch before the fd is closed: a closed fd number gets
    reused by the next client, and a stale watch would eat its request."""
    src = _holds.pop(id(conn), None)
    if src is not None:
        GLib.source_remove(src)


def _on_held(fd, cond, conn):
    try:
        data = conn.recv(4096)
    except BlockingIOError:
        return True
    except OSError:
        data = b''
    if data:
        return True   # clients don't send anything after the request; ignore
    _holds.pop(id(conn), None)   # returning False removes this source
    _drop(conn)
    return False


def _drop(conn):
    for sub in [s for s in _subs if s['conn'] is conn]:
        _subs.remove(sub)
    for w in [w for w in _watches if w['conn'] is conn]:
        _watches.remove(w)
    for key, w in list(_waiters.items()):
        if w['conn'] is conn:
            del _waiters[key]
            try:
                os.unlink(_marker(w['term']))
            except OSError:
                pass
    _unhold(conn)
    try:
        conn.close()
    except OSError:
        pass
    _sync()


def _wants_output(term):
    if any(s for s in _subs if (not s['types'] or 'output' in s['types'])
           and (not s['panes'] or _bare(term.uuid) in s['panes'])):
        return True
    return any(w['term'] is term and w['kind'] in ('match', 'quiet') for w in _watches)


def _sync():
    """Start/stop the poller and connect/disconnect output signals so that
    nothing runs unless a wait or events client needs it."""
    active = bool(_subs or _watches)
    if active and _poll['id'] is None:
        for term in Terminator().terminals:
            _track(term, full=True)
        _poll['seen'] = {_bare(t.uuid) for t in Terminator().terminals}
        _poll['focus'] = _focused()
        _poll['id'] = GLib.timeout_add(POLL_MS, _cb('_on_poll'))
    elif not active and _poll['id'] is not None:
        GLib.source_remove(_poll['id'])
        _poll['id'] = None
    for term in Terminator().terminals:
        want = active and _wants_output(term)
        cc = getattr(term, '_tc_cc', None)
        if want and cc is None:
            term._tc_out = time.monotonic()
            term._tc_cc = term.vte.connect('contents-changed', _cb('_on_contents'), term)
        elif not want and cc is not None:
            try:
                term.vte.disconnect(cc)
            except Exception:
                pass
            term._tc_cc = None


def _on_contents(vte, term):
    term._tc_out = time.monotonic()
    if getattr(term, '_tc_out_pending', False) is False and any(
            (not s['types'] or 'output' in s['types']) for s in _subs):
        term._tc_out_pending = True
        GLib.timeout_add(OUTPUT_EVENT_MS, _cb('_flush_output'), term)
    for w in _watches:
        if w['term'] is term and w['kind'] == 'match' and not w.get('pending'):
            w['pending'] = True
            GLib.timeout_add(MATCH_CHECK_MS, _cb('_check_match'), w)


def _flush_output(term):
    term._tc_out_pending = False
    if term in Terminator().terminals:
        _emit('output', term)
    return False


def _check_match(w):
    w['pending'] = False
    if w not in _watches:
        return False
    vte = w['term'].vte
    bottom = _bottom(vte)
    start = max(w['start'], bottom - MATCH_MAX_ROWS)
    for line in _rows(vte, start, bottom).split('\n'):
        m = w['regex'].search(line)
        if m:
            _finish(w, {'line': line, 'match': m.group(0), 'groups': list(m.groups())})
            break
    return False


def _finish(w, result):
    if w in _watches:
        _watches.remove(w)
    result = dict({'id': _bare(w['term'].uuid), 'pos': _pos_str(w['term'])}, **result)
    _reply(w['conn'], {'ok': True, 'result': result})
    _sync()


def _add_watch(w):
    _watches.append(w)
    _hold(w['conn'])
    _sync()


def _on_poll():
    now = time.monotonic()
    terms = list(Terminator().terminals)
    ids = {_bare(t.uuid): t for t in terms}
    for key in set(ids) - (_poll['seen'] or set()):
        _track(ids[key], full=True)
        _emit('opened', ids[key])
    for key in (_poll['seen'] or set()) - set(ids):
        _emit('closed', None, id=key)
    _poll['seen'] = set(ids)
    focus = _focused()
    if focus is not None and focus is not _poll.get('focus'):
        _emit('focus', focus)
    _poll['focus'] = focus
    for term in terms:
        for etype, extra in _track(term):
            _emit(etype, term, **extra)
    for w in list(_watches):
        term = w['term']
        if term not in terms:
            _finish(w, {'closed': True})
            continue
        kind = w['kind']
        if kind == 'quiet' and now - getattr(term, '_tc_out', now) >= w['secs']:
            _finish(w, {'quiet': w['secs']})
        elif kind in ('done', 'run'):
            busy = bool(getattr(term, '_tc_jobs', None))
            w['seen_busy'] = w['seen_busy'] or busy
            if not busy and (w['seen_busy'] or now - w['t0'] >= w['grace']):
                if kind == 'done':
                    _finish(w, {'done': True})
                else:
                    _drain()
                    _col, row = term.vte.get_cursor_position()
                    out = _rows(term.vte, w['start'], row - 1) if row > w['start'] else ''
                    _finish(w, {'status': None, 'output': out})
        elif kind == 'claude':
            status = getattr(term, '_tc_cstat', None)
            w['seen_busy'] = w['seen_busy'] or status == 'busy'
            if status == 'idle' and (w['seen_busy'] or now - w['t0'] >= w['grace']):
                _finish(w, {'claude': 'idle'})
    if not (_subs or _watches):
        _poll['id'] = None
        _sync()
        return False
    return True


def op_wait(req, conn):
    term = _pane(req.get('pane'), req.get('caller'))
    kind = req.get('kind')
    w = {'kind': kind, 'conn': conn, 'term': term, 't0': time.monotonic(),
         'seen_busy': False, 'grace': float(req.get('grace') if req.get('grace') is not None
                                            else (3.0 if kind == 'claude' else 0.0))}
    if kind == 'match':
        try:
            w['regex'] = re.compile(req['regex'])
        except (re.error, KeyError) as e:
            raise CtlError('bad --match regex: %s' % e)
        vte = term.vte
        _drain()
        if req.get('any'):
            w['start'] = int(vte.get_vadjustment().get_value())
        else:
            _col, row = vte.get_cursor_position()
            w['start'] = row
    elif kind == 'quiet':
        w['secs'] = float(req.get('secs') or 2.0)
    elif kind == 'done':
        pass
    elif kind == 'claude':
        _track(term, full=True)
        if not getattr(term, '_tc_claude', None):
            raise CtlError('no claude session in that pane (or it has not been used yet)')
    else:
        raise CtlError('wait needs one of --match, --quiet, --done, --claude-idle')
    _add_watch(w)
    if kind == 'match' and req.get('any'):
        GLib.idle_add(_cb('_check_match'), w)
    return None


def op_events(req, conn):
    panes = None
    if req.get('panes'):
        panes = {_bare(_pane(p, req.get('caller')).uuid) for p in req['panes']}
    types = set(req.get('types') or []) or None
    known = {'opened', 'closed', 'focus', 'title', 'output', 'command-start',
             'command-done', 'claude-busy', 'claude-idle'}
    if types and types - known:
        raise CtlError('unknown event type(s): %s (known: %s)'
                       % (', '.join(sorted(types - known)), ', '.join(sorted(known))))
    _subs.append({'conn': conn, 'panes': panes, 'types': types, 'once': bool(req.get('once'))})
    _send(conn, {'type': 'subscribed', 'time': time.time(), 'pid': os.getpid()})
    _hold(conn)
    _sync()
    return None


# ---------------------------------------------------------------- layouts

def _ratio(paned):
    alloc = paned.get_allocation()
    total = alloc.width if Factory().isinstance(paned, 'HPaned') else alloc.height
    span = max(total - paned.get_handlesize(), 1)
    return round(min(max(paned.get_position() / span, 0.05), 0.95), 3)


def _restart_cmd(term):
    """A command that recreates what runs in the pane, for saving a layout:
    claude (without --resume), follow commands, else None."""
    import session_resume as ar
    init, directory = ar._restart(term)
    if init and init.startswith('claude'):
        argv = shlex.split(init)
        if '--resume' in argv:
            i = argv.index('--resume')
            del argv[i:i + 2]
        init = shlex.join(argv)
    return init, directory


def _node(widget):
    if Factory().isinstance(widget, 'Terminal'):
        cmd, cwd = _restart_cmd(widget)
        return {'pane': {'cwd': cwd, 'cmd': cmd,
                         'title': widget.titlebar.get_custom_string() or None,
                         'profile': widget.get_profile()}}
    children = [c for c in widget.get_children() if c is not None]
    return {'split': 'row' if Factory().isinstance(widget, 'HPaned') else 'column',
            'ratio': _ratio(widget), 'children': [_node(c) for c in children]}


def op_tree(req):
    window = _window(req.get('window'))
    return {'maximised': bool(getattr(window, 'ismaximised', False)),
            'size': list(window.get_size()),
            'tabs': [{'label': _custom_label(window, page), 'root': _node(page)}
                     for _label, page in _tabs(window)]}


def _custom_label(window, page):
    """A tab's label only if someone set it (else Terminator shows the
    window title there, which is not worth saving)."""
    child = window.get_child()
    if not Factory().isinstance(child, 'Notebook'):
        return ''
    label = child.get_tab_label(page)
    return (label.get_custom_label() if label else None) or ''


def _first_leaf(node):
    return node if 'pane' in node else _first_leaf(node['children'][0])


def _make_leaf(leaf, cwd, profile):
    p = leaf['pane']
    return _new_terminal(p.get('cwd') or cwd, p.get('cmd'), p.get('profile') or profile,
                         p.get('title'))


def _build(node, term, cwd, profile, papers):
    if 'pane' in node:
        return [term]
    a, b = node['children']
    sibling = _make_leaf(_first_leaf(b), cwd, profile)
    term.get_parent().split_axis(term, node['split'] == 'column', cwd, sibling, True)
    paned = term.get_parent()
    paned.ratio = float(node.get('ratio', 0.5))
    papers.append(paned)
    return _build(a, term, cwd, profile, papers) + _build(b, sibling, cwd, profile, papers)


def op_layout_apply(req):
    window = _window(req.get('window'))
    ref = _focused() if _focused() in window.get_terminals() else window.get_terminals()[0]
    cwd = req.get('cwd') or _proc_info(ref)[0]
    profile = req.get('profile')
    made = []
    for tab in req.get('tabs') or []:
        first = _make_leaf(_first_leaf(tab['root']), cwd, profile)
        num = _add_tab(window, first, tab.get('label'))
        papers = []
        panes = _build(tab['root'], first, cwd, profile, papers)
        window.set_pos_by_ratio = True
        for paned in papers:
            paned.set_position_by_ratio()
        _drain()
        window.set_pos_by_ratio = False
        made.append({'tab': num, 'panes': [_bare(t.uuid) for t in panes]})
    return {'tabs': made}


# ---------------------------------------------------------------- reload

def _disk_plugins(force=False):
    path = Config().base.get_config_filename()
    mtime = os.path.getmtime(path)
    if force or mtime != _disk['mtime']:
        from configobj import ConfigObj
        plugins = ConfigObj(path, encoding='utf-8').get('global_config', {}) \
            .get('enabled_plugins', [])
        _disk.update(mtime=mtime, plugins=plugins if isinstance(plugins, list)
                     else [x.strip() for x in plugins.split(',') if x.strip()])
    return list(_disk['plugins'])


def _reload_profiles():
    """Re-read [profiles] from the config file the way Terminator's own
    loader does (configspec + validator, so values get their real types),
    replace the in-memory profiles, and re-apply them to every pane.
    Returns {profile: [changed keys]}. Profiles in use but gone from the file
    are kept."""
    from copy import copy
    from configobj import ConfigObj
    from validate import Validator
    from terminatorlib.config import DEFAULTS
    base = Config().base
    parser = ConfigObj(base.get_config_filename(), configspec=base.defaults_to_configspec())
    parser.validate(Validator(), preserve_errors=True)
    changed = {}
    for name in parser.get('profiles', {}):
        fresh = copy(DEFAULTS['profiles']['default'])
        fresh.update(parser['profiles'][name])
        old = base.profiles.get(name, {})
        diff = sorted(k for k in set(fresh) | set(old) if fresh.get(k) != old.get(k))
        if diff:
            changed[name] = diff
        base.profiles[name] = fresh
    if changed:
        Terminator().reconfigure()
    return changed


def op_reload(req):
    """Re-import plugin code from ~/.config/terminator/plugins, re-read
    enabled_plugins and [profiles] from the config file (profiles are
    re-applied to open panes), re-create plugin instances and reconnect
    existing panes to reloadable hooks."""
    from terminatorlib.plugin import PluginRegistry
    plugdir = os.path.join(get_config_dir(), 'plugins')
    if plugdir not in sys.path:
        sys.path.insert(0, plugdir)
    names = sorted(f[:-3] for f in os.listdir(plugdir)
                   if f.endswith('.py') and f != '__init__.py')
    rank = {'_tc_hooks': 0, 'session_resume': 1, MOD: 3}
    names.sort(key=lambda n: (rank.get(n, 2), n))
    want = set(req.get('plugins') or [])
    reloaded, failed = [], {}
    for name in names:
        mod = sys.modules.get(name)
        if want and name not in want and not (set(getattr(mod, 'AVAILABLE', [])) & want):
            continue
        try:
            if mod is not None:
                importlib.reload(mod)
            else:
                importlib.import_module(name)
            reloaded.append(name)
        except Exception as e:
            failed[name] = '%s: %s' % (type(e).__name__, e)
    # The rest runs in the module as it is *now*: if this file was just
    # reloaded, the new code finishes the job (not this older function).
    return getattr(sys.modules[MOD], '_finish_reload')(names, reloaded, failed)


def _finish_reload(names, reloaded, failed):
    from terminatorlib.plugin import PluginRegistry
    enabled = _disk_plugins(force=True)
    Config()['enabled_plugins'] = enabled
    try:
        profiles = _reload_profiles()
    except Exception as e:
        profiles = {}
        failed['profiles'] = '%s: %s' % (type(e).__name__, e)
    registry = PluginRegistry()
    registry.load_plugins()          # make sure the registry is initialised
    for item in list(registry.instances or {}):
        if item not in enabled:
            try:
                registry.instances.pop(item).unload()
            except Exception as e:
                failed[item] = 'unload: %s: %s' % (type(e).__name__, e)
    registry.load_plugins(force=True)
    rebound = 0
    hooks = sys.modules.get('_tc_hooks')
    if hooks is not None:
        # a plugin whose classes are all disabled keeps no hooks (owner =
        # module name, by convention); reloading re-installs them
        for name in names:
            avail = getattr(sys.modules.get(name), 'AVAILABLE', None)
            if avail and not set(avail) & set(enabled):
                hooks.uninstall(name)
        rebound = hooks.rebind(Terminator().terminals)
    return {'reloaded': reloaded, 'failed': failed, 'enabled': enabled,
            'instances': sorted(registry.instances or {}), 'rebound': rebound,
            'profiles': profiles}


OPS = {'ls': op_ls, 'send': op_send, 'capture': op_capture, 'split': op_split,
       'tab_new': op_tab_new, 'tab_rename': op_tab_rename, 'focus': op_focus,
       'swap': op_swap, 'close': op_close, '_hook': op_hook, 'tree': op_tree,
       'layout_apply': op_layout_apply, 'reload': op_reload}
HELD_OPS = {'run': op_run, 'wait': op_wait, 'events': op_events}


# ---------------------------------------------------------------- server

def _reply(conn, obj):
    _unhold(conn)
    try:
        conn.setblocking(True)
        conn.sendall((json.dumps(obj) + '\n').encode())
    except OSError:
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def _enabled():
    """Enabled in Terminator's in-memory config, or in the config file on
    disk. The second case covers a Terminator that was already running when
    TermCtl was installed: it imports new plugin files whenever a pane is
    created, but never re-reads enabled_plugins."""
    if 'TermCtl' in (Config()['enabled_plugins'] or []):
        return True
    try:
        return 'TermCtl' in _disk_plugins()
    except Exception:
        return False


def _handle(conn, line):
    try:
        req = json.loads(line)
        op = req.get('op')
        if not _enabled():
            raise CtlError('TermCtl is disabled in Preferences > Plugins')
        if op in HELD_OPS:
            result = HELD_OPS[op](req, conn)
            if result is None:
                return            # held open; answered later
        elif op in OPS:
            result = OPS[op](req)
        else:
            raise CtlError('unknown op %r' % op)
        _reply(conn, {'ok': True, 'result': result})
    except CtlError as e:
        _reply(conn, {'ok': False, 'error': str(e)})
    except Exception as e:  # never let a bad request take Terminator down
        _reply(conn, {'ok': False, 'error': '%s: %s' % (type(e).__name__, e)})


def _on_client(fd, cond, conn, buf):
    try:
        chunk = conn.recv(65536)
    except BlockingIOError:
        return True
    except OSError:
        conn.close()
        return False
    if not chunk:
        conn.close()
        return False
    buf += chunk
    if b'\n' in buf:
        _handle(conn, buf.split(b'\n', 1)[0].decode())
        return False
    if len(buf) > MAX_REQUEST:
        _reply(conn, {'ok': False, 'error': 'request too large'})
        return False
    return True


def _on_accept(fd, cond, server):
    try:
        conn, _addr = server.accept()
    except OSError:
        return True
    conn.setblocking(False)
    GLib.io_add_watch(conn.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP,
                      _cb('_on_client'), conn, bytearray())
    return True


def _cleanup():
    for path in [SOCK] + [_marker(w['term']) for w in _waiters.values()]:
        try:
            os.unlink(path)
        except OSError:
            pass


def _start():
    global _server, _atexit_done
    if _server is not None:
        return
    os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
    os.chmod(RUN_DIR, 0o700)
    try:
        os.unlink(SOCK)
    except OSError:
        pass
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        server.bind(SOCK)
    finally:
        os.umask(old)
    server.listen(16)
    server.setblocking(False)
    GLib.io_add_watch(server.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN,
                      _cb('_on_accept'), server)
    _server = server
    if not _atexit_done:
        atexit.register(_cb('_cleanup'))
        _atexit_done = True


# Start on import, not only from TermCtl(): a Terminator that started before
# TermCtl existed imports this file the next time it creates a pane, but only
# instantiates plugins listed in the enabled_plugins it read at startup.
if _enabled():
    _start()


class TermCtl(plugin.Plugin):
    capabilities = []

    def __init__(self):
        plugin.Plugin.__init__(self)
        # Terminator re-creates plugins for every new terminal; the server is
        # started once per process and kept (waiters survive re-creation).
        _start()
