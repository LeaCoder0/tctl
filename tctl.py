#!/usr/bin/python3
"""tctl — script Terminator from the command line (via the TermCtl plugin).

Panes and tabs
  tctl ls                                  windows / tabs / panes
  tctl send [-p PANE] [--enter] [-k KEY]… [TEXT]
                                           type into a pane (keys: C-c, enter,
                                           tab, esc, up, down, left, right, …)
  tctl capture [-p PANE] [-n LINES | --all]
  tctl run [-p PANE] [--wait [--timeout S]] CMD…
                                           type CMD + Enter; --wait prints its
                                           output and exits with its status
                                           (status only in fish panes)
  tctl split [-p PANE] [right|left|below|above] [--cmd C] [--cwd D] [--title T]
  tctl tab new [--title T] [--cmd C] [--cwd D] [--window N]
  tctl tab rename [-p PANE | --tab N [--window N]] TITLE
  tctl focus [-p PANE]
  tctl swap [-p PANE] OTHER                OTHER = a pane, or left/right/up/down
  tctl close [-p PANE] [--force]

Events
  tctl wait [-p PANE] --match REGEX [--any]   new output matches (prints the line)
  tctl wait [-p PANE] --quiet [SECS]          no output for SECS (default 2)
  tctl wait [-p PANE] --done                  the running command finishes
  tctl wait [-p PANE] --claude-idle           the pane's claude finishes its turn
            [--grace S] [--timeout S]         (exit 124 on timeout)
  tctl events [-p PANE]… [-t TYPE]… [--once]  JSON lines: opened closed focus
                                           title output command-start
                                           command-done claude-busy claude-idle

Layouts (as code: ~/.config/tctl/layouts/NAME.py)
  tctl layout ls | show NAME
  tctl layout open NAME [DIR]              new window
  tctl layout apply NAME [--cwd D] [--window N]
                                           add the layout's tabs to a window
  tctl layout save NAME [--window N] [--force]
                                           write a window out as a layout file

Plugins
  tctl reload [PLUGIN…]                    re-import plugin code, re-read
                                           enabled_plugins and profiles (applied
                                           to open panes); no new pane needed

PANE: omitted or "." = the pane tctl runs in (else the focused pane);
"T.P" = tab T pane P as `tctl ls` prints (W.T.P with several windows);
an id prefix (≥4 hex chars); or an exact pane title.

Global: --json (machine output), --instance PID (pick a Terminator process;
needed outside Terminator when several run). Each Terminator process listens
on $XDG_RUNTIME_DIR/terminator-ctl/<pid>.sock (TermCtl plugin).
"""
import argparse
import json
import os
import socket
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import tctl_layout  # noqa: E402

RUN_DIR = os.path.join(os.environ.get('XDG_RUNTIME_DIR') or '/run/user/%d' % os.getuid(),
                       'terminator-ctl')


class Fail(Exception):
    pass


# ---------------------------------------------------------------- instances

def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def instances():
    out = []
    try:
        names = os.listdir(RUN_DIR)
    except OSError:
        return out
    for name in names:
        if name.endswith('.sock') and name[:-5].isdigit():
            pid = int(name[:-5])
            if _alive(pid):
                out.append(pid)
            else:
                try:
                    os.unlink(os.path.join(RUN_DIR, name))
                except OSError:
                    pass
    return sorted(out)


def home_instance():
    """The Terminator process this tctl runs under, if any."""
    live = set(instances())
    pid = os.getppid()
    while pid > 1:
        if pid in live:
            return pid
        try:
            with open('/proc/%d/stat' % pid) as fh:
                pid = int(fh.read().rsplit(')', 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return None
    return None


def _connect(pid, req, timeout):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(os.path.join(RUN_DIR, '%d.sock' % pid))
        sock.sendall((json.dumps(req) + '\n').encode())
    except socket.timeout:
        sock.close()
        raise TimeoutError
    except OSError as e:
        sock.close()
        raise Fail('cannot reach Terminator %d: %s' % (pid, e))
    return sock


def _check(resp, op):
    if not resp.get('ok'):
        err = resp.get('error', 'unknown error')
        if err == "unknown op %r" % op:
            err += (' — that Terminator runs an older TermCtl; split a pane once (then '
                    'close it) to upgrade it in place, no restart needed')
        raise Fail(err)
    return resp['result']


def call(pid, req, timeout=10):
    sock = _connect(pid, req, timeout)
    buf = b''
    try:
        while not buf.endswith(b'\n'):
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    except socket.timeout:
        raise TimeoutError
    except OSError as e:
        raise Fail('Terminator %d: %s' % (pid, e))
    finally:
        sock.close()
    if not buf:
        raise Fail('Terminator %d closed the connection' % pid)
    return _check(json.loads(buf), req.get('op'))


def stream(pid, req):
    """Yield JSON objects from a held-open connection (events)."""
    sock = _connect(pid, req, None)
    buf = b''
    try:
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                return
            buf += chunk
            while b'\n' in buf:
                line, buf = buf.split(b'\n', 1)
                obj = json.loads(line)
                if 'ok' in obj:            # an error reply instead of events
                    _check(obj, req.get('op'))
                    return
                yield obj
    finally:
        sock.close()


def targets(args):
    """[(pid, caller uuid or None)] to try, in order."""
    live = instances()
    if not live:
        raise Fail('no Terminator with the TermCtl plugin is running (TermCtl must be in '
                   'enabled_plugins; a Terminator that was already running picks it up the '
                   'next time it creates a pane: split once, then close the new pane)')
    home = home_instance()
    caller = os.environ.get('TERMINATOR_UUID')
    if args.instance:
        if args.instance not in live:
            raise Fail('no TermCtl socket for Terminator %d' % args.instance)
        return [(args.instance, caller if home == args.instance else None)]
    if home:
        return [(home, caller)] + [(p, None) for p in live if p != home]
    return [(p, None) for p in live]


def relative(spec):
    spec = (spec or '').strip()
    return spec in ('', '.') or all(x.isdigit() for x in spec.split('.'))


def one_target(args, what):
    tries = targets(args)
    if len(tries) > 1 and tries[0][1] is None and not args.instance:
        raise Fail('several Terminator processes are running (%s); pass --instance PID for %s'
                   % (', '.join(str(p) for p, _ in tries), what))
    return tries[0]


def dispatch(args, req, timeout=10):
    tries = targets(args)
    if relative(req.get('pane')) and len(tries) > 1 and tries[0][1] is None and not args.instance:
        raise Fail('several Terminator processes are running (%s); pass --instance PID '
                   'or an id/title pane spec' % ', '.join(str(p) for p, _ in tries))
    if relative(req.get('pane')):
        tries = tries[:1]
    last = None
    for pid, caller in tries:
        try:
            return call(pid, dict(req, caller=caller), timeout)
        except Fail as e:
            last = e
            if 'no pane' not in str(e):
                raise
    raise last


# ---------------------------------------------------------------- output

def short_home(path):
    home = os.path.expanduser('~')
    return '~' + path[len(home):] if path and path.startswith(home) else (path or '')


def print_ls(results):
    multi = len(results) > 1
    for pid, res in results:
        if multi:
            print('Terminator %d' % pid)
        rows = []
        last_tab = None
        for p in res['panes']:
            tab = (p['window'], p['tab'])
            label = p['tab_label'] if tab != last_tab else ''
            last_tab = tab
            what = p['command'] or ''
            if p['claude_session']:
                what = 'claude  [session %s]' % p['claude_session'][:8]
            rows.append(('*' if p['focused'] else ' ', p['pos'], p['id'][:8], label,
                         p['title'], short_home(p['cwd']), what))
        widths = [max(len(r[i]) for r in rows) for i in range(6)] if rows else []
        for r in rows:
            print(('  ' if multi else '') + '  '.join(
                [r[0] + r[1].ljust(widths[1])] + [r[i].ljust(widths[i]) for i in range(2, 6)] + [r[6]]).rstrip())


# ---------------------------------------------------------------- parser

def build_parser():
    ap = argparse.ArgumentParser(prog='tctl', description='Script Terminator (TermCtl plugin).',
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split('\n\n', 1)[1])
    ap.add_argument('--json', action='store_true', help='machine-readable output')
    ap.add_argument('--instance', type=int, metavar='PID', help='Terminator process to talk to')
    sub = ap.add_subparsers(dest='verb', required=True)

    def pane(p):
        p.add_argument('-p', '--pane', default='', metavar='PANE',
                       help='"." (default: this pane / focused), T.P, id prefix, or title')

    sub.add_parser('ls', help='list windows, tabs and panes')

    p = sub.add_parser('send', help='type text / keys into a pane')
    pane(p)
    p.add_argument('--enter', action='store_true', help='press Enter after the text')
    p.add_argument('-k', '--key', action='append', default=[], metavar='KEY',
                   help='send a key after the text (repeatable): C-c, enter, tab, esc, up, …')
    p.add_argument('text', nargs='?', default='')

    p = sub.add_parser('capture', help='print a pane\'s text')
    pane(p)
    g = p.add_mutually_exclusive_group()
    g.add_argument('-n', '--lines', type=int, metavar='N', help='last N lines')
    g.add_argument('--all', action='store_true', help='whole scrollback')

    p = sub.add_parser('run', help='type a command + Enter, optionally wait for it')
    pane(p)
    p.add_argument('--wait', action='store_true', help='wait, print output, exit with its status')
    p.add_argument('--timeout', type=float, metavar='S', help='give up after S seconds (exit 124)')
    p.add_argument('command', nargs=argparse.REMAINDER)

    p = sub.add_parser('split', help='split a pane')
    pane(p)
    p.add_argument('where', nargs='?', default='right', choices=['right', 'left', 'below', 'above'])
    p.add_argument('--cmd', help='command to run in the new pane (shell stays after it)')
    p.add_argument('--cwd', help='folder for the new pane (default: the pane\'s folder)')
    p.add_argument('--title', help='title for the new pane')

    p = sub.add_parser('tab', help='new / rename tabs')
    tsub = p.add_subparsers(dest='tabcmd', required=True)
    t = tsub.add_parser('new', help='open a tab')
    t.add_argument('--title')
    t.add_argument('--cmd')
    t.add_argument('--cwd')
    t.add_argument('--window', type=int, default=1, metavar='N')
    t = tsub.add_parser('rename', help='rename a tab')
    pane(t)
    t.add_argument('--tab', type=int, metavar='N', help='tab number instead of the pane\'s tab')
    t.add_argument('--window', type=int, default=1, metavar='N')
    t.add_argument('title')

    p = sub.add_parser('focus', help='focus a pane (switches tab, raises window)')
    pane(p)

    p = sub.add_parser('swap', help='swap two panes')
    pane(p)
    p.add_argument('other', help='pane spec, or left/right/up/down')

    p = sub.add_parser('close', help='close a pane')
    pane(p)
    p.add_argument('--force', action='store_true', help='close even if something is running')

    p = sub.add_parser('wait', help='block until something happens in a pane')
    pane(p)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument('--match', metavar='REGEX', help='new output matches REGEX (prints the line)')
    g.add_argument('--quiet', nargs='?', const=2.0, type=float, metavar='SECS',
                   help='no output for SECS seconds (default 2)')
    g.add_argument('--done', action='store_true', help='the running command finishes')
    g.add_argument('--claude-idle', action='store_true', help="the pane's claude finishes its turn")
    p.add_argument('--any', action='store_true', help='--match also looks at what is on screen now')
    p.add_argument('--grace', type=float, metavar='S',
                   help='--done/--claude-idle: if the pane is not busy within S seconds, count it '
                        'as done (defaults 0 / 3)')
    p.add_argument('--timeout', type=float, metavar='S', help='give up after S seconds (exit 124)')

    p = sub.add_parser('events', help='stream events as JSON lines')
    p.add_argument('-p', '--pane', action='append', default=[], metavar='PANE',
                   help='only these panes (repeatable)')
    p.add_argument('-t', '--type', action='append', default=[], metavar='TYPE',
                   help='only these event types (repeatable)')
    p.add_argument('--once', action='store_true', help='exit after the first event')

    p = sub.add_parser('layout', help='layouts as code (~/.config/tctl/layouts)')
    lsub = p.add_subparsers(dest='laycmd', required=True)
    lsub.add_parser('ls', help='list layout files')
    t = lsub.add_parser('show', help='print a layout as a tree')
    t.add_argument('name')
    t = lsub.add_parser('open', help='open a layout in a new window')
    t.add_argument('name')
    t.add_argument('dir', nargs='?', help='folder for panes without one (default: here)')
    t = lsub.add_parser('apply', help="add a layout's tabs to a running window")
    t.add_argument('name')
    t.add_argument('--cwd', help='folder for panes without one (default: the focused pane\'s)')
    t.add_argument('--window', type=int, default=1, metavar='N')
    t = lsub.add_parser('save', help='write a window out as a layout file')
    t.add_argument('name')
    t.add_argument('--window', type=int, default=1, metavar='N')
    t.add_argument('--force', action='store_true', help='overwrite an existing file')

    p = sub.add_parser('reload', help='re-import plugin code in the running Terminator')
    p.add_argument('plugins', nargs='*', metavar='PLUGIN',
                   help='module or plugin names (default: all in ~/.config/terminator/plugins)')

    p = sub.add_parser('_hook', help=argparse.SUPPRESS)
    p.add_argument('event', choices=['preexec', 'done'])
    p.add_argument('status', nargs='?', type=int, default=0)
    return ap


# ---------------------------------------------------------------- commands

def cmd_layout(args, out):
    if args.laycmd == 'ls':
        names = tctl_layout.names()
        if args.json:
            print(json.dumps([{'name': n, 'path': tctl_layout.path(n)} for n in names], indent=1))
        else:
            for n in names:
                print(n)
            if not names:
                print('(no layouts in %s)' % tctl_layout.LAYOUT_DIR, file=sys.stderr)
        return 0
    if args.laycmd == 'save':
        file = tctl_layout.path(args.name)
        if os.path.exists(file) and not args.force:
            raise Fail('%s exists; add --force to overwrite' % file)
        pid, _caller = one_target(args, 'layout save')
        tree = call(pid, {'op': 'tree', 'window': args.window})
        os.makedirs(os.path.dirname(file), exist_ok=True)
        with open(file, 'w') as fh:
            fh.write(tctl_layout.to_source(tree, args.name))
        tctl_layout.load(file)   # prove it loads back
        print(json.dumps({'path': file}) if args.json else file)
        return 0
    try:
        lay = tctl_layout.load(args.name)
    except tctl_layout.LayoutError as e:
        raise Fail(str(e))
    except Exception as e:
        raise Fail('%s: %s: %s' % (tctl_layout.path(args.name), type(e).__name__, e))
    if args.laycmd == 'show':
        print(json.dumps(tctl_layout.to_tree(lay), indent=1) if args.json
              else tctl_layout.describe(lay))
        return 0
    if args.laycmd == 'open':
        where = os.path.abspath(os.path.expanduser(args.dir or '.'))
        if not os.path.isdir(where):
            raise Fail('%s is not a folder' % where)
        section = 'tctl-' + tctl_layout.short_name(args.name)
        backup = tctl_layout.install(section, tctl_layout.to_terminator(lay))
        subprocess.Popen(['terminator', '-u', '-l', section], cwd=where, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        if args.json:
            print(json.dumps({'layout': section, 'dir': where, 'backup': backup}))
        else:
            print('opening layout %s in %s%s' % (section, where,
                                                  ' (config backup: %s)' % backup if backup else ''))
        return 0
    if args.laycmd == 'apply':
        tree = tctl_layout.to_tree(lay)
        pid, caller = one_target(args, 'layout apply')
        res = call(pid, {'op': 'layout_apply', 'window': args.window, 'tabs': tree['tabs'],
                         'profile': tree['profile'], 'caller': caller,
                         'cwd': args.cwd and os.path.abspath(os.path.expanduser(args.cwd))},
                   timeout=60)
        if args.json:
            print(json.dumps(res, indent=1))
        else:
            for t in res['tabs']:
                print('tab %d  %d panes' % (t['tab'], len(t['panes'])))
        return 0
    return 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    out = lambda res: print(json.dumps(res, indent=1)) if args.json else None

    try:
        if args.verb == '_hook':
            home = home_instance()
            uuid = os.environ.get('TERMINATOR_UUID')
            if home and uuid:
                try:
                    call(home, {'op': '_hook', 'event': args.event, 'uuid': uuid,
                                'status': args.status}, timeout=3)
                except (Fail, TimeoutError):
                    pass
            return 0

        if args.verb == 'ls':
            tries = targets(args)
            # inside a pane: that Terminator; outside: every running one
            pids = [tries[0][0]] if args.instance or tries[0][1] else [p for p, _ in tries]
            results = [(pid, call(pid, {'op': 'ls'})) for pid in pids]
            if args.json:
                print(json.dumps([r for _p, r in results], indent=1))
            else:
                print_ls(results)
            return 0

        if args.verb == 'send':
            if not args.text and not args.key and not args.enter:
                raise Fail('nothing to send (give TEXT, --enter or -k KEY)')
            out(dispatch(args, {'op': 'send', 'pane': args.pane, 'text': args.text,
                                'keys': args.key, 'enter': args.enter}))
            return 0

        if args.verb == 'capture':
            res = dispatch(args, {'op': 'capture', 'pane': args.pane, 'lines': args.lines,
                                  'all': args.all})
            print(json.dumps(res, indent=1) if args.json else res['text'])
            return 0

        if args.verb == 'run':
            cmd = ' '.join(args.command).strip()
            if not cmd:
                raise Fail('run: no command given')
            req = {'op': 'run', 'pane': args.pane, 'cmd': cmd, 'wait': args.wait}
            try:
                res = dispatch(args, req, timeout=args.timeout if args.wait else 10)
            except TimeoutError:
                print('tctl: timed out; the command is still running in the pane', file=sys.stderr)
                return 124
            if not args.wait:
                out(res)
                return 0
            if args.json:
                print(json.dumps(res, indent=1))
            elif res['output']:
                print(res['output'])
            return res['status'] if res.get('status') is not None else 0

        if args.verb == 'split':
            res = dispatch(args, {'op': 'split', 'pane': args.pane, 'where': args.where,
                                  'cmd': args.cmd, 'cwd': args.cwd, 'title': args.title})
            print(json.dumps(res, indent=1) if args.json else '%s  %s' % (res['pos'], res['id'][:8]))
            return 0

        if args.verb == 'tab':
            if args.tabcmd == 'new':
                res = dispatch(args, {'op': 'tab_new', 'pane': '.', 'title': args.title,
                                      'cmd': args.cmd, 'cwd': args.cwd, 'window': args.window})
                print(json.dumps(res, indent=1) if args.json else 'tab %d  %s' % (res['tab'], res['id'][:8]))
            else:
                out(dispatch(args, {'op': 'tab_rename', 'pane': args.pane, 'tab': args.tab,
                                    'window': args.window, 'title': args.title}))
            return 0

        if args.verb in ('focus', 'close'):
            out(dispatch(args, {'op': args.verb, 'pane': args.pane,
                                'force': getattr(args, 'force', False)}))
            return 0

        if args.verb == 'swap':
            out(dispatch(args, {'op': 'swap', 'pane': args.pane, 'other': args.other}))
            return 0

        if args.verb == 'wait':
            kind = ('match' if args.match is not None else 'quiet' if args.quiet is not None
                    else 'done' if args.done else 'claude')
            req = {'op': 'wait', 'pane': args.pane, 'kind': kind, 'regex': args.match,
                   'any': args.any, 'secs': args.quiet, 'grace': args.grace}
            try:
                res = dispatch(args, req, timeout=args.timeout)
            except TimeoutError:
                print('tctl: timed out waiting', file=sys.stderr)
                return 124
            if args.json:
                print(json.dumps(res, indent=1))
            elif kind == 'match':
                print(res['line'])
            return 1 if res.get('closed') else 0

        if args.verb == 'events':
            pid, caller = one_target(args, 'events')
            try:
                for ev in stream(pid, {'op': 'events', 'panes': args.pane, 'types': args.type,
                                       'once': args.once, 'caller': caller}):
                    if ev.get('type') == 'subscribed':
                        continue
                    print(json.dumps(ev), flush=True)
                    if args.once:
                        break
            except KeyboardInterrupt:
                return 130
            return 0

        if args.verb == 'layout':
            return cmd_layout(args, out)

        if args.verb == 'reload':
            pid, _caller = one_target(args, 'reload')
            res = call(pid, {'op': 'reload', 'plugins': args.plugins}, timeout=30)
            if args.json:
                print(json.dumps(res, indent=1))
            else:
                print('reloaded: %s' % (', '.join(res['reloaded']) or '-'))
                print('enabled:  %s' % ', '.join(res['instances']))
                for prof, keys in sorted((res.get('profiles') or {}).items()):
                    print('profile %s: %s' % (prof, ', '.join(keys)))
                if res['rebound']:
                    print('reconnected %d pane handler(s) to the reloadable hooks' % res['rebound'])
                for name, err in res['failed'].items():
                    print('FAILED %s: %s' % (name, err), file=sys.stderr)
            return 1 if res['failed'] else 0
    except Fail as e:
        print('tctl: %s' % e, file=sys.stderr)
        return 1
    except TimeoutError:
        print('tctl: Terminator did not answer in time', file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
