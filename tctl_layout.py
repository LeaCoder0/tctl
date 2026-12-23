"""Layout as code for Terminator — used by `tctl layout …`.

A layout is a Python file in ~/.config/tctl/layouts/<name>.py that assigns
`layout`, built from these (they are injected; no import needed):

    pane(cwd=None, cmd=None, title=None, profile=None)
        cwd omitted: the folder the window is opened in (or, for `apply`,
        the focused pane's folder). cmd runs first; the shell stays after it.
    row(*children, ratios=None)      side by side, left to right
    column(*children, ratios=None)   stacked, top to bottom
        ratios: shares of the first n-1 children (the last gets the rest),
        e.g. row(a, b, ratios=[0.62]). Default: equal.
    tab(label, root)
    window(*tabs, maximised=False, fullscreen=False, size=None, profile=None)
        profile: the Terminator profile for panes that don't name one.

Example:
    CLAUDE = "claude"
    layout = window(
        tab("work", row(pane(cmd=CLAUDE), column(pane(), pane()), ratios=[0.62])),
        maximised=True)
"""
import datetime
import os
import pwd
import shlex
import shutil

LAYOUT_DIR = os.path.expanduser('~/.config/tctl/layouts')
TERMINATOR_CONF = os.path.expanduser('~/.config/terminator/config')


class LayoutError(Exception):
    pass


class Pane:
    def __init__(self, cwd=None, cmd=None, title=None, profile=None):
        self.cwd, self.cmd, self.title, self.profile = cwd, cmd, title, profile


class Split:
    def __init__(self, kind, children, ratios=None):
        if not children:
            raise LayoutError('%s() needs at least one child' % kind)
        for c in children:
            if not isinstance(c, (Pane, Split)):
                raise LayoutError('%s() children must be pane/row/column, got %r' % (kind, c))
        n = len(children)
        if ratios is None:
            shares = [1.0 / n] * n
        else:
            ratios = [float(r) for r in ratios]
            if len(ratios) == n:
                total = sum(ratios)
                shares = [r / total for r in ratios]
            elif len(ratios) == n - 1 and 0 < sum(ratios) < 1 and all(r > 0 for r in ratios):
                shares = ratios + [1.0 - sum(ratios)]
            else:
                raise LayoutError('%s(): ratios must be %d shares that sum below 1 '
                                  '(or %d weights)' % (kind, n - 1, n))
        self.kind, self.children, self.shares = kind, list(children), shares


class Tab:
    def __init__(self, label, root):
        if not isinstance(root, (Pane, Split)):
            raise LayoutError('tab(%r, …): root must be pane/row/column' % label)
        self.label, self.root = label, root


class Window:
    def __init__(self, tabs, maximised=False, fullscreen=False, size=None, profile=None):
        if not tabs:
            raise LayoutError('window() needs at least one tab')
        self.tabs, self.maximised, self.fullscreen = list(tabs), maximised, fullscreen
        self.size, self.profile = size, profile


def pane(cwd=None, cmd=None, title=None, profile=None):
    return Pane(cwd, cmd, title, profile)


def row(*children, ratios=None):
    return Split('row', children, ratios)


def column(*children, ratios=None):
    return Split('column', children, ratios)


def tab(label, root):
    return Tab(label, root)


def window(*tabs, maximised=False, fullscreen=False, size=None, profile=None):
    tabs = [t if isinstance(t, Tab) else Tab('', t) for t in tabs]
    return Window(tabs, maximised, fullscreen, size, profile)


BUILDERS = {'pane': pane, 'row': row, 'column': column, 'tab': tab, 'window': window}


# ---------------------------------------------------------------- files

def path(name):
    if os.sep in name or name.endswith('.py'):
        return os.path.abspath(os.path.expanduser(name))
    return os.path.join(LAYOUT_DIR, name + '.py')


def names():
    try:
        return sorted(f[:-3] for f in os.listdir(LAYOUT_DIR) if f.endswith('.py'))
    except OSError:
        return []


def load(name):
    file = path(name)
    if not os.path.exists(file):
        raise LayoutError('no layout %r (%s); see `tctl layout ls`' % (name, file))
    ns = dict(BUILDERS, __file__=file, __name__='tctl_layout_file')
    with open(file) as fh:
        code = compile(fh.read(), file, 'exec')
    exec(code, ns)
    lay = ns.get('layout')
    if isinstance(lay, (Tab, Pane, Split)):
        lay = window(lay)
    if not isinstance(lay, Window):
        raise LayoutError('%s must assign `layout = window(...)`' % file)
    return lay


# ---------------------------------------------------------------- conversions

def _binary(node):
    """Pane/Split -> nested binary dict, as TermCtl's layout_apply takes it."""
    if isinstance(node, Pane):
        return {'pane': {'cwd': node.cwd and os.path.expanduser(node.cwd), 'cmd': node.cmd,
                         'title': node.title, 'profile': node.profile}}
    kids, shares = node.children, node.shares
    if len(kids) == 1:
        return _binary(kids[0])
    rest = Split(node.kind, kids[1:], [s / sum(shares[1:]) for s in shares[1:]])
    return {'split': node.kind, 'ratio': round(shares[0], 4),
            'children': [_binary(kids[0]), _binary(rest)]}


def to_tree(win):
    return {'profile': win.profile, 'maximised': win.maximised,
            'tabs': [{'label': t.label, 'root': _binary(t.root)} for t in win.tabs]}


def login_shell():
    return pwd.getpwuid(os.getuid()).pw_shell or '/bin/sh'


def shell_cmd(init=None):
    """The command a pane runs: the login shell, interactive; with `init`,
    fish runs it first (-C) and stays as the pane's shell afterwards."""
    shell = login_shell()
    if init and os.path.basename(shell) == 'fish':
        return '%s -C %s' % (shell, shlex.quote(init))
    if init:
        return '%s -c %s' % (shell, shlex.quote(init + '; exec ' + shell + ' -i'))
    return shell


def _equal(shares):
    return max(shares) - min(shares) < 0.02


def short_name(name):
    return os.path.splitext(os.path.basename(name))[0]


def _num(x):
    return ('%.4f' % x).rstrip('0').rstrip('.')


def to_terminator(win, shell_cmd=shell_cmd):
    """Window -> a Terminator [layouts] section (dict of dicts of strings)."""
    out = {'window0': {'type': 'Window', 'parent': '', 'order': '0',
                       'maximised': str(bool(win.maximised)),
                       'fullscreen': str(bool(win.fullscreen))}}
    if win.size:
        out['window0']['size'] = [str(win.size[0]), str(win.size[1])]
    count = {'split': 0, 'pane': 0}

    def add(node, parent, order):
        b = node
        if 'pane' in b:
            count['pane'] += 1
            name = 'pane%d' % count['pane']
            p = b['pane']
            item = {'type': 'Terminal', 'parent': parent, 'order': str(order)}
            profile = p.get('profile') or win.profile
            if profile:
                item['profile'] = profile
            item['command'] = shell_cmd(p.get('cmd'))
            if p.get('cwd'):
                item['directory'] = p['cwd']
            if p.get('title'):
                item['title'] = p['title']
            out[name] = item
            return
        count['split'] += 1
        name = 'split%d' % count['split']
        out[name] = {'type': 'HPaned' if b['split'] == 'row' else 'VPaned',
                     'parent': parent, 'order': str(order), 'ratio': _num(b['ratio'])}
        for i, child in enumerate(b['children']):
            add(child, name, i)

    tree = to_tree(win)
    if len(tree['tabs']) == 1:
        add(tree['tabs'][0]['root'], 'window0', 0)
    else:
        out['tabs'] = {'type': 'Notebook', 'parent': 'window0', 'order': '0',
                       'labels': [t['label'] or '' for t in tree['tabs']]}
        for i, t in enumerate(tree['tabs']):
            add(t['root'], 'tabs', i)
    return out


def install(section_name, section, conf=TERMINATOR_CONF):
    """Write a layout into Terminator's config (dated backup if it changes)."""
    from configobj import ConfigObj
    before = open(conf).read() if os.path.exists(conf) else ''
    c = ConfigObj(conf, encoding='utf-8')
    c.setdefault('layouts', {})[section_name] = section
    c.filename = None
    after = '\n'.join(l.decode() if isinstance(l, bytes) else l for l in c.write()) + '\n'
    if after == before:
        return None
    backup = None
    if before:
        backup = '%s.bak.%s' % (conf, datetime.datetime.now().strftime('%Y-%m-%d-%H%M%S'))
        shutil.copy2(conf, backup)
    with open(conf, 'w', encoding='utf-8') as fh:
        fh.write(after)
    return backup


# ---------------------------------------------------------------- show / save

def _short(p):
    home = os.path.expanduser('~')
    return '~' + p[len(home):] if p and p.startswith(home) else p


def describe(win):
    lines = ['window%s%s' % (' (maximised)' if win.maximised else '',
                             ', profile %s' % win.profile if win.profile else '')]

    def walk(node, prefix, last):
        branch, ext = ('└─ ', '   ') if last else ('├─ ', '│  ')
        if isinstance(node, Pane):
            bits = [x for x in ('cwd ' + _short(os.path.expanduser(node.cwd)) if node.cwd else '',
                                'cmd: ' + node.cmd if node.cmd else '',
                                'title ' + node.title if node.title else '',
                                'profile ' + node.profile if node.profile else '') if x]
            lines.append(prefix + branch + 'pane' + ('  ' + '  '.join(bits) if bits else ''))
            return
        shares = '' if _equal(node.shares) else \
            ' [' + ' '.join(_num(round(s, 3)) for s in node.shares) + ']'
        lines.append(prefix + branch + node.kind + shares)
        for i, c in enumerate(node.children):
            walk(c, prefix + ext, i == len(node.children) - 1)

    for i, t in enumerate(win.tabs):
        last = i == len(win.tabs) - 1
        lines.append(('└─ ' if last else '├─ ') + 'tab ' + repr(t.label))
        walk(t.root, '   ' if last else '│  ', True)
    return '\n'.join(lines)


def _flatten(node):
    """Binary tree from TermCtl's `tree` op -> Pane/Split, merging chains of
    same-direction splits back into one row()/column()."""
    if 'pane' in node:
        p = node['pane']
        return Pane(p.get('cwd'), p.get('cmd'), p.get('title'), p.get('profile'))
    a, b = node['children']
    first, rest = _flatten(a), _flatten(b)
    r = node.get('ratio', 0.5)
    if isinstance(rest, Split) and rest.kind == node['split']:
        return Split(node['split'], [first] + rest.children,
                     [r] + [s * (1 - r) for s in rest.shares])
    return Split(node['split'], [first, rest], [r, 1 - r])


def to_source(tree, name):
    """TermCtl `tree` result -> layout file source."""
    name = short_name(name)
    tabs = [(t['label'], _flatten(t['root'])) for t in tree['tabs']]
    profiles = {}

    def count(n):
        if isinstance(n, Pane):
            profiles[n.profile] = profiles.get(n.profile, 0) + 1
        else:
            for c in n.children:
                count(c)
    for _l, root in tabs:
        count(root)
    default_profile = max(profiles, key=profiles.get) if profiles else None
    cmds = {}

    def collect(n):
        if isinstance(n, Pane):
            if n.cmd:
                cmds[n.cmd] = cmds.get(n.cmd, 0) + 1
        else:
            for c in n.children:
                collect(c)
    for _l, root in tabs:
        collect(root)
    consts = {c: 'CMD%d' % (i + 1) for i, c in enumerate(sorted(k for k, v in cmds.items() if v > 1))}

    def src(n, indent):
        pad = ' ' * indent
        if isinstance(n, Pane):
            args = []
            if n.cwd:
                args.append(repr(_short(n.cwd)))
            if n.cmd:
                args.append('cmd=' + consts.get(n.cmd, repr(n.cmd)))
            if n.title:
                args.append('title=%r' % n.title)
            if n.profile and n.profile != default_profile:
                args.append('profile=%r' % n.profile)
            return 'pane(%s)' % ', '.join(args)
        inner = (',\n' + pad + '    ').join(src(c, indent + 4) for c in n.children)
        ratios = '' if _equal(n.shares) else ',\n%s    ratios=[%s]' % (
            pad, ', '.join(_num(round(s, 3)) for s in n.shares[:-1]))
        return '%s(\n%s    %s%s)' % (n.kind, pad, inner, ratios)

    out = ['"""Layout %r — saved by `tctl layout save` on %s.' % (name, datetime.date.today()),
           'Open with `tctl layout open %s [DIR]`, add to a running window with' % name,
           '`tctl layout apply %s`. Builders: pane/row/column/tab/window."""' % name, '']
    for cmd, const in consts.items():
        out.append('%s = %r' % (const, cmd))
    if consts:
        out.append('')
    out.append('layout = window(')
    for label, root in tabs:
        out.append('    tab(%r, %s),' % (label, src(root, 8)))
    tail = []
    if tree.get('maximised'):
        tail.append('maximised=True')
    if default_profile and default_profile != 'default':
        tail.append('profile=%r' % default_profile)
    if tail:
        out.append('    ' + ', '.join(tail) + ',')
    out.append(')')
    return '\n'.join(out) + '\n'
