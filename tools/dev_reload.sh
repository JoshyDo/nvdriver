#!/bin/sh
# Replaces the loaded nvidia_rs with a fresh build, without a reboot.
#
#   NV_RS_DEV_RELOAD_BDF=0000:01:00.0 sh tools/dev_reload.sh [path/to/nvidia_rs.ko] [extra module parameters...]
#
# NV_RS_DEV_RELOAD_BDF is required and names the only GPU this script may unbind; it also becomes
# pci_target. Nothing else is bound or reset. Extra parameters are passed to insmod as given
# (for example dyndbg=+p, which needs CONFIG_DYNAMIC_DEBUG).
#
# Needs development mode (tools/dev_mode.sh on): any process holding a node pins the module.
# The runtime thread keeps a module reference while a GPU is bound, so the script first
# unbinds the GPU from nvidia_rs (the driver's own remove/teardown path) and then rmmods.
# Only pci_target and runtime_engines are defaulted (modprobe.d is not read); pass overrides as
# arguments, with or without a leading module path. An enabled UVM sysfs alias is carried over.
# A wedged GSP-RM makes unbind/rmmod wait forever; the script then reports it and leaves
# the stuck command behind.
# Exit 3 specifically reports failed udev settling after replacement and alias restoration.
# Exit 4 comes from tools/dev_health.sh post: the module loaded but /dev/nvidiactl or /dev/nvidia0
# does not exist (no 70-nvdriver.rules / nvdriver-devnodes.service). Bind the nodes and rerun the
# health check; no reload retry is needed.
set -u
cd "$(dirname "$0")/.." || exit 2
# Opt-in: the reload unbinds a GPU from nvidia_rs, so it must be told which single device it may touch.
# On a multi-GPU or data-center host this script never runs unless that is set deliberately.
NV_RS_DEV_RELOAD_BDF=${NV_RS_DEV_RELOAD_BDF:-}
case "$NV_RS_DEV_RELOAD_BDF" in
[0-9a-f][0-9a-f][0-9a-f][0-9a-f]:[0-9a-f][0-9a-f]:[0-9a-f][0-9a-f].[0-7]) ;;
*) echo "refusing: set NV_RS_DEV_RELOAD_BDF=<lowercase domain:bus:dev.fn> (the one GPU this reload may unbind)" >&2; exit 2 ;;
esac
[ -d "/sys/bus/pci/devices/$NV_RS_DEV_RELOAD_BDF" ] || { echo "refusing: PCI device $NV_RS_DEV_RELOAD_BDF does not exist" >&2; exit 2; }
for d in /sys/bus/pci/drivers/nvidia_rs/*:*:*.*; do
    [ -e "$d" ] || continue
    [ "${d##*/}" = "$NV_RS_DEV_RELOAD_BDF" ] || { echo "refusing: nvidia_rs is also bound to ${d##*/}; only $NV_RS_DEV_RELOAD_BDF is allowed"; exit 2; }
done
KO=kernel-open/nvidia_rs.ko
# A leading name=value is a module parameter, not the module path.
case "${1:-}" in ""|*=*) ;; *) KO=$1; shift ;; esac
KO_DIR=$(dirname "$KO")
MODESET_KO="$KO_DIR/nvidia_rs_modeset.ko"
DRM_KO="$KO_DIR/nvidia_rs_drm.ko"
set -- "pci_target=$NV_RS_DEV_RELOAD_BDF" runtime_engines=1 "$@"
STAMP=$(date '+%Y-%m-%d %H:%M:%S')

[ -f "$KO" ] || { echo "missing $KO (make CONFIG_DEBUG_INFO_BTF_MODULES= modules)"; exit 2; }

bridge_ko() {
    # install.sh copies every module flat into its install directory; a source tree builds
    # each bridge in its own subdirectory.
    if [ -f "$KO_DIR/$1.ko" ]; then
        echo "$KO_DIR/$1.ko"
        return
    fi
    case "$1" in
    nvidia_rs_uvm_bridge) echo "$KO_DIR/uvm_bridge/$1.ko" ;;
    nvidia_rs_modeset_bridge) echo "$KO_DIR/modeset_bridge/$1.ko" ;;
    esac
}

# A bridge removed before a later unload is refused goes back next to the old core, so it must
# come from a file of the loaded generation: the rebuilt one may not link against the old core.
# Prints the first candidate whose srcversion matches the loaded module, or nothing.
loaded_bridge_ko() {
    want=$(cat "/sys/module/$1/srcversion" 2>/dev/null) || return 0
    [ -n "$want" ] || return 0
    for f in "$(modinfo -n "$1" 2>/dev/null)" "$(bridge_ko "$1")"; do
        if [ -f "$f" ] && [ "$(modinfo -F srcversion "$f" 2>/dev/null)" = "$want" ]; then
            echo "$f"
            return 0
        fi
    done
}

RELOAD_MODESET=0
RELOAD_DRM=0
MODESET_ARGS=""
DRM_ARGS=""

read_bool_param() {
    if [ -r "$1" ]; then
        case "$(cat "$1" 2>/dev/null)" in
            Y|y|1) echo 1 ;;
            N|n|0) echo 0 ;;
        esac
    fi
}

# Carry the live UVM sysfs compatibility setting either way (default on, opt-out =0). An
# explicit uvm_sysfs_compat=... argument overrides it and is not duplicated.
have_uvm_param=0
for a in "$@"; do
    case "$a" in uvm_sysfs_compat=*) have_uvm_param=1 ;; esac
done
if [ "$have_uvm_param" = 0 ]; then
    v=$(read_bool_param /sys/module/nvidia_rs/parameters/uvm_sysfs_compat)
    [ -z "$v" ] || set -- "uvm_sysfs_compat=$v" "$@"
fi

if [ -e /sys/module/nvidia_rs_modeset ]; then
    [ -f "$MODESET_KO" ] || { echo "missing $MODESET_KO (needed to reload loaded nvidia_rs_modeset)"; exit 2; }
    RELOAD_MODESET=1
    for p in virtual_display modeset_sysfs_compat; do
        v=$(read_bool_param "/sys/module/nvidia_rs_modeset/parameters/$p")
        [ -n "$v" ] && MODESET_ARGS="$MODESET_ARGS $p=$v"
    done
    if [ -r /sys/module/nvidia_rs_modeset/parameters/max_alloc_mb ]; then
        v=$(cat /sys/module/nvidia_rs_modeset/parameters/max_alloc_mb 2>/dev/null)
        case "$v" in ''|*[!0-9]*) ;; *) MODESET_ARGS="$MODESET_ARGS max_alloc_mb=$v" ;; esac
    fi
fi

if [ -e /sys/module/nvidia_rs_drm ]; then
    [ -f "$DRM_KO" ] || { echo "missing $DRM_KO (needed to reload loaded nvidia_rs_drm)"; exit 2; }
    RELOAD_DRM=1
    for p in modeset fbdev compat_drm_name; do
        v=$(read_bool_param "/sys/module/nvidia_rs_drm/parameters/$p")
        [ -n "$v" ] && DRM_ARGS="$DRM_ARGS $p=$v"
    done
fi

# install.sh also loads the optional UVM/modeset bridges. Each holds a reference on nvidia_rs,
# so the core cannot be removed while one is loaded: unload them before teardown starts and
# load the rebuilt ones after the new core is in.
# A module stacked on a bridge (for example a stock nvidia-uvm) would make its rmmod fail
# after teardown has started, so refuse before anything is touched.
BRIDGES=
UVM_BRIDGE_OLD=
MODESET_BRIDGE_OLD=
for b in nvidia_rs_uvm_bridge nvidia_rs_modeset_bridge; do
    [ -e "/sys/module/$b" ] || continue
    [ -f "$(bridge_ko "$b")" ] || { echo "missing $(bridge_ko "$b") (needed to reload loaded $b)"; exit 2; }
    users=
    for h in "/sys/module/$b/holders"/*; do
        [ -e "$h" ] && users="$users ${h##*/}"
    done
    [ -z "$users" ] || { echo "refusing: $b is in use by:$users (unload those first)"; exit 2; }
    case "$b" in
    nvidia_rs_uvm_bridge) UVM_BRIDGE_OLD=$(loaded_bridge_ko "$b") ;;
    nvidia_rs_modeset_bridge) MODESET_BRIDGE_OLD=$(loaded_bridge_ko "$b") ;;
    esac
    BRIDGES="$BRIDGES $b"
done
# Any other module on the core (for example nvidia_rs_peermem) is not reloaded here and would
# make the core rmmod fail after the GPU is unbound.
users=
for h in /sys/module/nvidia_rs/holders/*; do
    [ -e "$h" ] || continue
    case "${h##*/}" in
    nvidia_rs_drm|nvidia_rs_modeset|nvidia_rs_uvm_bridge|nvidia_rs_modeset_bridge) ;;
    *) users="$users ${h##*/}" ;;
    esac
done
[ -z "$users" ] || { echo "refusing: nvidia_rs is in use by:$users (unload those first)"; exit 2; }

# Puts back the bridges this run removed, from files of the loaded generation, while the old
# core is still in. A bridge without such a file is reported instead of loading the rebuilt one.
restore_removed_bridges() {
    for r in $REMOVED_BRIDGES; do
        case "$r" in
        nvidia_rs_uvm_bridge) f=$UVM_BRIDGE_OLD ;;
        *) f=$MODESET_BRIDGE_OLD ;;
        esac
        if [ -z "$f" ]; then
            echo "$r was unloaded and no module file matches the loaded build; load it again by hand" >&2
        else
            sudo insmod "$f" || echo "failed to restore $r from $f; load it again by hand" >&2
        fi
    done
    # Each bridge is back or was named above.
    REMOVED_BRIDGES=
}

# Bridges this run unloaded that are still out. Named on every exit after teardown starts,
# because a later run only finds bridges that are loaded. Only reports; loads nothing.
report_removed_bridges() {
    [ -z "$REMOVED_BRIDGES" ] || echo "left unloaded:$REMOVED_BRIDGES (load them again by hand)" >&2
}

sh tools/dev_health.sh pre || { echo "health check failed: no reload attempted"; exit 1; }

holders() {
    for p in /proc/[0-9]*; do
        if sudo ls -l "$p/fd" 2>/dev/null | grep -Eq 'nvidia-rs|/dev/nvidia(ctl|[0-9]|-uvm|-modeset)'; then
            echo "  ${p#/proc/} $(cat "$p/comm" 2>/dev/null)"
        fi
    done
}

rmmod_wait() {
    mod="$1"
    sudo rmmod "$mod" &
    RMMOD=$!
    i=0
    while kill -0 "$RMMOD" 2>/dev/null && [ "$i" -lt 60 ]; do sleep 1; i=$((i + 1)); done
    if kill -0 "$RMMOD" 2>/dev/null; then
        echo "rmmod $mod has not returned after 60 s."
        sudo journalctl -k --no-pager --since "$STAMP" | tail -20
        return 124
    fi
    wait "$RMMOD" || {
        echo "rmmod $mod failed"
        sudo journalctl -k --no-pager --since "$STAMP" | tail -20
        return 1
    }
    [ -e "/sys/module/$mod" ] && { echo "$mod is still loaded"; return 1; }
    return 0
}

apply_saved_aliases() (
    mode=$1
    set -f
    # The helper only emits validated basenames; keep splitting local to this subshell.
    # shellcheck disable=SC2086
    set -- $SAVED_ALIASES
    sudo bash tools/bind_dev_nodes.sh "$mode" --only "$@"
)

stop_persistence() {
    command -v systemctl >/dev/null 2>&1 || return 0
    load_state=$(systemctl show -p LoadState --value nvidia-persistenced) || return 1
    case "$load_state" in
        loaded|masked|not-found) ;;
        *) return 1 ;;
    esac
    # Removing or masking a unit file does not stop an already active daemon.
    activity=$(systemctl show -p ActiveState --value nvidia-persistenced) || return 1
    case "$activity" in
        inactive|failed) return 0 ;;
        active) [ "$load_state" = loaded ] || return 1 ;;
        *) return 1 ;;
    esac
    # A timed-out stop job may still be running. Never race it with teardown or restart.
    if ! sudo timeout --kill-after=5s 30s systemctl stop nvidia-persistenced; then
        echo "nvidia-persistenced was active before reload. A retry cannot recover that state." >&2
        echo "Wait for the stop job to finish, then restore and verify the service before retrying." >&2
        return 1
    fi
    PERSISTED=1
}

restore_persistence() {
    [ "$PERSISTED" -ne 0 ] || return 0
    PERSISTED=0
    # A daemon start can open GPU nodes, so recheck passive host safety first.
    if ! sh tools/dev_health.sh pre; then
        echo "unsafe host during persistence restoration; not restarting nvidia-persistenced" >&2
        return 1
    fi
    # The pre-load check allows a missing core. Restoration requires a live one.
    if ! core_state=$(cat /sys/module/nvidia_rs/initstate 2>/dev/null) ||
       [ "$core_state" != live ]; then
        echo "nvidia_rs is not live; not restarting nvidia-persistenced" >&2
        return 1
    fi
    # Bound the client wait. A timed-out systemd job may still be active;
    # fail closed without probing GPU nodes or retrying the start.
    sudo timeout --kill-after=5s 30s systemctl start nvidia-persistenced 2>/dev/null
    start_rc=$?
    if [ "$start_rc" -eq 124 ] || [ "$start_rc" -eq 137 ]; then
        echo "persistence start timed out; systemd job may still be running; not probing GPU" >&2
        return 1
    fi
    if [ "$start_rc" -ne 0 ] ||
       ! systemctl is-active --quiet nvidia-persistenced 2>/dev/null; then
        echo "failed to restore nvidia-persistenced" >&2
        return 1
    fi
}

PERSISTED=0
SAVED_ALIASES=
REMOVED_BRIDGES=
if [ -e /sys/module/nvidia_rs ]; then
    SAVED_ALIASES=$(sudo bash tools/bind_dev_nodes.sh --list-bound) || {
        echo "cannot snapshot device aliases; no reload attempted" >&2
        exit 1
    }
    stop_persistence || {
        echo "cannot safely stop nvidia-persistenced; aborting before device teardown" >&2
        exit 1
    }
    H=$(holders)
    if [ -n "$H" ]; then
        echo "these processes hold nvidia_rs nodes; close them first:"
        echo "$H"
        # Nothing was torn down yet: put the service back through the guarded restore path.
        restore_persistence || :
        exit 1
    fi
    # The standard-path aliases keep the old inodes across a reload; drop them now and rebind after insmod.
    if ! apply_saved_aliases --unbind; then
        echo "failed to unbind /dev/nvidia* node aliases; aborting reload" >&2
        if [ -n "$SAVED_ALIASES" ]; then
            apply_saved_aliases --bind || echo "failed to restore saved aliases after unbind failure" >&2
        fi
        # No module teardown has started; restore the original service intent.
        restore_persistence || :
        exit 1
    fi
    trap report_removed_bridges 0
    for b in $BRIDGES; do
        rmmod_rc=0
        rmmod_wait "$b" || rmmod_rc=$?
        if [ "$rmmod_rc" -ne 0 ]; then
            # A user of the bridge (e.g. a stock nvidia-uvm/nvidia-modeset) keeps it loaded.
            [ "$rmmod_rc" -ne 124 ] || exit 1
            restore_removed_bridges
            [ -z "$SAVED_ALIASES" ] || apply_saved_aliases --bind
            restore_persistence || :
            exit 1
        fi
        REMOVED_BRIDGES="$REMOVED_BRIDGES $b"
    done
    if [ "$RELOAD_DRM" -ne 0 ]; then
        rmmod_rc=0
        rmmod_wait nvidia_rs_drm || rmmod_rc=$?
        if [ "$rmmod_rc" -ne 0 ]; then
            # A timed-out worker may still unregister devices; do not race it.
            [ "$rmmod_rc" -ne 124 ] || exit 1
            restore_removed_bridges
            [ -z "$SAVED_ALIASES" ] || apply_saved_aliases --bind
            restore_persistence || :
            exit 1
        fi
    fi
    if [ "$RELOAD_MODESET" -ne 0 ]; then
        rmmod_rc=0
        rmmod_wait nvidia_rs_modeset || rmmod_rc=$?
        if [ "$rmmod_rc" -ne 0 ]; then
            [ "$rmmod_rc" -ne 124 ] || exit 1
            if [ "$RELOAD_DRM" -ne 0 ] && [ -e /sys/module/nvidia_rs_modeset ]; then
                # shellcheck disable=SC2086
                sudo insmod "$DRM_KO" $DRM_ARGS || echo "failed to restore $DRM_KO after nvidia_rs_modeset rmmod failure" >&2
            fi
            restore_removed_bridges
            [ -z "$SAVED_ALIASES" ] || apply_saved_aliases --bind
            restore_persistence || :
            exit 1
        fi
    fi
    # Every PCI domain, not only 0000.
    for d in /sys/bus/pci/drivers/nvidia_rs/*:*:*.*; do
        [ -e "$d" ] || continue
        echo "${d##*/}" | sudo tee /sys/bus/pci/drivers/nvidia_rs/unbind >/dev/null &
        UNBIND=$!
        i=0
        while kill -0 "$UNBIND" 2>/dev/null && [ "$i" -lt 60 ]; do sleep 1; i=$((i + 1)); done
        if kill -0 "$UNBIND" 2>/dev/null; then
            echo "unbind of ${d##*/} has not returned after 60 s; not attempting rmmod or insmod."
            sudo journalctl -k --no-pager --since "$STAMP" | tail -20
            exit 1
        fi
        if ! wait "$UNBIND" || [ -e "$d" ]; then
            echo "unbind of ${d##*/} failed; not attempting rmmod or insmod." >&2
            sudo journalctl -k --no-pager --since "$STAMP" | tail -20
            exit 1
        fi
    done
    rmmod_rc=0
    rmmod_wait nvidia_rs || rmmod_rc=$?
    if [ "$rmmod_rc" -ne 0 ]; then
        # A refused rmmod leaves the old core live, so its bridges can go back.
        if [ "$rmmod_rc" -ne 124 ] && [ "$(cat /sys/module/nvidia_rs/initstate 2>/dev/null)" = live ]; then
            restore_removed_bridges
        fi
        exit 1
    fi
fi

sudo insmod "$KO" "$@" || { echo "insmod failed"; sudo journalctl -k --no-pager --since "$STAMP" | tail -30; exit 1; }
# Once the replacement core is loaded, every later exit restores the original
# persistence-service intent, even if display, alias or health checks fail.
restore_persistence_on_exit() {
    reload_rc=$?
    trap - 0
    report_removed_bridges
    restore_persistence || { [ "$reload_rc" -ne 0 ] || reload_rc=1; }
    exit "$reload_rc"
}
trap restore_persistence_on_exit 0
# A bridge is optional: if one fails to load, still bring back the display modules and aliases,
# then report the failure.
BRIDGE_FAILED=
for b in $BRIDGES; do
    sudo insmod "$(bridge_ko "$b")" || {
        echo "insmod $(bridge_ko "$b") failed"
        sudo journalctl -k --no-pager --since "$STAMP" | tail -30
        BRIDGE_FAILED="$BRIDGE_FAILED $b"
    }
done
REMOVED_BRIDGES=$BRIDGE_FAILED
if [ "$RELOAD_MODESET" -ne 0 ]; then
    # shellcheck disable=SC2086
    sudo insmod "$MODESET_KO" $MODESET_ARGS || { echo "insmod $MODESET_KO failed"; sudo journalctl -k --no-pager --since "$STAMP" | tail -30; exit 1; }
fi
if [ "$RELOAD_DRM" -ne 0 ]; then
    # shellcheck disable=SC2086
    sudo insmod "$DRM_KO" $DRM_ARGS || { echo "insmod $DRM_KO failed"; sudo journalctl -k --no-pager --since "$STAMP" | tail -30; exit 1; }
fi
UDEV_FAILED=0
if ! sudo udevadm settle; then
    echo "udev settle failed" >&2
    UDEV_FAILED=1
fi
# Restore requested aliases before reporting a settle failure.
if [ -n "$SAVED_ALIASES" ]; then
    apply_saved_aliases --bind || { echo "failed to rebind /dev/nvidia* node aliases" >&2; exit 1; }
fi
sudo journalctl -k --no-pager --since "$STAMP" -g 'nvidia_rs' | grep -v 'TRACE' | tail -40
if [ -e /dev/nvidia-modeset ]; then
    ls -l /dev/nvidiactl /dev/nvidia0 /dev/nvidia-uvm /dev/nvidia-modeset 2>&1
else
    ls -l /dev/nvidiactl /dev/nvidia0 /dev/nvidia-uvm 2>&1
fi
# Restore before probing; a failed/timed-out probe must not reopen GPU nodes.
restore_persistence || exit 1
trap - 0
[ -z "$BRIDGE_FAILED" ] || { echo "reloaded without:$BRIDGE_FAILED (load them again by hand)" >&2; exit 1; }
[ "$UDEV_FAILED" -eq 0 ] || exit 3
sh tools/dev_health.sh post
