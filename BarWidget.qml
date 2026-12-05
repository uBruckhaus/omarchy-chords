import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "I18n.js" as I18n

// The bar icon toggles the Chords window (a singleton normal GTK window, see chords-toggle):
// left click shows/raises it or hides it when it is in front; right click opens Practice of the
// song practised last; middle click opens Settings. The icon turns the theme's green while a song
// plays (and while Listen records) and the accent while an import finds the chords; all of it
// comes from chords-status.json, which the window rewrites in the private runtime directory when
// that changes. The status names the window's process: once that process is gone (a crash, a
// kill) the icon is plain again, whatever the file still says. An engine process a window could not
// confirm gone when it ended (`left_engine`, pidfile.left_engine_entry; every later window carries it
// over) may still hold the microphone: the icon stays green while /proc has that process with that
// start time, and is plain once it is gone.
BarWidget {
  id: root

  moduleName: "ubruckhaus.chords"

  // a plugin folder with a space or another escaped character in its path still finds the script
  readonly property string togglePath: decodeURIComponent(Qt.resolvedUrl("chords-toggle").toString().replace(/^file:\/\//, ""))
  readonly property string home: Quickshell.env("HOME") || ""
  readonly property string runtimeDir: Quickshell.env("XDG_RUNTIME_DIR") || ""
  readonly property string configDir: (Quickshell.env("XDG_CONFIG_HOME") || (root.home + "/.config")) + "/omarchy/chords"

  property string languageSetting: "auto"
  readonly property string systemLang: I18n.systemLanguage(Quickshell.env("LC_ALL"), Quickshell.env("LC_MESSAGES"), Quickshell.env("LANG"))
  readonly property string lang: I18n.resolve(languageSetting, systemLang)
  function t(key, args) { return I18n.tr(lang, key, args) }

  property bool playing: false
  property bool listening: false
  property bool microphone: false
  property bool busy: false
  property string title: ""
  // the window's process from the status file, and whether /proc still has it
  property string statusPid: ""
  property string statusStart: ""
  property bool processAlive: true
  // `left_engine`: an engine process not confirmed gone, and whether /proc still has it
  property string leftPid: ""
  property string leftStart: ""
  property bool leftAlive: false
  property string green: "#66c98b"

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  function readStatus(text) {
    try {
      const data = JSON.parse(text || "{}")
      const on = data.running === true
      root.playing = on && data.playing === true
      root.listening = on && data.listening === true
      root.microphone = on && data.microphone === true
      root.busy = on && data.busy === true
      // the tooltip is shell text (rich text possible): no markup characters, no control characters
      root.title = typeof data.title === "string"
                   ? data.title.replace(/[<>&\u0000-\u001f\u007f-\u009f]/g, "").slice(0, 160) : ""
      const pid = on && Number.isInteger(data.pid) && data.pid > 0 ? String(data.pid) : ""
      const start = on && typeof data.starttime === "string" && /^[0-9]{1,20}$/.test(data.starttime)
                    ? data.starttime : ""
      // only a new window (another pid/start time) counts as alive until /proc says otherwise:
      // the same stale status read again keeps the icon plain (no flash after a crash)
      if (pid !== root.statusPid || start !== root.statusStart) root.processAlive = true
      root.statusPid = pid
      root.statusStart = start
      if (root.statusPid !== "") procFile.reload()
      // read whatever `running` says: it outlives the window that left it
      const left = data.left_engine
      const lpid = left && left.microphone === true && Number.isInteger(left.pid) && left.pid > 0 ? String(left.pid) : ""
      const lstart = lpid !== "" && typeof left.starttime === "string" && /^[0-9]{1,20}$/.test(left.starttime)
                     ? left.starttime : ""
      if (lstart === "" || lpid !== root.leftPid || lstart !== root.leftStart) root.leftAlive = false
      root.leftPid = lstart !== "" ? lpid : ""
      root.leftStart = lstart
      if (root.leftPid !== "") leftProcFile.reload()
    } catch (e) {
      root.playing = false
      root.listening = false
      root.microphone = false
      root.busy = false
      root.title = ""
      root.statusPid = ""
      root.statusStart = ""
      root.leftPid = ""
      root.leftStart = ""
      root.leftAlive = false
    }
  }

  // /proc/<pid>/stat of the window: gone, or another process with that pid (other start time),
  // means the window ended without resetting the status (it crashed or was killed).
  function readProc(text) {
    const t = text || ""
    if (t === "" || root.statusStart === "") { root.processAlive = true; return }
    const fields = t.slice(t.lastIndexOf(")") + 2).split(" ")
    root.processAlive = fields.length > 19 ? fields[19] === root.statusStart : true
  }

  // /proc/<pid>/stat of the left engine: green only while it is there with the same start time
  function readLeftProc(text) {
    const t = text || ""
    const fields = t.slice(t.lastIndexOf(")") + 2).split(" ")
    root.leftAlive = root.leftStart !== "" && fields.length > 19 && fields[19] === root.leftStart
  }

  FileView {
    id: statusFile
    path: root.runtimeDir !== "" ? root.runtimeDir + "/chords-status.json" : ""
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: root.readStatus(text())
    onLoadFailed: root.readStatus("{}")
  }

  FileView {
    id: procFile
    path: root.statusPid !== "" ? "/proc/" + root.statusPid + "/stat" : ""
    printErrors: false
    onLoaded: root.readProc(text())
    onLoadFailed: root.processAlive = false
  }

  FileView {
    id: leftProcFile
    path: root.leftPid !== "" ? "/proc/" + root.leftPid + "/stat" : ""
    printErrors: false
    onLoaded: root.readLeftProc(text())
    onLoadFailed: root.leftAlive = false
  }

  readonly property bool live: root.statusPid === "" || root.processAlive

  FileView {
    id: settingsFile
    path: root.configDir + "/settings.json"
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: {
      try {
        const data = JSON.parse(text() || "{}")
        root.languageSetting = typeof data.language === "string" ? data.language : "auto"
      } catch (e) {
        root.languageSetting = "auto"
      }
    }
  }

  // The playing state's green is the theme's own (the shell's Color has none).
  FileView {
    id: colorsFile
    path: root.home + "/.local/state/omarchy/current/theme/colors.toml"
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: {
      const match = /^\s*green\s*=\s*"(#[0-9a-fA-F]{6})"/m.exec(text() || "")
      root.green = match ? match[1] : "#66c98b"
    }
  }

  // Atomic replaces can slip past the watch: read both again now and then.
  Timer {
    interval: 15000
    running: true
    repeat: true
    onTriggered: {
      statusFile.reload()
      settingsFile.reload()
      if (root.statusPid !== "") procFile.reload()
      if (root.leftPid !== "") leftProcFile.reload()
    }
  }

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    // U+F0771: md-guitar-acoustic.
    text: "\u{F0771}"
    // green while it plays, records or the tuner's microphone is open, the accent while an import
    // finds the chords
    active: root.leftAlive || root.live && (root.playing || root.listening || root.microphone || root.busy)
    activeColor: root.leftAlive || root.playing || root.listening || root.microphone ? root.green : Commons.Color.accent
    tooltipText: root.leftAlive ? root.t("microphone")
                 : !root.live ? root.t("tip")
                 : root.microphone ? root.t("microphone")
                 : root.listening ? root.t("listening")
                 : root.playing ? root.t("playing", [root.title])
                 : root.busy ? root.t("busy")
                 : root.t("tip")

    onPressed: function(mouseButton) {
      if (!root.bar) return
      if (mouseButton === Qt.RightButton)
        Quickshell.execDetached([root.togglePath, "--page", "practice", "--last"])
      else if (mouseButton === Qt.MiddleButton)
        Quickshell.execDetached([root.togglePath, "--page", "settings"])
      else
        Quickshell.execDetached([root.togglePath])
    }
  }
}
