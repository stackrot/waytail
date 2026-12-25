<div align="center">
  <img src="waytail/resources/tailscale.svg" alt="Waytail" width="72">
  <h1>Waytail</h1>
  <p>A Waybar-native Tailscale controller for Hyprland.</p>
  <p>
    <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+">
    <img src="https://img.shields.io/badge/GTK-4-7FE719?style=flat-square&logo=gtk&logoColor=black" alt="GTK 4">
    <img src="https://img.shields.io/badge/Hyprland-0.57-58E1FF?style=flat-square&logo=hyprland&logoColor=black" alt="Hyprland">
    <img src="https://img.shields.io/badge/Waybar-0.16-5E81AC?style=flat-square" alt="Waybar">
    <img src="https://img.shields.io/badge/Tailscale-1.104-242424?style=flat-square&logo=tailscale&logoColor=white" alt="Tailscale">
  </p>
  <p>
    <a href="https://github.com/stackrot/waytail/actions/workflows/ci.yml"><img src="https://github.com/stackrot/waytail/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
    <a href="https://github.com/stackrot/waytail/releases/latest"><img src="https://img.shields.io/github/v/release/stackrot/waytail?style=flat-square" alt="Release"></a>
    <a href="LICENSE"><img src="https://img.shields.io/github/license/stackrot/waytail?style=flat-square" alt="MIT licence"></a>
  </p>
</div>

## What is this?

Waytail adds live Tailscale state and controls to Waybar without running another resident daemon. The custom module exposes connection and exit-node state; clicking it opens a GTK4 panel with device details and a searchable exit-node picker.

It talks directly to the installed Tailscale CLI, locates the focused output through Hyprland, and refreshes every Waybar process owned by the current user with a real-time signal. Waybar does not need to run as a systemd service.

```mermaid
flowchart LR
    W[Waybar] -->|waytail waybar| C[Waytail CLI]
    W -->|click| P[GTK4 panel]
    C --> T["/usr/bin/tailscale"]
    P --> T
    P --> H["/usr/bin/hyprctl"]
    P --> L["/usr/bin/wl-copy"]
    T --> D[tailscaled]
    P -->|SIGRTMIN + 8| W
```

## Features

| Area | Behaviour |
|---|---|
| Waybar | Tailscale status icon, connection tooltip, dynamic state classes and immediate refresh after actions |
| Warnings | A separate icon while the selected exit node is offline or no longer in the tailnet, and Tailscale's health warnings in the tooltip and panel |
| Devices | Online state, addresses, DNS, OS, traffic totals and, while in use, direct, DERP or peer-relay path |
| Exit nodes | Tailnet nodes and geographically grouped provider nodes with your last three choices on top, search, active state, direct-mode reset, a "Best available" button that takes Tailscale's suggestion and a switch for local network access |
| Panel | GTK4 layer-shell overlay on the focused Hyprland monitor, sized to the visible tab with bounded scrolling |
| Theme | Follows your GTK theme automatically, with Catppuccin Mocha fallback colours |
| Runtime | No Waytail daemon, shell command execution or systemd unit dependency |

## Runtime inventory

| Component | Tested version | Purpose |
|---|---:|---|
| Hyprland | 0.57.2 | Focused-monitor discovery |
| Waybar | 0.16.0 | JSON module, CSS state image and real-time refresh |
| Tailscale | 1.104.7 | Status and network control |
| Python | 3.14.10 | Backend and panel runtime |
| GTK4 | 4.24.1 | Panel toolkit |
| gtk4-layer-shell | 1.3.0 | Hyprland layer surface |
| PyGObject | 3.58.1 | Python GTK bindings |
| wl-clipboard | 2.3.0 | Copying device addresses |

Python 3.11 or newer is supported. The runtime deliberately expects `hyprctl`, `tailscale` and `wl-copy` at `/usr/bin`, and the panel requires an active Hyprland session.

## Install

On Arch Linux or CachyOS, build and install the package from source:

```bash
sudo pacman -S --needed base-devel git
git clone https://github.com/stackrot/waytail.git
cd waytail
makepkg -si
```

`makepkg` installs the dependencies, including Tailscale, Hyprland and Waybar. The package downloads nothing else and doesn't edit your Hyprland or Waybar configuration. Remove it with `sudo pacman -R waytail`.

Then connect Tailscale and let your desktop user control it:

```bash
sudo systemctl enable --now tailscaled
sudo tailscale up
sudo tailscale set --operator="$USER"
```

Run the operator command from your normal desktop user's shell. It allows that user to connect, disconnect and select exit nodes without running Waytail as root. See [Tailscale's operator permission documentation](https://tailscale.com/docs/reference/troubleshooting/linux/linux-operator-permission).

To upgrade, run `git pull` and then `makepkg -sif`. Waytail keeps working after a Python minor-version upgrade, such as 3.14 to 3.15, but starts a little slower until you rebuild it.

### Moving from the install script

Waytail 1.1.1 and earlier installed into your home directory. After installing the package:

1. Point Waybar at the package. Use `waytail` for the commands and `/usr/share/waytail/` for the icons, as in the examples below.
2. Restart Waybar.
3. Delete the old copy, which would otherwise be found first:

```bash
rm ~/.local/bin/waytail
rm -r ~/.local/share/waytail ~/.config/waybar/waytail
```

Validate the installation:

```bash
waytail --version
waytail status
```

## Waybar

Merge the module into the appropriate Waybar configuration object:

```jsonc
{
    "modules-right": ["custom/waytail"],
    "custom/waytail": {
        "exec": "waytail waybar",
        "return-type": "json",
        "interval": 30,
        "signal": 8,
        "exec-on-event": false,
        "on-click": "waytail panel"
    }
}
```

Add the state styling to Waybar's stylesheet:

```css
#custom-waytail {
    min-width: 16px;
    padding: 0 8px;
    background-image: url("/usr/share/waytail/tailscale-connected.svg");
    background-position: center;
    background-repeat: no-repeat;
    background-size: 16px 16px;
}

#custom-waytail.exit-node {
    background-image: url("/usr/share/waytail/tailscale-exit.svg");
}

#custom-waytail.exit-node-offline {
    background-image: url("/usr/share/waytail/tailscale-exit-offline.svg");
}

#custom-waytail.disconnected {
    background-image: url("/usr/share/waytail/tailscale-disconnected.svg");
}

#custom-waytail.error {
    background-image: url("/usr/share/waytail/tailscale-error.svg");
}
```

Tailscale keeps an exit node selected after it goes offline or leaves the tailnet, so that state has its own class and icon. Keep the `exit-node-offline` rule below the `exit-node` one, as the module carries both classes.

Complete examples are in [`examples/waybar`](examples/waybar), and the package installs them under `/usr/share/doc/waytail/examples`. Restart Waybar after merging the configuration.

## Appearance

The panel follows your GTK4 theme and font settings automatically, including light and dark themes. Buttons, inputs and scrollbars use native GTK styling; the panel colours follow the theme's named colours. Catppuccin Mocha supplies fallback colours only where the theme leaves them undefined. Your GTK4 user stylesheet takes precedence as usual.

The bundled Waybar state icons use Mocha colours independently of the panel theme. You can replace them or adjust the Waybar CSS to match your bar.

## Hyprland

The panel works without a layer rule. Hyprland 0.55 and newer can optionally apply the matching blur in `hyprland.lua`:

```lua
hl.layer_rule({
    name = "waytail-blur",
    match = { namespace = "waytail" },
    blur = true,
    ignore_alpha = 0.2,
})
```

The same snippet is available at [`examples/hyprland.lua`](examples/hyprland.lua).

The panel grows and shrinks with the visible device or exit-node list, including expanded device details and search results. Its height is capped at 680 logical pixels or 75% of the focused monitor's height, whichever is smaller; longer lists scroll within the panel.

## Commands

| Command | Result |
|---|---|
| `waytail waybar` | Emit one Waybar JSON payload |
| `waytail panel` | Toggle the device and exit-node panel |
| `waytail status` | Print the normalised Tailscale state as JSON |
| `waytail connect` | Run `tailscale up` |
| `waytail disconnect` | Run `tailscale down` |
| `waytail set-exit ADDRESS` | Select an exit node without changing LAN-access policy |
| `waytail clear-exit` | Disable the current exit node |

`WAYTAIL_WAYBAR_SIGNAL` controls the real-time signal offset and defaults to `8`. Its value must be at least 1 and match the custom module's `signal` setting.

Waytail resumes authenticated connections. If sign-in is required, run `tailscale up` in a terminal to complete it, then refresh Waytail. If the device needs approval, a tailnet administrator must approve it in the Tailscale admin console first. Waytail reports these requirements before attempting to connect.

## Repository layout

| Path | Responsibility |
|---|---|
| `waytail/backend.py` | Tailscale JSON model, commands and Waybar payload |
| `waytail/panel.py` | GTK4 device and exit-node interface |
| `waytail/recent.py` | Remembers recent exit nodes |
| `waytail/cli.py` | Command-line entry point |
| `waytail/_layer_shell.py` | Loads gtk4-layer-shell ahead of GTK |
| `waytail/resources` | Panel theme and icons |
| `examples` | Hyprland and Waybar integration |
| `PKGBUILD` | Arch package |
| `bin/waytail` | Launcher the package installs |
| `tests` | Backend, CLI and panel regression coverage |

## Security

Waytail does not invoke a shell, retain credentials or talk to the Tailscale API directly. Every network mutation is an argument-vector call to the local Tailscale CLI and remains subject to tailscaled's local permissions and tailnet policy. Selecting an exit node does not enable LAN access implicitly: that setting changes only when you use its switch in the panel.

The Waybar tooltip and panel expose local tailnet hostnames, addresses and traffic counters on the desktop. The only thing Waytail writes to disk is your last three exit node choices, in `${XDG_STATE_HOME:-$HOME/.local/state}/waytail/recent-exits.json`.

## Development

```bash
python -m unittest discover -v
ruff check .
shellcheck PKGBUILD
```

CI runs the backend and CLI suite on Python 3.11 and 3.15, lints the repository, and builds the wheel. An Arch Linux job runs the full suite with GTK in a virtual display and enforces 90% coverage, including branches. These panel tests use real GTK widgets and mock network actions and layer-shell calls; compositor integration is exercised on a live Hyprland session. The same job then builds the package, installs it with its dependencies and checks the installed command.

Panel tests are skipped locally if GTK dependencies or a display are unavailable. Set `WAYTAIL_REQUIRE_GTK_TESTS=1` to require them. The lifecycle tests open a real window and only run with that variable set, so use it with the virtual display below rather than on your desktop. With `python-coverage`, `xorg-server-xvfb` and `xorg-xauth` installed, run the full suite in a virtual display:

```bash
GDK_BACKEND=x11 WAYTAIL_REQUIRE_GTK_TESTS=1 xvfb-run -a dbus-run-session -- python -m coverage run -m unittest discover -v
python -m coverage report
```

## Licence

Waytail is released under the [MIT licence](LICENSE). Tailscale icon attribution and trademark details are recorded in [NOTICE](NOTICE).
