# shellcheck shell=bash disable=SC2034,SC2154
# Packages the checkout it sits in, so there is nothing to download.

pkgname=waytail
# waytail/__init__.py holds the version: __version__ = "1.2.3"
read -r _ _ pkgver < "$startdir/waytail/__init__.py"
pkgver=${pkgver//\"/}
pkgrel=1
pkgdesc='Hyprland and Waybar controller for Tailscale'
arch=(any)
url='https://github.com/stackrot/waytail'
license=(MIT)
depends=(gtk4 gtk4-layer-shell hyprland python python-gobject tailscale waybar wl-clipboard)

package() {
	cd "$startdir" || return
	local lib="$pkgdir/usr/lib/waytail"
	install -Dm0755 bin/waytail "$pkgdir/usr/bin/waytail"
	install -Dm0644 -t "$lib/waytail" waytail/*.py
	install -Dm0644 -t "$lib/waytail/resources" waytail/resources/*
	python -I -m compileall -q -s "$pkgdir" -p / "$lib"

	install -Dm0644 -t "$pkgdir/usr/share/waytail" \
		waytail/resources/tailscale-{connected,disconnected,error,exit,exit-offline}.svg
	install -Dm0644 -t "$pkgdir/usr/share/licenses/waytail" LICENSE NOTICE
	install -Dm0644 -t "$pkgdir/usr/share/doc/waytail/examples/waybar" examples/waybar/*
	install -Dm0644 -t "$pkgdir/usr/share/doc/waytail/examples" examples/hyprland.lua
}
