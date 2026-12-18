#!/bin/sh
cd "$(dirname "$(readlink -f "$0")")" || exit 1
# X11-бэкенд: Telegram работает через XWayland, DnD между Wayland и X11 не доходит
export GDK_BACKEND=x11
exec python3 app.py "$@" 2>>mp3cut.log
