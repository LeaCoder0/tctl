"""Shared hook layer that makes Terminal-method plugins reloadable (`tctl reload`).

Terminator connects GTK signals to *bound methods* when a pane is created
(e.g. vte 'key-press-event' -> term.on_keypress). A plugin that simply
replaces Terminal.on_keypress therefore (a) only reaches panes created after
it loaded, and (b) wraps itself twice when reloaded.

Instead, a plugin calls install(owner, name, fn): Terminal.<name> becomes a
fixed trampoline (installed once per process) that calls every registered
fn(self, orig, *args) as a chain ending in Terminator's stock method.
Re-installing under the same owner replaces that link, so a reload swaps the
code in place. rebind() reconnects panes whose signals still point at the
stock method, or at an old pre-hook patch.

Not a plugin itself (AVAILABLE is empty). State lives on the Terminal class,
so it survives reloading this module too.
"""
import types

from terminatorlib.terminal import Terminal

AVAILABLE = []

# Terminal method -> the vte signal Terminator connects it to
SIGNALS = {
    'on_keypress': 'key-press-event',
    'on_vte_focus_in': 'focus-in-event',
    'on_vte_focus_out': 'focus-out-event',
}

_state = Terminal.__dict__.get('_tc_hooks')
if _state is None:
    _state = {'stock': {}, 'impls': {}, 'legacy': {}}
    Terminal._tc_hooks = _state


def _trampoline(name):
    def trampoline(self, *args):
        call = lambda *a: _state['stock'][name](self, *a)
        for fn in list(_state['impls'].get(name, {}).values()):
            call = (lambda fn, nxt: lambda *a: fn(self, nxt, *a))(fn, call)
        return call(*args)
    trampoline._tc_trampoline = True
    trampoline.__name__ = name
    return trampoline


def install(owner, name, fn, legacy=None):
    """Hook Terminal.<name> with fn(self, orig, *args) on behalf of `owner`.

    legacy: the stock function a pre-hook version of the plugin saved before
    patching Terminal directly; used to undo that patch in a live process."""
    current = Terminal.__dict__[name]
    if name not in _state['stock']:
        if legacy is not None and not getattr(current, '_tc_trampoline', False):
            _state['legacy'].setdefault(name, []).append(current)
            current = legacy
        _state['stock'][name] = current
        setattr(Terminal, name, _trampoline(name))
    _state['impls'].setdefault(name, {})[owner] = fn


def uninstall(owner):
    for impls in _state['impls'].values():
        impls.pop(owner, None)


def rebind(terminals):
    """Point existing panes' signals at the trampolines. Returns how many
    handlers were reconnected."""
    count = 0
    for term in terminals:
        for name in _state['stock']:
            olds = [_state['stock'][name]] + _state['legacy'].get(name, [])
            for old in olds:
                try:
                    n = term.vte.disconnect_by_func(types.MethodType(old, term))
                except TypeError:
                    continue
                for _ in range(n or 1):
                    term.cnxids.new(term.vte, SIGNALS[name], getattr(term, name))
                    count += 1
    return count
