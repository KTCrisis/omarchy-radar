# radar7

What broadcasts around this machine, read the ordinary way: Wi-Fi access points from
NetworkManager, Bluetooth devices from BlueZ, the phone's cell over adb, and the connections
the firewall refused. Nothing is sniffed and nothing is stored: no monitor mode, no probe
requests, BLE phones counted anonymously by maker.

    radar7                          terminal view (curses)
    radar7 --json [--sources wifi,bt,phone,fw] [--interval 1]
                                    one JSON object per line, for the Omarchy plugin

Distances come from a log-distance path-loss model and are rough. One antenna gives no
bearing: Wi-Fi sits in the upper half of the radar, Bluetooth in the lower, and the angle
inside a half means nothing.

Needs python-dbus. Linux with NetworkManager and BlueZ; `adb` for the phone; the kernel log
readable by the user (group wheel or systemd-journal) for the firewall view.
