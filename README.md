# Radar for Omarchy

What broadcasts around your laptop, in the Omarchy bar: Wi-Fi networks and their security,
Bluetooth devices, and the connections your firewall refused.

![The radar panel, in demo mode](preview.png)

- **Bar icon**: turns red when a possible evil twin is in the air, or when ufw refused
  connections in the last 10 minutes.
- **Evil-twin warning**: a network name announced both open and protected, both enterprise
  and shared-password, or weaker than the network of that name saved on this laptop (the
  classic lure on public Wi-Fi). WPA2 beside WPA3 is the usual transition mode and is not
  flagged. Nothing is stored: each check looks at what is in the air now.
- **Panel**: an animated radar (Wi-Fi above the axis, Bluetooth below), the nearest sources
  with signal, rough distance, trend and security (open networks in the theme's warning
  colour), and **Toward me** (key `v`): refused connections and Bluetooth link changes.
- **Hunt** (Enter or a click on a source): follow one device's signal while walking with the
  laptop, to find lost earbuds or a keyboard: live dBm and distance, a far-to-near gauge, the
  trend over 5 s, the best spot so far and a two-minute curve. Esc returns to the radar.
- **Terminal view**: the same engine as a curses radar, with the same hunt mode.

Everything is read the ordinary way: NetworkManager's scan, BlueZ discovery, the kernel log.
Nothing is sniffed and nothing is stored: no monitor mode, no probe requests, phones counted
anonymously from the maker codes in their public BLE advertisements.

## Install

    omarchy plugin add https://github.com/KTCrisis/omarchy-radar --enable

Or by hand:

    git clone https://github.com/KTCrisis/omarchy-radar ~/.config/omarchy/plugins/io.github.ktcrisis.radar
    omarchy plugin enable io.github.ktcrisis.radar --before omarchy.network

Terminal view, optional:

    ln -s ~/.config/omarchy/plugins/io.github.ktcrisis.radar/radar7.py ~/.local/bin/radar7
    radar7                 # q quits; RADAR7_LANG=fr for French

## Remove

    omarchy plugin remove io.github.ktcrisis.radar
    rm -f ~/.local/bin/radar7

## Dependencies

All present on a stock Omarchy install:

- Python 3 and `python-dbus` (a dependency of `uwsm`)
- NetworkManager (Wi-Fi) and BlueZ (Bluetooth)
- `journalctl` with the kernel log readable by your user (the `wheel` group on Omarchy), for
  the firewall view; ufw logs at most 3 refusals a minute
- `adb`, optional and off by default: the serving cell of an Android phone plugged in or paired,
  with `radar7.py --phone` (terminal view) or `--sources …,phone` (JSON); the panel never uses it

## Behaviour and limits

- The panel scans only while it is open: a Bluetooth discovery and a Wi-Fi scan every 12 s.
  While it is closed, the plugin follows the firewall in the kernel log and reads the Wi-Fi
  networks NetworkManager already knows, without asking for a scan (no extra radio use);
  turn that off in the plugin's settings (`watchFirewall`).
- Saved networks are read from NetworkManager's profiles (name and security type only,
  never passwords) to spot a weaker copy of one of them.
- Distances come from a log-distance path-loss model and are rough. One antenna gives no
  bearing: the angle of a blip inside its half of the radar means nothing.
- Connections from a Tailscale tailnet are accepted by Tailscale's own rules before ufw, so
  they never appear as refused.
- Bluetooth link changes are reported in or out alike: BlueZ does not say who started.

## Engine

`radar7.py` is both the terminal view and the plugin's data source:

    radar7.py [--phone] [--demo]                       # terminal view
    radar7.py --json [--sources wifi,wifi-passive,bt,phone,fw] [--interval 1] [--demo]

one JSON object per line. `--demo` replaces the radios with fictional sources, for screenshots.

## License

MIT
