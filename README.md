# tctl

Script the [Terminator](https://github.com/gnome-terminator/terminator) terminal from the command line, much like tmux: open panes, type into them, read their output, wait for a command to finish.

```bash
tctl ls
tctl split right --cmd 'npm run dev' --title server
tctl wait -p server --match 'ready'
tctl capture -p server -n 50
tctl run -p server --wait make test
```

`tctl --help` has the full list, including layouts written as Python files.

## Install

```bash
git clone https://github.com/LeaCoder0/tctl && cd tctl
mkdir -p ~/.config/terminator/plugins ~/.config/fish/conf.d ~/.local/bin
ln -s "$PWD"/plugins/*.py ~/.config/terminator/plugins/
ln -s "$PWD/tctl.py" ~/.local/bin/tctl
ln -s "$PWD/tctl.fish" ~/.config/fish/conf.d/     # optional: exit codes for `run --wait`
```

Restart Terminator and turn on **TermCtl** in Preferences > Plugins.

## How it works

The TermCtl plugin listens on a Unix socket that only your user can open. Nothing goes over the network. Plugin code can be reloaded with `tctl reload`, without restarting the terminal.

The other plugins are optional: `pane_swap` (swap panes from the keyboard), `focus_glow` (highlight the focused pane) and `confirm_close_running` (ask before closing a busy pane). `session_resume` and `_tc_hooks` are helpers that TermCtl uses.

MIT licensed.
