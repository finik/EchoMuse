#!/system/bin/sh
# Stop Amazon's framework latching the microphone off at every boot.
#
# What happens without this, on the Family Room Spot (Fire OS 5.5.6.9):
#
#   [ 0.795] [1:swapper/0][amz_priv] hw latch set to: 1     <- a DT property
#   [15.621] [815:android.ui][amz_priv] amz_priv_mute_cb:353 turning mics off
#
# Fifteen seconds into every boot, Android's own system_server calls
# amz_priv_trigger(1). That runs assert_priv(), the hardware latches, and the
# four mics read bit-exact zero from then on. Nothing asked for it — our
# state.json says unmuted and the user had pressed the button to unmute —
# and once the hardware has latched, only a physical press of the mute
# button releases it. Measured: rms=0.00000 for hours, against 0.005 ambient
# on the Bedroom Spot, which runs the older 5.5.6.3 and does not do this.
#
# Software CANNOT undo it afterwards, and the sysfs lies about that:
#
#   - privacy_trigger refuses a 0 outright ("ignore exit privacy mode from
#     software" in set_privacy_trigger).
#   - shutdown_dialog_state=1 does call amz_priv_trigger(0), and the kernel
#     duly logs "turning mics on", but that only clears the driver's own
#     variable. privacy_state then reads 0 while the hardware is still
#     latched and the mics are still silent. Tried on 2026-11-23: a fresh
#     server start with privacy_state=0 still measured rms=0.00000.
#
# So the only move is to be early. amz_priv_trigger returns immediately when
# priv_dis is set, and shutdown_dialog_state=1 is what sets it. post-fs-data
# runs long before zygote, so the flag is up before system_server exists and
# its trigger lands on a disabled driver — verified directly: with priv_dis
# set, a write of 1 to privacy_trigger left privacy_state at 0 and logged no
# "turning mics off".
#
# The flag is dropped again once the boot has settled, because it also makes
# the mute button inert, and the button is the user's word on their own
# microphone. That leaves a window of roughly a minute after power-on where
# the button will not mute. The alternative is a Spot that cannot hear at
# all, so the window stands.
#
# Source for all of the above: drivers/misc/amz_priv.c in the rook kernel
# tree (set_privacy_trigger, set_shutdown_dialog_state, amz_priv_trigger).

KEYPAD=
for d in /sys/devices/soc/*.keypad /sys/devices/soc/*/amz_privacy; do
    if [ -f "$d/shutdown_dialog_state" ]; then
        KEYPAD="$d"
        break
    fi
done

# No driver, no problem to solve: the Dots and any board without amz_priv.
[ -n "$KEYPAD" ] || exit 0

echo 1 > "$KEYPAD/shutdown_dialog_state" 2>/dev/null

# Hand the button back once Android has finished starting. Backgrounded:
# post-fs-data blocks the boot, and sitting here waiting for boot_completed
# would deadlock it.
(
    i=0
    while [ $i -lt 180 ]; do
        [ "$(getprop sys.boot_completed 2>/dev/null)" = "1" ] && break
        sleep 1
        i=$((i + 1))
    done
    # system_server makes its call at ~15s, well before boot_completed, but
    # give the late starters room before trusting the driver again.
    sleep 30
    echo 0 > "$KEYPAD/shutdown_dialog_state" 2>/dev/null
) &

exit 0
