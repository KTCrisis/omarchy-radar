import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// Bar icon and panel for radar7. The icon turns urgent when the firewall refused connections
// in the last 10 minutes. The panel scans while it is open: radar, nearest sources, and what
// reached for this laptop ("toward me", key v).
Panel {
  id: root
  moduleName: "io.github.ktcrisis.radar"
  ipcTarget: "io.github.ktcrisis.radar"
  manageIpc: false

  Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  readonly property color foreground: bar ? bar.foreground : Commons.Color.foreground
  readonly property color urgent: bar ? bar.urgent : Commons.Color.urgent
  readonly property color warning: Commons.Color.warning
  readonly property color dim: Qt.darker(foreground, 1.7)
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family

  // Wi-Fi and Bluetooth take the theme's cyan and magenta, as in the terminal view.
  property color wifiColor: Commons.Color.accent
  property color btColor: Qt.darker(foreground, 1.15)
  FileView {
    path: Quickshell.env("HOME") + "/.local/state/omarchy/current/theme/colors.toml"
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: {
      var t = String(text() || "")
      var c = /^cyan\s*=\s*"(#[0-9a-fA-F]{6})"/m.exec(t)
      var m = /^magenta\s*=\s*"(#[0-9a-fA-F]{6})"/m.exec(t)
      root.wifiColor = c ? c[1] : Commons.Color.accent
      root.btColor = m ? m[1] : Qt.darker(root.foreground, 1.15)
    }
  }

  property bool toward: false
  // "Toward me" shows the newest rows only: the panel grows with its content, an unbounded list ran
  // past the screen. The rest is counted on a "+ N more" line.
  readonly property int maxRefused: 8
  readonly property int maxBtEvents: 6

  // Hunt: follow one source's signal while walking with the laptop (Enter or a click on a row).
  property int cursor: -1
  property string huntKey: ""
  property string huntName: ""
  property string huntKind: ""
  property var huntHist: []            // [{t, dbm}], one sample a second, 2 minutes kept
  readonly property bool hunting: huntKey !== ""
  readonly property var huntMember: {
    var gs = radar.groups
    for (var i = 0; i < gs.length; i++)
      for (var j = 0; j < gs[i].members.length; j++)
        if (gs[i].members[j].key === huntKey) return gs[i].members[j]
    return null
  }
  readonly property real huntPeak: {
    var p = -200
    for (var i = 0; i < huntHist.length; i++) p = Math.max(p, huntHist[i].dbm)
    return p
  }
  readonly property real huntPeakTime: {
    for (var i = huntHist.length - 1; i >= 0; i--) if (huntHist[i].dbm === huntPeak) return huntHist[i].t
    return 0
  }

  function startHunt(i) {
    var g = topGroups[i]
    if (!g) return
    huntKey = g.members[0].key
    huntName = g.name
    huntKind = g.kind
    huntHist = []
  }
  function stopHunt() { huntKey = ""; huntHist = [] }
  function recordHunt() {
    var m = huntMember
    if (!hunting || !m || m.dbm === null) return
    var h = huntHist.slice(-119)
    h.push({ t: Date.now() / 1000, dbm: m.dbm })
    huntHist = h
  }
  // Least-squares slope of the last 5 s, in dB per second.
  function huntSlope() {
    var h = huntHist, end = h.length ? h[h.length - 1].t : 0, pts = []
    for (var i = 0; i < h.length; i++) if (end - h[i].t <= 5) pts.push(h[i])
    if (pts.length < 3) return 0
    var mt = 0, mv = 0
    for (i = 0; i < pts.length; i++) { mt += pts[i].t; mv += pts[i].dbm }
    mt /= pts.length; mv /= pts.length
    var num = 0, den = 0
    for (i = 0; i < pts.length; i++) { num += (pts[i].t - mt) * (pts[i].dbm - mv); den += (pts[i].t - mt) * (pts[i].t - mt) }
    return den === 0 ? 0 : num / den
  }
  function frac(dbm) { return Math.max(0, Math.min(1, (dbm + 100) / 65)) }
  property real sweep: 0
  readonly property bool animate: Style.duration(1000) > 0
  readonly property var topGroups: radar.groups.slice(0, 9)

  function ago(ts) {
    var d = Math.max(0, Date.now() / 1000 - ts)
    if (d < 90) return strings.t("ago.s").arg(Math.round(d))
    if (d < 5400) return strings.t("ago.min").arg(Math.round(d / 60))
    return strings.t("ago.h").arg(Math.round(d / 3600))
  }
  function fmtDist(d) {
    if (d === null || d === undefined) return "?"
    return d < 10 ? Commons.I18n.formatNumber(d, 1) + " m" : Math.round(d) + " m"
  }
  function isOpen(g) {
    for (var i = 0; i < g.members.length; i++) if (g.members[i].sec === "open") return true
    return false
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  onOpenedChanged: if (opened) {
    toward = false
    cursor = -1
    stopHunt()
    Qt.callLater(function() { if (panel.loadedContent) panel.loadedContent.forceActiveFocus() })
  }

  Service {
    id: radar
    active: root.opened
    watchFirewall: root.settings && root.settings.watchFirewall === false ? false : true
  }

  Timer {
    interval: 33
    repeat: true
    running: root.opened && root.animate
    onTriggered: root.sweep = (root.sweep + 0.055) % (2 * Math.PI)
  }

  ShellIpc {
    target: root.ipcTarget
    function open(): void { root.open() }
    function close(): void { root.close() }
    function toggle(): void { root.toggle() }
    function status(): string { return String(radar.recentRefusals) }
  }

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: "\u{F0437}"
    active: radar.recentRefusals > 0 || radar.twinAlerts.length > 0
    tooltipText: strings.t("title")
      + (radar.twinAlerts.length > 0 ? "\n" + strings.t("twin.line").arg(radar.twinAlerts[0].name).arg(strings.t("twin." + radar.twinAlerts[0].reason)) : "")
      + "\n" + (radar.recentRefusals > 0
        ? strings.tn("tooltip.refused", radar.recentRefusals).arg(Commons.I18n.formatNumber(radar.recentRefusals))
        : strings.t("tooltip.quiet"))
    onPressed: function(buttonCode) { root.toggle() }
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: panel.loadedContent
    contentWidth: panel.fittedContentWidth(Style.space(440))
    contentHeight: panel.fittedContentHeight(panel.loadedContentHeight, Style.space(720))

    content: PanelKeyCatcher {
      implicitHeight: column.implicitHeight
      anchors.fill: parent
      onCloseRequested: { if (root.hunting) root.stopHunt(); else root.close() }
      onMoveRequested: function(dx, dy) {
        if (root.hunting || root.toward || dy === 0) return
        root.cursor = Math.max(0, Math.min(root.topGroups.length - 1, root.cursor + dy))
      }
      onActivateRequested: { if (!root.hunting && !root.toward && root.cursor >= 0) root.startHunt(root.cursor) }
      onTabRequested: function(direction) { root.switchPanel(direction) }
      onTextKey: function(t) { if (!root.hunting && (t === "v" || t === "V")) root.toward = !root.toward }

      Column {
        id: column
        width: parent.width
        spacing: Style.space(10)

        PanelHero {
          width: parent.width
          title: strings.t("title")
          meta: radar.missing ? strings.t("missing")
            : (!radar.ready ? strings.t("scanning")
               : strings.t("meta").arg(radar.wifiCount).arg(radar.btCount).arg(radar.refused.length))
          foreground: root.foreground
          fontFamily: root.fontFamily
          iconComponent: Component {
            Text {
              textFormat: Text.PlainText
              text: "\u{F0437}"
              color: (radar.recentRefusals > 0 || radar.twinAlerts.length > 0) ? root.urgent : root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.display
            }
          }
        }

        // ---------------------------------------------------------------- evil twins
        Repeater {
          model: radar.twinAlerts
          delegate: Text {
            required property var modelData
            width: column.width
            wrapMode: Text.WordWrap
            textFormat: Text.PlainText
            text: "⚠ " + strings.t("twin.line").arg(modelData.name).arg(strings.t("twin." + modelData.reason))
            color: root.urgent
            font.family: root.fontFamily
            font.pixelSize: Style.font.bodySmall
            font.bold: true
          }
        }

        // ---------------------------------------------------------------- radar
        Canvas {
          id: canvas
          visible: !root.toward && !root.hunting
          width: parent.width
          height: Math.round(width * 0.62)
          renderStrategy: Canvas.Cooperative
          onPaint: {
            var ctx = getContext("2d")
            ctx.reset()
            var cx = width / 2, cy = height / 2
            var R = Math.min(cy - 6, cx - 6)
            var rings = [1, 3, 10, 30], dmax = 40
            function rad(d) { return R * Math.log(1 + Math.min(d, dmax)) / Math.log(1 + dmax) }
            ctx.lineWidth = 1
            ctx.strokeStyle = Qt.rgba(root.dim.r, root.dim.g, root.dim.b, 0.55)
            ctx.fillStyle = root.dim
            ctx.font = Math.round(Style.font.caption) + "px '" + root.fontFamily + "'"
            for (var i = 0; i < rings.length; i++) {
              ctx.beginPath(); ctx.arc(cx, cy, rad(rings[i]), 0, 2 * Math.PI); ctx.stroke()
              if (rings[i] > 1) ctx.fillText(rings[i] + " m", cx + rad(rings[i]) + 3, cy - 3)
            }
            ctx.beginPath(); ctx.moveTo(cx - R, cy); ctx.lineTo(cx + R, cy); ctx.stroke()
            // sweep with a short afterglow
            if (root.animate) {
              for (var k = 0; k < 8; k++) {
                var a = root.sweep - k * 0.05
                ctx.strokeStyle = Qt.rgba(root.wifiColor.r, root.wifiColor.g, root.wifiColor.b, 0.5 * (1 - k / 8))
                ctx.beginPath(); ctx.moveTo(cx, cy); ctx.lineTo(cx + R * Math.cos(a), cy + R * Math.sin(a)); ctx.stroke()
              }
            }
            // blips: Wi-Fi diamonds above the axis, Bluetooth dots below
            var gs = radar.groups
            for (var g = 0; g < gs.length; g++) {
              var grp = gs[g]
              for (var j = 0; j < grp.members.length; j++) {
                var m = grp.members[j]
                if (m.dist === null) continue
                var r = rad(m.dist)
                var x = cx + r * Math.cos(m.angle), y = cy + r * Math.sin(m.angle)
                var diff = ((root.sweep - m.angle) % (2 * Math.PI) + 2 * Math.PI) % (2 * Math.PI)
                var glow = root.animate ? 1 - Math.min(diff / Math.PI, 1) * 0.55 : 1
                var col = grp.kind === "wifi" ? (grp.alert ? root.urgent : (m.sec === "open" ? root.warning : root.wifiColor)) : root.btColor
                ctx.fillStyle = Qt.rgba(col.r, col.g, col.b, glow)
                ctx.beginPath()
                if (grp.kind === "wifi") {
                  ctx.moveTo(x, y - 4); ctx.lineTo(x + 4, y); ctx.lineTo(x, y + 4); ctx.lineTo(x - 4, y)
                } else {
                  ctx.arc(x, y, 3.2, 0, 2 * Math.PI)
                }
                ctx.fill()
              }
            }
            ctx.fillStyle = root.foreground
            ctx.beginPath(); ctx.arc(cx, cy, 2.5, 0, 2 * Math.PI); ctx.fill()
          }
          Connections { target: radar; function onGroupsChanged() { canvas.requestPaint(); root.recordHunt() } }
          Connections { target: root; function onSweepChanged() { canvas.requestPaint() } }
        }

        Text {
          visible: !root.toward && !root.hunting
          width: parent.width
          textFormat: Text.PlainText
          wrapMode: Text.WordWrap
          text: (radar.phones > 0 ? strings.tn("phones", radar.phones).arg(radar.phones) + "   " : "") + strings.t("noBearing")
          color: root.dim
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
        }

        // ---------------------------------------------------------------- nearest sources
        Column {
          visible: !root.toward && !root.hunting
          width: parent.width
          spacing: Style.space(3)
          Repeater {
            model: root.topGroups
            delegate: Item {
              id: row
              required property var modelData
              required property int index
              width: parent ? parent.width : 0
              height: nameText.implicitHeight
              Rectangle {
                anchors.fill: parent
                anchors.margins: -Style.space(2)
                radius: Style.space(3)
                color: Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.08)
                visible: root.cursor === row.index || rowMouse.containsMouse
              }
              MouseArea {
                id: rowMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: { root.cursor = row.index; root.startHunt(row.index) }
              }
              readonly property var best: modelData.members[0]
              readonly property bool open: root.isOpen(modelData)
              readonly property bool twin: modelData.alert !== null && modelData.alert !== undefined
              readonly property color tint: modelData.kind === "wifi" ? (twin ? root.urgent : (open ? root.warning : root.wifiColor)) : root.btColor
              Text {
                id: nameText
                textFormat: Text.PlainText
                width: parent.width * 0.58
                elide: Text.ElideRight
                text: (modelData.kind === "wifi" ? "◆ " : "● ") + modelData.name
                      + (modelData.members.length > 1 ? "  ×" + modelData.members.length : "")
                color: parent.tint
                font.family: root.fontFamily
                font.pixelSize: Style.font.bodySmall
              }
              Text {
                textFormat: Text.PlainText
                x: parent.width * 0.58
                width: parent.width * 0.18
                text: modelData.kind === "wifi"
                      ? (parent.twin ? "⚠ " + strings.t("twin") : (parent.open ? "⚠ " + strings.t("open") : (best.sec === "enterprise" ? strings.t("enterprise") : best.sec)))
                      : best.detail
                elide: Text.ElideRight
                color: parent.twin ? root.urgent : (parent.open ? root.warning : root.dim)
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }
              Text {
                textFormat: Text.PlainText
                anchors.right: parent.right
                text: (best.dbm === null ? "?" : Math.round(best.dbm) + " dBm") + "  " + root.fmtDist(best.dist)
                      + (best.trend > 0 ? " ▲" : best.trend < 0 ? " ▼" : "  ")
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }
            }
          }
        }

        Text {
          visible: !root.toward && !root.hunting
          width: parent.width
          textFormat: Text.PlainText
          text: strings.t("list.hint")
          color: root.dim
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
        }

        // ---------------------------------------------------------------- hunt
        Column {
          id: hunt
          visible: root.hunting
          width: parent.width
          spacing: Style.space(8)
          readonly property var m: root.huntMember
          readonly property color tint: root.huntKind === "wifi" ? root.wifiColor : root.btColor
          readonly property real slope: { root.huntHist; return root.huntSlope() }

          Text {
            width: parent.width
            elide: Text.ElideRight
            textFormat: Text.PlainText
            text: strings.t("hunt.title").arg((root.huntKind === "wifi" ? "◆ " : "● ") + root.huntName)
            color: hunt.tint
            font.family: root.fontFamily
            font.pixelSize: Style.font.subtitle
            font.bold: true
          }
          Text {
            visible: hunt.m === null
            textFormat: Text.PlainText
            text: strings.t("hunt.gone")
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
          }
          Row {
            visible: hunt.m !== null
            spacing: Style.space(16)
            Text {
              textFormat: Text.PlainText
              text: hunt.m && hunt.m.dbm !== null ? Math.round(hunt.m.dbm) + " dBm" : "?"
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.display
              font.bold: true
            }
            Column {
              anchors.verticalCenter: parent.verticalCenter
              Text {
                textFormat: Text.PlainText
                text: "≈ " + root.fmtDist(hunt.m ? hunt.m.dist : null)
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.body
              }
              Text {
                textFormat: Text.PlainText
                text: (hunt.slope > 0.3 ? strings.t("hunt.warmer") : hunt.slope < -0.3 ? strings.t("hunt.colder") : strings.t("hunt.steady"))
                      + "  " + (hunt.slope >= 0 ? "+" : "") + Commons.I18n.formatNumber(hunt.slope, 1) + " dB/s"
                color: hunt.slope > 0.3 ? root.urgent : hunt.slope < -0.3 ? root.wifiColor : root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.bodySmall
                font.bold: true
              }
            }
          }
          // gauge from far to very near, with the best reading so far
          Item {
            visible: hunt.m !== null
            width: parent.width
            height: Style.space(30)
            Rectangle {
              id: track
              y: Style.space(8)
              width: parent.width
              height: Style.space(8)
              radius: height / 2
              color: Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.10)
              Rectangle {
                width: hunt.m && hunt.m.dbm !== null ? parent.width * root.frac(hunt.m.dbm) : 0
                height: parent.height
                radius: parent.radius
                color: hunt.m && hunt.m.dbm > -60 ? root.urgent : hunt.tint
                Behavior on width { NumberAnimation { duration: Style.duration(180); easing.type: Easing.OutCubic } }
              }
            }
            Text {
              visible: root.huntHist.length > 0
              x: Math.max(0, Math.min(parent.width - width, track.width * root.frac(root.huntPeak) - width / 2))
              y: track.y + track.height
              textFormat: Text.PlainText
              text: "▲"
              color: root.warning
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
            }
            Text {
              y: 0 - Style.space(6)
              textFormat: Text.PlainText
              text: strings.t("hunt.far")
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
            }
            Text {
              y: 0 - Style.space(6)
              anchors.right: parent.right
              textFormat: Text.PlainText
              text: strings.t("hunt.near")
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
            }
          }
          Text {
            visible: root.huntHist.length > 0
            textFormat: Text.PlainText
            text: strings.t("hunt.peak").arg(Math.round(root.huntPeak)).arg(root.ago(root.huntPeakTime))
            color: root.warning
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
          }
          Canvas {
            id: spark
            width: parent.width
            height: Style.space(48)
            onPaint: {
              var ctx = getContext("2d")
              ctx.reset()
              var h = root.huntHist
              if (h.length < 2) return
              ctx.strokeStyle = hunt.tint
              ctx.lineWidth = 1.5
              ctx.beginPath()
              for (var i = 0; i < h.length; i++) {
                var x = width * i / Math.max(h.length - 1, 30), y = height * (1 - root.frac(h[i].dbm))
                if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y)
              }
              ctx.stroke()
            }
            Connections { target: root; function onHuntHistChanged() { spark.requestPaint() } }
          }
          Text {
            width: parent.width
            wrapMode: Text.WordWrap
            textFormat: Text.PlainText
            text: strings.t("hunt.hint")
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
          }
        }

        // ---------------------------------------------------------------- toward me
        Text {
          visible: !root.hunting
          width: parent.width
          textFormat: Text.PlainText
          text: strings.t("towardMe") + (radar.refused.length ? "  (" + radar.refused.length + ")" : "") + "   · " + strings.t("towardMe.hint")
          color: radar.recentRefusals > 0 ? root.urgent : root.dim
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
          font.bold: root.toward
        }

        Column {
          visible: root.toward
          width: parent.width
          spacing: Style.space(4)
          Text {
            visible: radar.refused.length === 0
            textFormat: Text.PlainText
            text: strings.t("refused.none")
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.bodySmall
          }
          Repeater {
            model: radar.refused.slice(0, root.maxRefused)
            delegate: Text {
              required property var modelData
              width: parent ? parent.width : 0
              elide: Text.ElideRight
              textFormat: Text.PlainText
              text: strings.t("refused.row").arg(root.ago(modelData.last)).arg(modelData.src)
                    .arg(modelData.proto).arg(modelData.port).arg(modelData.count) + (modelData.docker ? "  ⧉" : "")
              color: Date.now() / 1000 - modelData.last < 600 ? root.urgent : root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.bodySmall
            }
          }
          Text {
            visible: radar.refused.length > root.maxRefused
            textFormat: Text.PlainText
            text: strings.t("more").arg(radar.refused.length - root.maxRefused)
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
          }
          Item { width: 1; height: Style.space(6) }
          Text {
            visible: radar.btEvents.length === 0
            textFormat: Text.PlainText
            text: strings.t("bt.none")
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.bodySmall
          }
          Repeater {
            model: radar.btEvents.slice(0, root.maxBtEvents)
            delegate: Text {
              required property var modelData
              width: parent ? parent.width : 0
              elide: Text.ElideRight
              textFormat: Text.PlainText
              text: strings.t("bt.row").arg(root.ago(modelData.time)).arg(modelData.device).arg(strings.t("bt." + modelData.what))
              color: root.btColor
              font.family: root.fontFamily
              font.pixelSize: Style.font.bodySmall
            }
          }
          Text {
            visible: radar.btEvents.length > root.maxBtEvents
            textFormat: Text.PlainText
            text: strings.t("more").arg(radar.btEvents.length - root.maxBtEvents)
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
          }
        }
      }
    }
  }
}
