// Menu-bar indicator + 0-token global hotkey controller for claude-speaker.
//
// Two modes:
//   speaking-badge --daemon   Stay alive in the menu bar (LaunchAgent) so
//                             global hotkeys and clickable actions work 24/7:
//                               ⌃⌥R   replay last summary (`rr`)
//                               ⌃⌥⇧R  replay full response (`rr full`)
//                               ⌃⌥S   stop speaking (`shh`)
//                             Shows `🔈` while idle and mirrors ~/.claude/tts-badge.txt
//                             (`🔊 <name>` / `🟡 N waiting`) while active.
//   speaking-badge            Transient mode (spawned on demand when the daemon
//                             isn't installed): shows tts-badge.txt and quits
//                             once the file goes away.
//
// Uses Carbon RegisterEventHotKey (no Accessibility permissions needed) and
// NSApplication .accessory policy (no Dock icon, never steals focus).
//
// Built by install.sh:
//   swiftc -O -framework AppKit -framework Carbon -o ~/.claude/scripts/speaking-badge scripts/speaking-badge.swift

import AppKit
import Carbon
import Darwin
import Foundation

let env = ProcessInfo.processInfo.environment
let claudeDir: String = {
    if let override = env["CLAUDE_DIR"], !override.isEmpty {
        return (override as NSString).expandingTildeInPath
    }
    return ("~/.claude" as NSString).expandingTildeInPath
}()
let badgeFile = (claudeDir as NSString).appendingPathComponent("tts-badge.txt")
let scriptsDir = (claudeDir as NSString).appendingPathComponent("scripts")
let repeatHook = (scriptsDir as NSString).appendingPathComponent("repeat-hook.py")
let lockFile = (scriptsDir as NSString).appendingPathComponent(".speaking-badge.lock")

let isDaemon = CommandLine.arguments.contains("--daemon")
let idleTitle = "🔈"
let maxLifetime: TimeInterval = 3600  // transient backstop only

// Single-instance lock so spawning on demand never creates a second icon.
try? FileManager.default.createDirectory(atPath: scriptsDir, withIntermediateDirectories: true)
let lockFd = open(lockFile, O_CREAT | O_RDWR, 0o644)
if lockFd >= 0 {
    if flock(lockFd, LOCK_EX | LOCK_NB) != 0 {
        exit(0)
    }
}

func currentText() -> String? {
    guard let raw = try? String(contentsOfFile: badgeFile, encoding: .utf8)
    else { return nil }
    let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    return text.isEmpty ? nil : text
}

if !isDaemon && currentText() == nil {
    exit(0)
}

let pythonBin: String = {
    for cand in ["/usr/bin/python3", "/opt/homebrew/bin/python3", "/usr/local/bin/python3"] {
        if FileManager.default.isExecutableFile(atPath: cand) {
            return cand
        }
    }
    return "/usr/bin/env"
}()

func runHotkeyAction(_ action: String) {
    guard FileManager.default.fileExists(atPath: repeatHook) else { return }
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: pythonBin)
    if pythonBin == "/usr/bin/env" {
        proc.arguments = ["python3", repeatHook, "--hotkey", action]
    } else {
        proc.arguments = [repeatHook, "--hotkey", action]
    }
    var childEnv = ProcessInfo.processInfo.environment
    childEnv["CLAUDE_DIR"] = claudeDir
    proc.environment = childEnv
    proc.standardOutput = FileHandle.nullDevice
    proc.standardError = FileHandle.nullDevice
    try? proc.run()
}

final class MenuActions: NSObject {
    @objc func replayLatest(_ sender: Any?) { runHotkeyAction("latest") }
    @objc func replayFull(_ sender: Any?)   { runHotkeyAction("full") }
    @objc func stopVoice(_ sender: Any?)    { runHotkeyAction("stop") }
    @objc func replayAll(_ sender: Any?)    { runHotkeyAction("all") }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)

let actions = MenuActions()
let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
statusItem.autosaveName = "com.claude-speaker.badge"

let menu = NSMenu()
let statusHeader = NSMenuItem(title: "Idle", action: nil, keyEquivalent: "")
statusHeader.isEnabled = false
menu.addItem(statusHeader)
menu.addItem(NSMenuItem.separator())

let itemLatest = NSMenuItem(title: "Replay Last Summary (rr)", action: #selector(MenuActions.replayLatest(_:)), keyEquivalent: "r")
itemLatest.keyEquivalentModifierMask = [.control, .option]
itemLatest.target = actions
menu.addItem(itemLatest)

let itemFull = NSMenuItem(title: "Replay Full Response (rr full)", action: #selector(MenuActions.replayFull(_:)), keyEquivalent: "R")
itemFull.keyEquivalentModifierMask = [.control, .option, .shift]
itemFull.target = actions
menu.addItem(itemFull)

let itemStop = NSMenuItem(title: "Stop Speaking (shh)", action: #selector(MenuActions.stopVoice(_:)), keyEquivalent: "s")
itemStop.keyEquivalentModifierMask = [.control, .option]
itemStop.target = actions
menu.addItem(itemStop)

menu.addItem(NSMenuItem.separator())

let itemAll = NSMenuItem(title: "Replay All Unplayed (rr all)", action: #selector(MenuActions.replayAll(_:)), keyEquivalent: "")
itemAll.target = actions
menu.addItem(itemAll)

statusItem.menu = menu

// Compact title for the menu bar so MacBook Pro notches don't clip it;
// the full text lives in the dropdown header and button tooltip.
func compactTitle(_ full: String) -> String {
    if full.hasPrefix("🔊") { return "🔊" }
    if full.hasPrefix("🟣") { return "🟣" }
    for dot in ["🔴", "🟡", "🟢"] {
        if full.hasPrefix(dot) {
            let digits = full.dropFirst(dot.count).trimmingCharacters(in: .whitespaces)
                .prefix(while: { $0.isNumber })
            return digits.isEmpty ? dot : "\(dot)\(digits)"
        }
    }
    return full.count <= 6 ? full : String(full.prefix(5)) + "…"
}

func syncTitle() {
    if let text = currentText() {
        let short = compactTitle(text)
        if statusItem.button?.title != short {
            statusItem.button?.title = short
        }
        statusItem.button?.toolTip = text
        statusHeader.title = text
    } else if isDaemon {
        if statusItem.button?.title != idleTitle {
            statusItem.button?.title = idleTitle
        }
        statusItem.button?.toolTip = "claude-speaker (⌃⌥R rr · ⌃⌥⇧R rr full · ⌃⌥S shh)"
        statusHeader.title = "Idle — 0-token hotkeys active"
    } else {
        NSApp.terminate(nil)
    }
}

syncTitle()

// Global Carbon hotkeys (no Accessibility permission required).
let hotKeySignature: OSType = 0x4353504B  // "CSPK"
var hotKeyRefs: [EventHotKeyRef?] = []

var eventType = EventTypeSpec(
    eventClass: OSType(kEventClassKeyboard),
    eventKind: UInt32(kEventHotKeyPressed)
)

let handler: EventHandlerUPP = { _, eventRef, _ in
    guard let eventRef = eventRef else { return noErr }
    var hkID = EventHotKeyID()
    let status = GetEventParameter(
        eventRef,
        EventParamName(kEventParamDirectObject),
        EventParamType(typeEventHotKeyID),
        nil,
        MemoryLayout<EventHotKeyID>.size,
        nil,
        &hkID
    )
    if status == noErr {
        switch hkID.id {
        case 1: runHotkeyAction("latest")
        case 2: runHotkeyAction("full")
        case 3: runHotkeyAction("stop")
        default: break
        }
    }
    return noErr
}

InstallEventHandler(GetApplicationEventTarget(), handler, 1, &eventType, nil, nil)

func registerHotKey(id: UInt32, keyCode: Int, modifiers: Int) {
    var ref: EventHotKeyRef?
    let hkID = EventHotKeyID(signature: hotKeySignature, id: id)
    if RegisterEventHotKey(UInt32(keyCode), UInt32(modifiers), hkID, GetApplicationEventTarget(), 0, &ref) == noErr {
        hotKeyRefs.append(ref)
    }
}

registerHotKey(id: 1, keyCode: kVK_ANSI_R, modifiers: controlKey | optionKey)
registerHotKey(id: 2, keyCode: kVK_ANSI_R, modifiers: controlKey | optionKey | shiftKey)
registerHotKey(id: 3, keyCode: kVK_ANSI_S, modifiers: controlKey | optionKey)

Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { _ in
    syncTitle()
}

if !isDaemon {
    Timer.scheduledTimer(withTimeInterval: maxLifetime, repeats: false) { _ in
        NSApp.terminate(nil)
    }
}

signal(SIGTERM, SIG_IGN)
let sigTermSource = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
sigTermSource.setEventHandler { NSApp.terminate(nil) }
sigTermSource.resume()

app.run()
