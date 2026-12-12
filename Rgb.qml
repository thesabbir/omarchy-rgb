import QtQuick
import QtQuick.Controls as QQC
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// Case lighting (RAM, NZXT fans, monitor strip) through OpenRGB, driven by the
// bundled bin/rgb-fx daemon: moods, music reaction, brightness and speed.
// Left click: panel. Right click: on/off (off hands the lights back to the
// OpenRGB profile). Scroll: brightness.
Panel {
  id: root
  moduleName: "sabbir.rgb"
  ipcTarget: "sabbir.rgb"

  readonly property string script: decodeURIComponent(Qt.resolvedUrl("bin/rgb-fx").toString().replace(/^file:\/\//, ""))
  readonly property color accent: Commons.Color.accent
  readonly property color fg: root.bar ? root.bar.foreground : Commons.Color.foreground

  property bool lightsOn: false
  property bool busy: false
  property string mood: "aurora"
  property bool music: true
  property string musicStyle: "pulse"
  property int brightness: 80
  property int speed: 50
  property int sensitivity: 60
  property var devices: ({ strip: true, fans: true, ram: true })
  property bool sleepWithScreen: true
  property string solidColor: "#ff6a00"
  property int lagMs: 80
  property int syncOffset: 0
  property bool syncing: false
  readonly property var swatches: ["#ff1a1a", "#ff6a00", "#ffc400", "#7dff1a", "#00e5b0", "#0aa0ff", "#2b3bff", "#8a2bff", "#ff2fa8", "#ffffff"]
  readonly property var moodChips: moods.filter(function(m) { return m.name !== "solid" })
  function pickColor(c) {
    solidColor = c
    mood = "solid"
    colorApply.restart()
    if (!lightsOn) togglePower()
  }
  property var moods: []
  property var styles: ["pulse", "spectrum", "wave"]
  property string profile: "default"
  property var fxStatus: null

  Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  function pct(v) { return Commons.I18n.formatNumber(Math.round(v), 0) + "%" }
  function moodLabel(m) { return strings.t("mood." + m) }
  function moodPalette(m) {
    for (var i = 0; i < moods.length; i++) if (moods[i].name === m) return moods[i].palette
    return ["#808080"]
  }
  function refresh() { if (!jsonProc.running) jsonProc.running = true }
  function apply(kv) { Quickshell.execDetached([root.script, "set"].concat(kv)) }
  function togglePower() {
    if (powerProc.running) return
    busy = true
    lightsOn = !lightsOn
    powerProc.command = [root.script, lightsOn ? "on" : "off"]
    powerProc.running = true
  }
  function setDevice(name) {
    var d = Object.assign({}, devices)
    d[name] = !d[name]
    devices = d
    apply([name + "=" + (d[name] ? 1 : 0)])
  }
  readonly property string statusText: {
    if (!lightsOn) return strings.t("status.off").arg(profile)
    if (fxStatus && fxStatus.error) return fxStatus.error
    if (!fxStatus || !fxStatus.connected) return strings.t("status.starting")
    if (sleepWithScreen && !fxStatus.screen) return strings.t("status.sleeping")
    var parts = [moodLabel(mood)]
    if (music) parts.push(fxStatus.presence > 0.5 ? strings.t("status.music").arg(strings.t("style." + musicStyle)) : strings.t("status.quiet"))
    return parts.join(" · ")
  }

  Component.onCompleted: refresh()
  onOpenedChanged: if (opened) refresh()
  Timer { interval: 1500; repeat: true; running: root.opened; onTriggered: root.refresh() }

  Process {
    id: jsonProc
    command: [root.script, "json"]
    stdout: StdioCollector {
      onStreamFinished: {
        var s
        try { s = JSON.parse(String(text)) } catch (e) { return }
        if (!s || typeof s !== "object" || !s.state) return
        root.lightsOn = s.on === true
        var st = s.state
        if (Array.isArray(s.moods)) root.moods = s.moods.slice(0, 20).map(function(m) {
          return { name: String(m.name).slice(0, 24),
                   palette: (Array.isArray(m.palette) ? m.palette : []).slice(0, 8).map(String)
                     .filter(function(c) { return /^#[0-9a-fA-F]{6}$/.test(c) }) }
        })
        if (Array.isArray(s.styles)) root.styles = s.styles.slice(0, 6).map(String)
        // Don't stomp a slider mid-drag.
        if (!sliderApply.running) {
          root.brightness = Math.max(0, Math.min(100, Number(st.brightness) || 0))
          root.speed = Math.max(0, Math.min(100, Number(st.speed) || 0))
          root.sensitivity = Math.max(0, Math.min(100, Number(st.sensitivity) || 0))
        }
        root.mood = String(st.mood)
        root.music = st.music === true
        root.musicStyle = String(st.style)
        root.devices = { strip: st.strip === true, fans: st.fans === true, ram: st.ram === true }
        root.sleepWithScreen = st.sleep !== false
        if (!colorApply.running && /^#[0-9a-f]{6}$/.test(String(st.color))) root.solidColor = String(st.color)
        root.lagMs = Math.max(0, Math.min(600, Number(st.lag_ms) || 0))
        if (!sliderApply.running) root.syncOffset = Math.max(-150, Math.min(250, Number(st.sync_offset) || 0))
        root.profile = String(s.profile || "default").slice(0, 32)
        root.fxStatus = s.status && typeof s.status === "object" ? {
          connected: s.status.connected === true,
          error: String(s.status.error || "").slice(0, 60),
          found: s.status.found || {},
          fps: Number(s.status.fps) || 0,
          presence: Number(s.status.presence) || 0,
          delay: Math.max(0, Math.min(1000, Number(s.status.delay_ms) || 0)),
          btsub: Math.max(0, Math.min(1000, Number(s.status.btsub_ms) || 0)),
          screen: s.status.screen !== false
        } : null
      }
    }
  }
  Process {
    id: powerProc
    onExited: { root.busy = false; root.refresh() }
  }
  // Slider drags: send the latest values once things settle a little.
  property var pendingSet: ({})
  Timer {
    id: sliderApply
    interval: 80
    onTriggered: {
      var kv = []
      for (var k in root.pendingSet) kv.push(k + "=" + root.pendingSet[k])
      root.pendingSet = ({})
      if (kv.length) root.apply(kv)
    }
  }
  Timer { id: colorApply; interval: 90; onTriggered: root.apply(["mood=solid", "color=" + root.solidColor]) }
  Process {
    id: syncProc
    command: [root.script, "sync"]
    onExited: { root.syncing = false; root.refresh() }
  }
  function queue(k, v) { var p = pendingSet; p[k] = Math.round(v); pendingSet = p; sliderApply.restart() }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.lightsOn ? "󱁑" : "󱩋"
    active: root.lightsOn
    activeColor: root.accent
    dimmed: !root.lightsOn
    tooltipText: root.opened ? "" : (root.lightsOn ? strings.t("tooltip.on").arg(root.moodLabel(root.mood)) : strings.t("tooltip.off"))
    onPressed: function(b) {
      if (b === Qt.RightButton) root.togglePower()
      else root.toggle()
    }
    onWheelMoved: function(delta) {
      root.brightness = Math.max(0, Math.min(100, root.brightness + (delta > 0 ? 5 : -5)))
      root.queue("brightness", root.brightness)
    }
  }

  component Label: Text {
    textFormat: Text.PlainText
    color: root.fg
    font.family: root.bar ? root.bar.fontFamily : Style.font.family
    font.pixelSize: Style.font.body
    elide: Text.ElideRight
  }

  component Caption: Text {
    textFormat: Text.PlainText
    color: root.fg
    opacity: 0.6
    font.family: root.bar ? root.bar.fontFamily : Style.font.family
    font.pixelSize: Style.font.caption
    elide: Text.ElideRight
  }

  component GroupHeaderRow: Item {
    id: ghr
    property string title
    property string value
    width: parent.width
    height: ghrTitle.implicitHeight
    PanelSectionHeader { id: ghrTitle; text: ghr.title; foreground: root.fg; fontFamily: root.bar.fontFamily }
    Caption { anchors.right: parent.right; anchors.verticalCenter: parent.verticalCenter; text: ghr.value }
  }

  component SliderRow: Column {
    id: sr
    property string label
    property string value
    property real fraction
    signal moved(real v)
    signal reset()
    width: parent.width
    spacing: Style.space(2)
    Item {
      width: parent.width
      height: srLabel.implicitHeight
      Caption { id: srLabel; text: sr.label }
      Caption { anchors.right: parent.right; text: sr.value }
    }
    PanelSlider {
      bar: root.bar
      width: parent.width
      value: sr.fraction
      onMoved: function(v) { sr.moved(v) }
      onRightClicked: sr.reset()
    }
  }

  // A mood: its name over a strip of its colors.
  component MoodChip: Rectangle {
    id: chip
    property string name
    property var colors: []
    property bool selected: false
    signal picked()
    height: chipText.implicitHeight + swatch.height + Style.space(15)
    radius: Style.cornerRadius
    color: chipMouse.containsMouse ? Qt.alpha(root.fg, 0.06) : "transparent"
    border.width: 1
    border.color: chip.selected ? Qt.alpha(root.accent, 0.9) : Qt.alpha(root.fg, chipMouse.containsMouse ? 0.35 : 0.18)
    Text {
      id: chipText
      anchors.left: parent.left
      anchors.right: parent.right
      anchors.top: parent.top
      anchors.margins: Style.space(7)
      textFormat: Text.PlainText
      text: root.moodLabel(chip.name)
      color: root.fg
      opacity: chip.selected ? 1 : 0.8
      font.family: root.bar ? root.bar.fontFamily : Style.font.family
      font.pixelSize: Style.font.bodySmall
      font.bold: chip.selected
      elide: Text.ElideRight
    }
    Rectangle {
      id: swatch
      anchors.left: parent.left
      anchors.right: parent.right
      anchors.bottom: parent.bottom
      anchors.margins: Style.space(7)
      height: Style.space(4)
      radius: height / 2
      gradient: Gradient {
        orientation: Gradient.Horizontal
        GradientStop { position: 0; color: chip.colors.length > 0 ? chip.colors[0] : "#808080" }
        GradientStop { position: 0.5; color: chip.colors.length > 1 ? chip.colors[1] : (chip.colors[0] || "#808080") }
        GradientStop { position: 1; color: chip.colors.length > 2 ? chip.colors[2] : (chip.colors[chip.colors.length - 1] || "#808080") }
      }
    }
    MouseArea {
      id: chipMouse
      anchors.fill: parent
      hoverEnabled: true
      cursorShape: Qt.PointingHandCursor
      onClicked: chip.picked()
    }
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: panel.loadedContent
    contentWidth: panel.fittedContentWidth(Style.space(360))
    contentHeight: panel.fittedContentHeight(panel.loadedContentHeight)

    content: PanelKeyCatcher {
      anchors.fill: parent
      implicitHeight: column.implicitHeight
      onCloseRequested: root.close()
      onTabRequested: function(direction) { root.switchPanel(direction) }

      Column {
        id: column
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        spacing: Style.space(14)

        Item {
          width: parent.width
          height: Math.max(titleCol.implicitHeight, powerSwitch.implicitHeight)
          Column {
            id: titleCol
            anchors.left: parent.left
            anchors.right: powerSwitch.left
            anchors.rightMargin: Style.space(10)
            anchors.verticalCenter: parent.verticalCenter
            spacing: Style.space(2)
            Label { width: parent.width; text: strings.t("title"); font.bold: true }
            Label { width: parent.width; opacity: 0.6; font.pixelSize: Style.font.bodySmall; text: root.statusText }
          }
          ToggleSwitch {
            id: powerSwitch
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            checked: root.lightsOn
            busy: root.busy
            interactive: !root.busy
            foreground: root.fg
            onToggled: root.togglePower()
          }
        }

        Column {
          width: parent.width
          spacing: Style.space(14)
          opacity: root.lightsOn ? 1 : 0.5
          Behavior on opacity { NumberAnimation { duration: Style.duration(160); easing.type: Easing.OutCubic } }

          // Music: the tile switches it, dragging across it sets sensitivity.
          Column {
            width: parent.width
            spacing: Style.space(6)
            PanelSectionHeader { width: parent.width; text: strings.t("music"); foreground: root.fg; fontFamily: root.bar.fontFamily }
            Rectangle {
              id: musicTile
              width: parent.width
              height: musicText.implicitHeight + Style.space(14)
              radius: Style.cornerRadius
              clip: true
              color: musicMouse.containsMouse ? Qt.alpha(root.fg, 0.05) : "transparent"
              border.width: 1
              border.color: root.music ? Qt.alpha(root.accent, 0.8) : Qt.alpha(root.fg, 0.2)
              Rectangle {
                anchors.left: parent.left
                anchors.top: parent.top
                anchors.bottom: parent.bottom
                anchors.margins: 1
                radius: Math.max(0, parent.radius - 1)
                width: (parent.width - 2) * (root.music ? Math.max(0.04, root.sensitivity / 100) : 0)
                color: Qt.alpha(root.accent, 0.2)
                Behavior on width { NumberAnimation { duration: Style.duration(140); easing.type: Easing.OutCubic } }
              }
              // Live level: a thin bar along the bottom while music is heard.
              Rectangle {
                anchors.left: parent.left
                anchors.bottom: parent.bottom
                anchors.margins: 1
                height: 2
                radius: 1
                visible: root.music && root.lightsOn
                width: (parent.width - 2) * (root.fxStatus ? root.fxStatus.presence : 0)
                color: root.accent
                Behavior on width { NumberAnimation { duration: Style.duration(300); easing.type: Easing.OutCubic } }
              }
              Column {
                id: musicText
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.margins: Style.space(9)
                anchors.verticalCenter: parent.verticalCenter
                spacing: Style.space(1)
                Item {
                  width: parent.width
                  height: musicTitle.implicitHeight
                  Text {
                    id: musicTitle
                    anchors.left: parent.left
                    textFormat: Text.PlainText
                    text: "󰝚  " + strings.t("music.tile")
                    color: root.fg
                    font.family: root.bar ? root.bar.fontFamily : Style.font.family
                    font.pixelSize: Style.font.bodySmall
                    font.bold: true
                  }
                  Text {
                    anchors.right: parent.right
                    anchors.baseline: musicTitle.baseline
                    textFormat: Text.PlainText
                    text: root.music ? strings.t("music.sensitivity").arg(root.pct(root.sensitivity)) : strings.t("off")
                    color: root.fg
                    opacity: root.music ? 0.9 : 0.5
                    font.family: root.bar ? root.bar.fontFamily : Style.font.family
                    font.pixelSize: Style.font.caption
                  }
                }
                Caption { width: parent.width; text: strings.t("music.note"); opacity: 0.5; font.pixelSize: Style.font.caption - 1 }
              }
              MouseArea {
                id: musicMouse
                anchors.fill: parent
                hoverEnabled: true
                acceptedButtons: Qt.LeftButton | Qt.RightButton
                cursorShape: Qt.SizeHorCursor
                property real pressX: 0
                property bool dragging: false
                onPressed: function(m) { pressX = m.x; dragging = false }
                onPositionChanged: function(m) {
                  if (!pressed || (pressedButtons & Qt.LeftButton) === 0) return
                  if (!dragging && Math.abs(m.x - pressX) > Style.space(5)) dragging = true
                  if (dragging) {
                    root.sensitivity = Math.round(Math.max(0, Math.min(1, m.x / width)) * 100)
                    root.queue("sensitivity", root.sensitivity)
                  }
                }
                onReleased: function(m) {
                  if (m.button === Qt.RightButton) { root.sensitivity = 60; root.queue("sensitivity", 60) }
                  else if (!dragging) { root.music = !root.music; root.apply(["music=" + (root.music ? 1 : 0)]) }
                  dragging = false
                }
                onWheel: function(w) {
                  if (w.angleDelta.y === 0) return
                  root.sensitivity = Math.max(0, Math.min(100, root.sensitivity + (w.angleDelta.y > 0 ? 5 : -5)))
                  root.queue("sensitivity", root.sensitivity)
                }
              }
              QQC.ToolTip.visible: musicMouse.containsMouse && !musicMouse.pressed
              QQC.ToolTip.delay: 700
              QQC.ToolTip.text: strings.t("music.tip")
            }
            Grid {
              id: styleGrid
              width: parent.width
              columns: Math.max(1, root.styles.length)
              spacing: Style.space(5)
              opacity: root.music ? 1 : 0.5
              Repeater {
                model: root.styles
                Button {
                  required property string modelData
                  width: (styleGrid.width - styleGrid.spacing * (styleGrid.columns - 1)) / styleGrid.columns
                  text: strings.t("style." + modelData)
                  tooltipText: strings.t("style." + modelData + ".tip")
                  bordered: true
                  selected: root.musicStyle === modelData
                  active: selected && root.music
                  foreground: root.fg
                  accent: root.accent
                  fontFamily: root.bar.fontFamily
                  fontSize: Style.font.bodySmall
                  verticalPadding: Style.space(4)
                  onClicked: {
                    root.musicStyle = modelData
                    root.music = true
                    root.apply(["style=" + modelData, "music=1"])
                  }
                }
              }
            }
            // Sync: the lights wait for the sound to reach you. Measure uses
            // the mic on whatever is playing; the slider nudges by ear.
            Item {
              width: parent.width
              height: Math.max(syncText.implicitHeight, syncButton.implicitHeight)
              opacity: root.music ? 1 : 0.5
              Column {
                id: syncText
                anchors.left: parent.left
                anchors.right: syncButton.left
                anchors.rightMargin: Style.space(10)
                anchors.verticalCenter: parent.verticalCenter
                spacing: Style.space(1)
                Caption {
                  width: parent.width
                  opacity: 0.8
                  text: root.syncing ? strings.t("sync.measuring") : strings.t("sync.title").arg(root.lagMs + (root.fxStatus ? root.fxStatus.btsub : 0))
                }
                Caption {
                  width: parent.width
                  opacity: 0.5
                  font.pixelSize: Style.font.caption - 1
                  text: root.fxStatus && root.fxStatus.btsub > 0
                    ? strings.t("sync.noteSub").arg(root.fxStatus.delay).arg(root.fxStatus.btsub)
                    : strings.t("sync.note").arg(root.fxStatus ? root.fxStatus.delay : 0)
                }
              }
              Button {
                id: syncButton
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                text: strings.t("sync.measure")
                iconText: "󰓃"
                iconSpinning: root.syncing
                tooltipText: strings.t("sync.tip")
                bordered: true
                foreground: root.fg
                fontFamily: root.bar.fontFamily
                fontSize: Style.font.caption
                verticalPadding: Style.space(3)
                onClicked: if (!root.syncing && root.lightsOn) { root.syncing = true; syncProc.running = true }
              }
            }
            SliderRow {
              opacity: root.music ? 1 : 0.5
              label: strings.t("sync.nudge")
              value: root.syncOffset === 0 ? strings.t("sync.nudgeNone")
                : strings.t(root.syncOffset > 0 ? "sync.later" : "sync.earlier").arg(Math.abs(root.syncOffset))
              fraction: (root.syncOffset + 150) / 400
              onMoved: function(v) { root.syncOffset = Math.round((v * 400 - 150) / 5) * 5; root.queue("sync_offset", root.syncOffset) }
              onReset: { root.syncOffset = 0; root.queue("sync_offset", 0) }
            }
          }

          Column {
            width: parent.width
            spacing: Style.space(6)
            PanelSectionHeader { width: parent.width; text: strings.t("moods"); foreground: root.fg; fontFamily: root.bar.fontFamily }
            Grid {
              id: moodGrid
              width: parent.width
              columns: 4
              spacing: Style.space(5)
              Repeater {
                model: root.moodChips
                MoodChip {
                  required property var modelData
                  width: (moodGrid.width - moodGrid.spacing * (moodGrid.columns - 1)) / moodGrid.columns
                  name: modelData.name
                  colors: modelData.palette
                  selected: root.mood === modelData.name
                  onPicked: {
                    root.mood = modelData.name
                    root.apply(["mood=" + modelData.name])
                    if (!root.lightsOn) root.togglePower()
                  }
                }
              }
            }
          }

          // Solid colour: swatches, plus a hue strip for anything in between.
          Column {
            width: parent.width
            spacing: Style.space(6)
            GroupHeaderRow {
              title: strings.t("solid")
              value: root.mood === "solid" ? root.solidColor.toUpperCase() : ""
            }
            Row {
              id: swatchRow
              width: parent.width
              spacing: Style.space(5)
              readonly property real cell: (width - spacing * (root.swatches.length - 1)) / root.swatches.length
              Repeater {
                model: root.swatches
                Rectangle {
                  required property string modelData
                  readonly property bool picked: root.mood === "solid" && root.solidColor === modelData
                  width: swatchRow.cell
                  height: Style.space(22)
                  radius: Style.cornerRadius
                  color: modelData
                  border.width: picked ? 2 : 1
                  border.color: picked ? root.fg : Qt.alpha(root.fg, swatchMouse.containsMouse ? 0.6 : 0.15)
                  MouseArea {
                    id: swatchMouse
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: root.pickColor(parent.modelData)
                  }
                }
              }
            }
            Rectangle {
              id: hueStrip
              width: parent.width
              height: Style.space(10)
              radius: height / 2
              gradient: Gradient {
                orientation: Gradient.Horizontal
                GradientStop { position: 0.0; color: "#ff0000" }
                GradientStop { position: 0.1667; color: "#ffff00" }
                GradientStop { position: 0.3333; color: "#00ff00" }
                GradientStop { position: 0.5; color: "#00ffff" }
                GradientStop { position: 0.6667; color: "#0000ff" }
                GradientStop { position: 0.8333; color: "#ff00ff" }
                GradientStop { position: 1.0; color: "#ff0000" }
              }
              // Marker at the current colour's hue.
              Rectangle {
                visible: root.mood === "solid" && Qt.tint(root.solidColor, "transparent").hsvSaturation > 0.2
                width: Style.space(4)
                height: parent.height + Style.space(6)
                anchors.verticalCenter: parent.verticalCenter
                x: Math.max(0, Math.min(parent.width - width, Qt.tint(root.solidColor, "transparent").hsvHue * parent.width - width / 2))
                radius: width / 2
                color: root.fg
              }
              MouseArea {
                anchors.fill: parent
                anchors.margins: -Style.space(6)
                cursorShape: Qt.CrossCursor
                function pick(x) {
                  var h = Math.max(0, Math.min(0.9999, (x - Style.space(6)) / hueStrip.width))
                  var c = Qt.hsva(h, 1, 1, 1)
                  var hex = function(v) { var t = Math.round(v * 255).toString(16); return t.length < 2 ? "0" + t : t }
                  root.pickColor("#" + hex(c.r) + hex(c.g) + hex(c.b))
                }
                onPressed: function(m) { pick(m.x) }
                onPositionChanged: function(m) { if (pressed) pick(m.x) }
              }
            }
          }

          Column {
            width: parent.width
            spacing: Style.space(8)
            SliderRow {
              label: strings.t("brightness")
              value: root.brightness === 0 ? strings.t("lightsOut") : root.pct(root.brightness)
              fraction: root.brightness / 100
              onMoved: function(v) { root.brightness = Math.round(v * 100); root.queue("brightness", root.brightness) }
              onReset: { root.brightness = 80; root.queue("brightness", 80) }
            }
            SliderRow {
              label: strings.t("speed")
              value: Commons.I18n.formatNumber(Math.pow(2, (root.speed - 50) / 25), 2) + "×"
              fraction: root.speed / 100
              onMoved: function(v) { root.speed = Math.round(v * 100); root.queue("speed", root.speed) }
              onReset: { root.speed = 50; root.queue("speed", 50) }
            }
          }

          Column {
            width: parent.width
            spacing: Style.space(6)
            PanelSectionHeader { width: parent.width; text: strings.t("devices"); foreground: root.fg; fontFamily: root.bar.fontFamily }
            Grid {
              id: devGrid
              width: parent.width
              columns: 3
              spacing: Style.space(5)
              Repeater {
                model: [
                  { key: "strip", icon: "󰟖" },
                  { key: "fans", icon: "󰈐" },
                  { key: "ram", icon: "󰍛" }
                ]
                Button {
                  required property var modelData
                  readonly property int count: root.fxStatus && root.fxStatus.found ? (Number(root.fxStatus.found[modelData.key]) || 0) : 0
                  width: (devGrid.width - devGrid.spacing * (devGrid.columns - 1)) / devGrid.columns
                  text: strings.t("device." + modelData.key)
                  iconText: modelData.icon
                  tooltipText: count > 0 ? strings.tn("device.leds", count).arg(count) : ""
                  bordered: true
                  selected: root.devices[modelData.key] === true
                  active: selected
                  foreground: root.fg
                  accent: root.accent
                  fontFamily: root.bar.fontFamily
                  fontSize: Style.font.bodySmall
                  verticalPadding: Style.space(4)
                  onClicked: root.setDevice(modelData.key)
                }
              }
            }
            Item {
              width: parent.width
              height: Math.max(sleepText.implicitHeight, sleepSwitch.implicitHeight)
              Caption {
                id: sleepText
                anchors.left: parent.left
                anchors.right: sleepSwitch.left
                anchors.rightMargin: Style.space(10)
                anchors.verticalCenter: parent.verticalCenter
                opacity: 0.75
                text: strings.t("sleep")
              }
              ToggleSwitch {
                id: sleepSwitch
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                checked: root.sleepWithScreen
                foreground: root.fg
                onToggled: { root.sleepWithScreen = !root.sleepWithScreen; root.apply(["sleep=" + (root.sleepWithScreen ? 1 : 0)]) }
              }
            }
          }
        }

        Caption {
          width: parent.width
          opacity: 0.45
          wrapMode: Text.WordWrap
          text: root.lightsOn && root.fxStatus && root.fxStatus.connected
            ? strings.t("footer.on").arg(Commons.I18n.formatNumber(root.fxStatus.fps, 0)).arg(root.profile)
            : strings.t("footer.off").arg(root.profile)
        }
      }
    }
  }
}
