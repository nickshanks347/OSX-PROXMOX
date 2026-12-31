#!/bin/bash
set -eu
script=$(mktemp)
trap 'rm -f -- "$script"' EXIT
curl -q -fsSL --proto '=https' --retry 3 https://raw.githubusercontent.com/nickshanks347/OSX-PROXMOX/main/guest.py -o "$script"
/usr/bin/python3 -I "$script" </dev/tty
