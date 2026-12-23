"""Terminator plugin: swap the focused terminal with its neighbour in a split.

Super+Ctrl+Arrow swaps the focused pane with the pane next to it in that
direction (in the current tab). The neighbour is picked by the same geometry
rules Terminator uses for Super+Arrow focus navigation. Focus stays on the
terminal you moved, and both shells keep running untouched.

Toggle in Preferences > Plugins ("PaneSwap"). Change KEYS below, then
`tctl reload` to rebind.
"""
from gi.repository import Gdk, GLib, Gtk

from terminatorlib import plugin, util
from terminatorlib.config import Config
from terminatorlib.paned import Paned

import _tc_hooks as hooks

AVAILABLE = ['PaneSwap']

KEYS = {
    'left':  '<Super><Control>Left',
    'right': '<Super><Control>Right',
    'up':    '<Super><Control>Up',
    'down':  '<Super><Control>Down',
}


def _parse(binding):
    keyval, mask = Gtk.accelerator_parse(binding)
    return Gdk.keyval_to_lower(keyval), mask


_BINDINGS = {_parse(b): d for d, b in KEYS.items()}


def _lookup(event):
    """Direction bound to this key event, or None. Terminator's own
    Keybindings.lookup drops Super (the keymap reports it as consumed), so
    match the GTK way: virtual modifiers + default modifier mask."""
    state = event.get_state()
    state = Gdk.Keymap.get_default().add_virtual_modifiers(state)
    mods = state & Gtk.accelerator_get_default_mod_mask()
    return _BINDINGS.get((Gdk.keyval_to_lower(event.keyval), mods))


def _neighbour(window, term, direction):
    """Visible terminal adjacent to `term` in `direction`, or None.
    Mirrors Window.navigate_terminal without moving focus."""
    layout = window.get_visible_terminals()
    if len(layout) <= 1 or term not in layout:
        return None
    alloc = term.get_allocation()
    edge, p1, p2 = util.get_edge(alloc, direction)
    possibles = [t for t, r in layout.items()
                 if t is not term
                 and util.get_nav_possible(edge, r, direction, p1, p2)]
    if not possibles:
        return None
    offsets = {t: util.get_nav_offset(edge, layout[t], direction)
               for t in possibles}
    best = min(offsets.values())
    winners = [t for t in possibles if offsets[t] == best]
    if len(winners) > 1:
        cx = alloc.x + alloc.width / 2
        cy = alloc.y + alloc.height / 2
        for t in winners:
            if util.get_nav_tiebreak(direction, cx, cy, layout[t]):
                return t
    return winners[0]


def _swap(a, b):
    pa, pb = a.get_parent(), b.get_parent()
    if not (isinstance(pa, Paned) and isinstance(pb, Paned)):
        return False
    panes = {pa, pb}
    saved = {p: p.get_position() for p in panes}

    if pa is pb:
        first = pa.get_child1() is a
        pa.remove(a)
        pa.remove(b)
        # Paned.add fills child1 first, then child2.
        for w in ((b, a) if first else (a, b)):
            pa.add(w)
    else:
        # Each paned has exactly one free slot after removal, so add()
        # drops the other terminal into the slot just vacated.
        pa.remove(a)
        pb.remove(b)
        pa.add(b)
        pb.add(a)

    for p, pos in saved.items():
        p.set_position(pos)

    def refocus():
        a.grab_focus()
        return False
    GLib.idle_add(refocus)
    return True


def _on_keypress(self, orig, widget, event):
    if event and 'PaneSwap' in Config()['enabled_plugins']:
        direction = _lookup(event)
        if direction:
            window = self.get_toplevel()
            if window.is_zoomed():
                return True
            other = _neighbour(window, self, direction)
            if other is not None:
                _swap(self, other)
            return True
    return orig(widget, event)


# Hooked on import (reload-safe, see _tc_hooks); it only acts while the plugin
# is enabled. _orig_keypress is left here by the pre-hook version when a live
# Terminator reloads this module.
hooks.install('pane_swap', 'on_keypress', _on_keypress, legacy=globals().get('_orig_keypress'))


class PaneSwap(plugin.Plugin):
    """Marker class so the behaviour can be toggled in Preferences > Plugins."""
    capabilities = []
