#!/bin/bash
set -euo pipefail

work=$(cd -- "$(dirname -- "$0")" && pwd)
prefix="$work/all-suite-install"
app="$work/dx-all-suite/dx-runtime/dx_app"
config="$app/src/cpp_example/object_detection/yolo11/yolo11-n_640x640/config.json"
camera=/dev/v4l/by-id/usb-XCG-260923-Z_2093-video-index0
log_dir="$work/video-results/usb-camera"

mode=async
options=()
while [ "$#" -gt 0 ]; do
    case "$1" in
        --sync) mode=sync ;;
        --verbose) options+=(--show-log) ;;
        -h|--help) printf 'Usage: %s [--sync] [--verbose]\n' "$0"; exit 0 ;;
        *) printf 'Usage: %s [--sync] [--verbose]\n' "$0" >&2; exit 2 ;;
    esac
    shift
done
runner="$prefix/bin/yolo11-n_640x640_$mode"
rate_filter=
if [ "$mode" = async ]; then
    runner="$runner.timing"
    options+=(--drop-frames)
    export DXAPP_CAMERA_TUNED=1
    rate_filter='videorate drop-only=true ! video/x-raw,framerate=10/1 ! '
fi
if [ ! -x "$runner" ]; then
    printf 'YOLO11 executable unavailable: %s\n' "$runner" >&2
    exit 1
fi
if [ ! -c "$camera" ] || [ ! -r "$camera" ]; then
    printf 'USB camera unavailable: %s\n' "$camera" >&2
    exit 1
fi
if [ ! -c /dev/dxrt0 ] || [ ! -r /dev/dxrt0 ] || [ ! -w /dev/dxrt0 ]; then
    printf 'DX-M1 device unavailable: /dev/dxrt0\n' >&2
    exit 1
fi

mkdir -p "$log_dir"
exec 9>"$work/video-results/.yolo11-video.lock"
flock -n 9 || { printf 'A YOLO11 video example is already running.\n' >&2; exit 1; }

export DISPLAY="${DISPLAY:-:0}" XAUTHORITY="${XAUTHORITY:-$HOME/.Xauthority}"
export LD_LIBRARY_PATH="$prefix/lib"
cd "$app"

hdmi=
previous_mode=
previous_rate=
restore_hdmi=false
daemon=
preview_pid=
cleanup() {
    if [ -n "$preview_pid" ]; then
        kill -TERM "$preview_pid" 2>/dev/null || true
        wait "$preview_pid" 2>/dev/null || true
    fi
    if [ -n "$daemon" ]; then
        kill "$daemon" 2>/dev/null || true
        wait "$daemon" 2>/dev/null || true
    fi
    if [ "$restore_hdmi" = true ]; then
        # Preserve any display mode change the user made while previewing.
        if xrandr --current | awk -v out="$hdmi" '
            $1 == out && $2 == "connected" && $3 ~ /^1280x720[+]/ { found=1 }
            END { exit !found }
        '; then
            xrandr --output "$hdmi" --mode "$previous_mode" --rate "$previous_rate" || true
        fi
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [ "$mode" = async ]; then
    outputs=$(xrandr --current)
    hdmi=$(awk '$1 ~ /^HDMI/ && $2 == "connected" { print $1; exit }' <<< "$outputs")
    if [ -n "$hdmi" ]; then
        read -r previous_mode previous_rate < <(awk -v out="$hdmi" '
            $2 == "connected" || $2 == "disconnected" { selected = ($1 == out) }
            selected && $1 ~ /^[0-9]+x[0-9]+$/ {
                for (i=2; i<=NF; ++i) if ($i ~ /[*]/) {
                    sub(/[*+]+/, "", $i)
                    print $1, $i
                    exit
                }
            }
        ' <<< "$outputs")
        if [ "$previous_mode" != 1280x720 ]; then
            xrandr --output "$hdmi" --mode 1280x720 --rate 60
            restore_hdmi=true
            sleep 1
        fi
    fi
fi

if ! pgrep -x dxrtd >/dev/null; then
    setsid "$prefix/bin/dxrtd" 9>&- >"$log_dir/dxrtd-launcher.log" 2>&1 &
    daemon=$!
    ready=false
    for _ in {1..60}; do
        if ! kill -0 "$daemon" 2>/dev/null; then break; fi
        if grep -Fq 'IPC server started successfully' "$log_dir/dxrtd-launcher.log"; then
            ready=true
            break
        fi
        sleep 0.05
    done
    if [ "$ready" != true ]; then
        printf 'DX-RT IPC service did not become ready.\n' >&2
        cat "$log_dir/dxrtd-launcher.log" >&2
        exit 1
    fi
fi

# DX-APP's live URI input passes this local GStreamer pipeline to OpenCV.
pipeline="v4l2src device=$camera ! video/x-raw,format=YUY2,width=1280,height=720,framerate=30/1 ! queue max-size-buffers=1 max-size-bytes=0 max-size-time=0 leaky=downstream ! ${rate_filter}videoconvert ! video/x-raw,format=BGR ! appsink max-buffers=1 drop=true sync=false"
"$runner" -m "$work/models/yolo11-n_640x640.dxnn" \
    -r "$pipeline" --config "$config" "${options[@]}" &
preview_pid=$!
status=0
wait "$preview_pid" || status=$?
preview_pid=
exit "$status"
