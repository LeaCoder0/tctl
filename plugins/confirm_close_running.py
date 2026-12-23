"""Terminator plugin: confirm closing a tab/window only when something is running.

Replaces the stock count-based rule (ask_before_closing = multiple_terminals)
with a process-based one: the "Close?" dialog appears only when a terminal
being closed has a live child process under its shell (a foreground command,
a background job, an ssh session, an editor...). Idle shells close silently.

ask_before_closing = always  -> still always asks (stock behaviour)
ask_before_closing = never   -> never asks (stock behaviour)
Plugin disabled in Preferences -> stock behaviour.

Terminator imports every .py in this directory at startup, so the patch is
installed on import; it only takes effect while the plugin is enabled.
"""
import os

from gi.repository import Gtk

from terminatorlib import plugin
from terminatorlib.config import Config
from terminatorlib.container import Container
from terminatorlib.factory import Factory
from terminatorlib.util import dbg, enumerate_descendants

AVAILABLE = ['ConfirmCloseRunning']


class ConfirmCloseRunning(plugin.Plugin):
    """Marker class so the behaviour can be toggled in Preferences > Plugins."""
    capabilities = []


def _proc_children():
    """Map ppid -> [pid] for every process visible in /proc."""
    children = {}
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        try:
            with open('/proc/%s/stat' % entry) as fh:
                stat = fh.read()
        except OSError:
            continue
        # comm may contain spaces/parens: fields after the last ')' are fixed
        fields = stat[stat.rfind(')') + 2:].split()
        children.setdefault(int(fields[1]), []).append(int(entry))
    return children


def _comm(pid):
    try:
        with open('/proc/%d/comm' % pid) as fh:
            return fh.read().strip()
    except OSError:
        return None


def _running_commands(terminals):
    """Names of processes running under the shells of the given terminals."""
    tree = _proc_children()
    names = []
    for term in terminals:
        if not term.pid or term.pid < 0:
            continue
        stack = list(tree.get(term.pid, []))
        while stack:
            pid = stack.pop()
            name = _comm(pid)
            if name and name not in names:
                names.append(name)
            stack.extend(tree.get(pid, []))
    return names


def _terminals_of(child):
    maker = Factory()
    if maker.isinstance(child, 'Terminal'):
        return [child]
    return enumerate_descendants(child)[1]


# unwrap in case the module is ever imported twice
_stock_confirm_close = getattr(Container.construct_confirm_close, '_stock',
                               Container.construct_confirm_close)


def construct_confirm_close(self, window, child):
    config = Config()
    mode = config['ask_before_closing']
    if (mode in ('never', 'always')
            or 'ConfirmCloseRunning' not in config['enabled_plugins']):
        return _stock_confirm_close(self, window, child)

    running = _running_commands(_terminals_of(child))
    dbg('ConfirmCloseRunning: running=%s' % running)
    if not running:
        return Gtk.ResponseType.ACCEPT

    what = 'tab' if Factory().isinstance(self, 'Notebook') else 'window'
    dialog = Gtk.MessageDialog(
        transient_for=window, modal=True,
        message_type=Gtk.MessageType.WARNING,
        buttons=Gtk.ButtonsType.NONE,
        text='Close %s? Processes are still running' % what)
    shown = ', '.join(running[:8]) + (' ...' if len(running) > 8 else '')
    dialog.format_secondary_text(
        'Running: %s\n\nClosing will send SIGHUP and end them.' % shown)
    dialog.add_button('_Cancel', Gtk.ResponseType.REJECT)
    dialog.add_button('_Close %s' % what.capitalize(), Gtk.ResponseType.ACCEPT)
    dialog.set_default_response(Gtk.ResponseType.REJECT)
    result = dialog.run()
    dialog.destroy()
    return result


construct_confirm_close._stock = _stock_confirm_close
Container.construct_confirm_close = construct_confirm_close
