"""Terminator plugin: draw a coloured border around the focused split pane.

Every terminal in a split gets a permanent transparent border, so the layout
never shifts and the shell never gets a resize when focus moves. The border
around the focused pane is coloured in. A terminal that fills the whole window
(no split, or zoomed) gets no border.

Toggle in Preferences > Plugins ("FocusGlow"). Change GLOW_COLOR / GLOW_WIDTH
below, then `tctl reload` to restyle.
"""
from gi.repository import Gdk, Gtk

from terminatorlib import plugin
from terminatorlib.paned import Paned
from terminatorlib.terminator import Terminator

import _tc_hooks as hooks

AVAILABLE = ['FocusGlow']

GLOW_COLOR = '#ffd400'
GLOW_WIDTH = 2  # px

PANE = 'tfg-pane'
FOCUSED = 'tfg-focused'

CSS = """
.%(pane)s { border: %(w)dpx solid transparent; }
.%(pane)s.%(focused)s { border-color: %(c)s; }
""" % {'pane': PANE, 'focused': FOCUSED, 'w': GLOW_WIDTH, 'c': GLOW_COLOR}


def _update(term, focused):
    ctx = term.get_style_context()
    if isinstance(term.get_parent(), Paned):
        ctx.add_class(PANE)
    else:
        ctx.remove_class(PANE)
    if focused:
        ctx.add_class(FOCUSED)
    else:
        ctx.remove_class(FOCUSED)


def _focus_in(self, orig, widget, event):
    _update(self, True)
    return orig(widget, event)


def _focus_out(self, orig, widget, event):
    _update(self, False)
    return orig(widget, event)


# Hooked on import (reload-safe, see _tc_hooks); the classes do nothing visible
# unless the CSS is loaded, which happens only while the plugin is enabled.
# _orig_in/_orig_out are left in this module's namespace by the pre-hook
# version when a live Terminator reloads it.
hooks.install('focus_glow', 'on_vte_focus_in', _focus_in, legacy=globals().get('_orig_in'))
hooks.install('focus_glow', 'on_vte_focus_out', _focus_out, legacy=globals().get('_orig_out'))


class FocusGlow(plugin.Plugin):
    capabilities = []

    def __init__(self):
        plugin.Plugin.__init__(self)
        self.provider = Gtk.CssProvider()
        self.provider.load_from_data(CSS.encode())
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), self.provider,
            Gtk.STYLE_PROVIDER_PRIORITY_USER)
        for term in Terminator().terminals:
            _update(term, term.vte.has_focus())

    def unload(self):
        Gtk.StyleContext.remove_provider_for_screen(
            Gdk.Screen.get_default(), self.provider)
