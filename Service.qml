import QtQuick
import Quickshell
import Quickshell.Io

// State of the radar, read from `radar7 --json`. Two processes, both fixed argv:
//   full   every source, one line a second, only while the panel is open (radios scan)
//   watch  the firewall, and the Wi-Fi networks NetworkManager already knows (no scan
//          request), one line every 5 s, while the panel is closed: enough for the bar icon
// Every value from radar7 is bounded and type-checked before it reaches the UI.
Item {
  id: root

  property bool active: false          // the panel is open: scan everything
  property bool watchFirewall: true

  property var groups: []              // [{kind, name, members: [{key, detail, sec, dbm, dist, trend, angle}]}]
  property var refused: []             // [{src, proto, port, iface, docker, count, last}]
  property var btEvents: []            // [{time, device, what}]
  property var twinAlerts: []          // [{name, reason}]: possible evil twins in the air now
  property var status: ({})
  property int phones: 0
  property bool ready: false           // a full line arrived since the panel opened
  property bool missing: false

  // The engine ships with the plugin: radar7.py beside this file.
  readonly property string exe: Qt.resolvedUrl("radar7.py").toString().replace(/^file:\/\//, "")

  readonly property int wifiCount: count("wifi")
  readonly property int btCount: count("bt")
  property int recentRefusals: 0       // refusals in the last 10 minutes

  function count(kind) {
    var n = 0
    for (var i = 0; i < groups.length; i++) if (groups[i].kind === kind) n += groups[i].members.length
    return n
  }

  function str(v, max) { return String(v === undefined || v === null ? "" : v).slice(0, max) }
  function num(v, lo, hi) {
    var x = Number(v)
    return isFinite(x) && x >= lo && x <= hi ? x : null
  }

  function cleanGroups(list) {
    var out = []
    if (!Array.isArray(list)) return out
    for (var i = 0; i < list.length && out.length < 80; i++) {
      var g = list[i]
      if (!g || (g.kind !== "wifi" && g.kind !== "bt") || !Array.isArray(g.members)) continue
      var ms = []
      for (var j = 0; j < g.members.length && ms.length < 16; j++) {
        var m = g.members[j]
        if (!m) continue
        ms.push({
          key: str(m.key, 64), detail: str(m.detail, 40), sec: str(m.sec, 16),
          dbm: num(m.dbm, -130, 0), dist: num(m.dist, 0, 1000),
          trend: m.trend === 1 ? 1 : (m.trend === -1 ? -1 : 0),
          angle: num(m.angle, 0, 7) || 0
        })
      }
      var reasons = ["open_twin", "enterprise_twin", "known_downgrade"]
      var alert = g.alert && reasons.indexOf(g.alert.reason) >= 0 ? { reason: g.alert.reason } : null
      if (ms.length) out.push({ kind: g.kind, name: str(g.name, 48), members: ms, alert: alert })
    }
    return out
  }

  function cleanRefused(list) {
    var out = []
    if (!Array.isArray(list)) return out
    for (var i = 0; i < list.length && out.length < 40; i++) {
      var r = list[i]
      if (!r) continue
      out.push({ src: str(r.src, 45), proto: str(r.proto, 8), port: str(r.port, 6), iface: str(r.iface, 16),
                 docker: r.docker === true, count: num(r.count, 0, 1e9) || 0, last: num(r.last, 0, 4e9) || 0 })
    }
    return out
  }

  function cleanEvents(list) {
    var out = []
    if (!Array.isArray(list)) return out
    var known = ["connected", "disconnected", "paired", "unpaired"]
    for (var i = 0; i < list.length && out.length < 30; i++) {
      var e = list[i]
      if (!e || known.indexOf(e.what) < 0) continue
      out.push({ time: num(e.time, 0, 4e9) || 0, device: str(e.device, 40), what: e.what })
    }
    return out
  }

  function apply(line, full) {
    var d
    try { d = JSON.parse(line) } catch (err) { return }
    if (!d || typeof d !== "object") return
    refused = cleanRefused(d.refused)
    var now = Date.now() / 1000, n = 0
    for (var i = 0; i < refused.length; i++) if (now - refused[i].last < 600) n += refused[i].count
    recentRefusals = n
    var gs = cleanGroups(d.groups)
    var tw = []
    for (var k = 0; k < gs.length; k++) if (gs[k].alert) tw.push({ name: gs[k].name, reason: gs[k].alert.reason })
    twinAlerts = tw
    if (!full) return
    groups = gs
    btEvents = cleanEvents(d.bt_events)
    status = (d.status && typeof d.status === "object") ? d.status : ({})
    phones = num(d.phones, 0, 1000) || 0
    ready = true
  }

  onActiveChanged: if (active) ready = false

  Process {
    id: full
    running: root.active
    command: [root.exe, "--json", "--interval", "1"]
    stdout: SplitParser { onRead: function(data) { root.apply(data, true) } }
    onExited: function(code) { if (code === 127 || code === 2) root.missing = true }
  }

  Process {
    id: watch
    running: root.watchFirewall && !root.active
    command: [root.exe, "--json", "--sources", "fw,wifi-passive", "--interval", "5"]
    stdout: SplitParser { onRead: function(data) { root.apply(data, false) } }
    // A watcher that dies (D-Bus or NetworkManager restarted) must not leave the icon silent until the
    // panel is next opened: start it again after a pause, unless the engine itself is missing.
    onExited: function(code) {
      if (code === 127 || code === 2) root.missing = true
      else if (root.watchFirewall && !root.active) rewatch.restart()
    }
  }

  Timer {
    id: rewatch
    interval: 10000
    // The exit set running to false and broke its binding: bind it again, which starts the watcher.
    onTriggered: watch.running = Qt.binding(function() { return root.watchFirewall && !root.active })
  }
}
