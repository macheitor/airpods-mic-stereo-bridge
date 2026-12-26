#!/usr/bin/env bash
# Installs the AirPods bridge on Linux (PipeWire + systemd), from the folder this file is in:
#   ./install_linux.sh
# Safe to run again: it only does what is missing, and never touches the pairing keys.
#   --no-autostart  prepare and check everything, without the systemd service or the "airpods" command
#   --force         replace a service or an "airpods" command that differs from this copy's
# Run it as your user: it calls sudo by itself, only for missing packages and the udev rule.
set -euo pipefail

autostart=1 force=0
for arg in "$@"; do
  case "$arg" in
    --no-autostart) autostart=0 ;;
    --force) force=1 ;;
    *) echo "usage: $0 [--no-autostart] [--force]" >&2; exit 2 ;;
  esac
done
if [ "$(id -u)" = 0 ]; then
  echo "run it as your user, not as root: the service belongs to your session" >&2
  exit 1
fi

root=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
case "$root" in
  *[!A-Za-z0-9/._@+-]*) echo "move the project to a path without spaces or special characters: $root" >&2; exit 1 ;;
esac
python="$root/.venv/bin/python"
todo=()

step() { printf '\n== %s\n' "$*"; }
ok() { printf '   ok: %s\n' "$*"; }
as_root() { printf '   sudo %s\n' "$*" >&2; sudo "$@"; }

step "System packages"
missing_packages() {
  python3 -c 'import venv, ensurepip' 2>/dev/null || echo python3-venv
  python3 -c 'import ctypes; ctypes.CDLL("libsbc.so.1")' 2>/dev/null || echo libsbc1
  command -v cc >/dev/null || echo gcc
  { command -v pw-cat && command -v pw-link && command -v pw-dump; } >/dev/null || echo pipewire-bin
  command -v wpctl >/dev/null || echo wireplumber
}
mapfile -t packages < <(missing_packages)
if [ ${#packages[@]} -gt 0 ]; then
  if ! command -v apt-get >/dev/null; then
    echo "install these with your package manager (Debian names) and run this again: ${packages[*]}" >&2
    exit 1
  fi
  as_root apt-get install "${packages[@]}"
  mapfile -t packages < <(missing_packages)
  if [ ${#packages[@]} -gt 0 ]; then echo "still missing: ${packages[*]}" >&2; exit 1; fi
fi
if [ ! -x "$python" ] && ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
  echo "Python 3.12 or later is needed; this system has $(python3 --version)" >&2
  exit 1
fi
[ -f "$HOME/.cargo/env" ] && . "$HOME/.cargo/env"  # rustup installed, but not in this shell's PATH yet
cargo_version=$(cargo --version 2>/dev/null | cut -d' ' -f2 || true)
if [ -z "$cargo_version" ] || [ "$(printf '1.85\n%s\n' "$cargo_version" | sort -V | head -n1)" != 1.85 ]; then
  echo "Rust 1.85 or later is needed (found: ${cargo_version:-none}). Install it from https://rustup.rs," >&2
  echo "or update it with 'rustup update', and run this again. The distribution's cargo is often too old." >&2
  exit 1
fi
ok "nothing missing"

step "Python environment"
[ -x "$python" ] || python3 -m venv "$root/.venv"
"$python" -m pip install --quiet --disable-pip-version-check -r "$root/requirements.txt"
ok ".venv"

step "Microphone decoder"
cargo build --release --locked --manifest-path "$root/tools/eld2wav/Cargo.toml"
ok "eld2pcm"

step "Bluetooth adapter"
transport=${SPIKE_TRANSPORT:-usb:2357:0604}
if [[ $transport =~ ^usb:([0-9A-Fa-f]{4}):([0-9A-Fa-f]{4}) ]]; then
  vid=${BASH_REMATCH[1],,} pid=${BASH_REMATCH[2],,}
  rule=/etc/udev/rules.d/70-ub500-bumble.rules
  wanted=$(sed "s/\"2357\"/\"$vid\"/g; s/\"0604\"/\"$pid\"/g" "$root/70-ub500-bumble.rules")
  if [ "$(cat "$rule" 2>/dev/null)" != "$wanted" ]; then
    echo "   udev rule: your user may open the adapter, and BlueZ stays off it"
    printf '%s\n' "$wanted" | as_root tee "$rule" >/dev/null
    as_root udevadm control --reload
  fi
  device=""
  for dir in /sys/bus/usb/devices/*; do
    if [ "$(cat "$dir/idVendor" 2>/dev/null)" = "$vid" ] && [ "$(cat "$dir/idProduct" 2>/dev/null)" = "$pid" ]; then
      device=$dir
    fi
  done
  if [ -z "$device" ]; then
    todo+=("Plug in the dedicated adapter ($vid:$pid). Another model: SPIKE_TRANSPORT=usb:VID:PID $0")
  else
    node=$(printf '/dev/bus/usb/%03d/%03d' "$(cat "$device/busnum")" "$(cat "$device/devnum")")
    busy=""
    for interface in "$device":*; do
      if [ "$(basename "$(readlink -f "$interface/driver")")" = btusb ]; then busy=1; fi
    done
    if [ -n "$busy" ] || [ ! -w "$node" ]; then
      todo+=("Unplug the adapter and plug it in again, so the udev rule applies.")
    else
      ok "$vid:$pid is free and yours to open"
    fi
  fi
else
  echo "   not checked: SPIKE_TRANSPORT is $transport"
fi

step "Audio"
if pw-dump >/dev/null 2>&1; then
  ok "PipeWire is running"
else
  todo+=("PipeWire is not running in this session: the bridge needs it for its speaker and microphone.")
fi

step "Pairing"
if [ -f "$root/spike-keys.json" ]; then
  ok "spike-keys.json"
else
  todo+=("Pair the AirPods with the adapter, once:
     .venv/bin/python airpods_spike.py scan                     (case open: shows the address)
     .venv/bin/python airpods_spike.py pair AA:BB:CC:DD:EE:FF   (case button held until it blinks white)
   Already paired with this same adapter on another system or folder? Do NOT pair again, that
   invalidates the other key: copy spike-keys.json and airpods-keys.json here instead.")
fi

if [ ${#todo[@]} -gt 0 ]; then
  printf '\nAlmost there. Do this and run this again:\n'
  printf ' - %s\n' "${todo[@]}"
  exit 1
fi
if [ "$autostart" = 0 ]; then
  printf '\nReady. Start the bridge by hand with: .venv/bin/python airpods_bridge.py\n'
  exit 0
fi

step '"airpods" command'
link="$HOME/.local/bin/airpods"
if { [ -e "$link" ] || [ -L "$link" ]; } && [ "$force" = 0 ] \
    && [ "$(readlink -f "$link")" != "$root/packaging/airpods" ]; then
  echo "   left alone: $link is something else (--force replaces it)"
else
  mkdir -p "$HOME/.local/bin"
  chmod +x "$root/packaging/airpods"
  ln -sfn "$root/packaging/airpods" "$link"
  ok "airpods, airpods mic on|off|auto"
  case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) echo "   ~/.local/bin is not in your PATH yet: log out and in again" ;;
  esac
fi

step "Start with the session"
unit="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/airpods-bridge.service"
wanted=$(sed "s|%h/projects/pods|$root|g" "$root/packaging/airpods-bridge.service")
if [ -n "${SPIKE_TRANSPORT:-}" ]; then
  wanted=${wanted/"[Service]"/"[Service]"$'\n'"Environment=SPIKE_TRANSPORT=$SPIKE_TRANSPORT"}
fi
# %h is the home folder: the same unit written either way counts as equal
current=$(sed "s|%h|$HOME|g" "$unit" 2>/dev/null || true)
if [ -n "$current" ] && [ "$current" != "$wanted" ] && [ "$force" = 0 ]; then
  echo "   left alone: $unit differs from this copy's (your own changes, or another folder)."
  echo "   --force replaces it"
  exit 0
fi
if [ "$current" != "$wanted" ]; then
  mkdir -p "$(dirname "$unit")"
  rm -f "$unit"  # it may be a link into another copy
  printf '%s\n' "$wanted" > "$unit"
  systemctl --user daemon-reload
  systemctl --user enable airpods-bridge
  systemctl --user restart airpods-bridge
  ok "started"
elif systemctl --user is-active --quiet airpods-bridge; then
  systemctl --user enable --quiet airpods-bridge
  ok "already running. After updating the code, restart it (the sound stops for a few seconds):"
  echo "       systemctl --user restart airpods-bridge"
else
  systemctl --user enable --now airpods-bridge
  ok "started"
fi
printf '\nInstalled. Put the AirPods on and they connect in a few seconds.\n'
printf 'Log: journalctl --user -u airpods-bridge -f\n'
