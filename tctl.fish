# tctl hook: lets `tctl run --wait` see when
# the command it typed into this pane starts and finishes. Symlinked into
# ~/.config/fish/conf.d/. Costs one `test -e` per command otherwise: the hook
# only calls tctl while a `run --wait` marker exists for this pane.
if set -q TERMINATOR_UUID; and status is-interactive
    set -l __tctl_dir $XDG_RUNTIME_DIR
    test -n "$__tctl_dir"; or set __tctl_dir /run/user/(id -u)
    set -g __tctl_mark $__tctl_dir/terminator-ctl/hook-(string replace -r '^urn:uuid:' '' -- $TERMINATOR_UUID)

    function __tctl_preexec --on-event fish_preexec
        test -e $__tctl_mark; and tctl _hook preexec
    end

    function __tctl_postexec --on-event fish_postexec
        set -l st $status
        test -e $__tctl_mark; and tctl _hook done $st
    end
end
