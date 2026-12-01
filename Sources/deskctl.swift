// deskctl: mouse, keyboard and window helpers for scripted demos. Run it
// through `desk` so it has Accessibility permission.
//
//   deskctl move X Y [seconds]        glide the pointer there
//   deskctl click X Y [count]         glide there and click
//   deskctl rightclick X Y
//   deskctl drag X1 Y1 X2 Y2 [seconds]
//   deskctl type "text" [perKeySeconds]
//   deskctl key cmd+shift+4           press a combo (also: down, up, return, f11...)
//   deskctl hold KEY seconds          hold a key or combo down (or just a modifier: shift)
//   deskctl scroll DY [steps]
//   deskctl button N                  press an extra mouse button (3 = back, 4 = forward)
//   deskctl windows [app]             on-screen windows: id, app, title, x y w h
//   deskctl pos                       current pointer position

import AppKit
import CoreGraphics
import Foundation

let source = CGEventSource(stateID: .hidSystemState)

func pointer() -> CGPoint { CGEvent(source: nil)?.location ?? .zero }

func post(_ type: CGEventType, _ point: CGPoint, _ button: CGMouseButton = .left, clicks: Int64 = 1) {
    let event = CGEvent(mouseEventSource: source, mouseType: type, mouseCursorPosition: point, mouseButton: button)
    event?.setIntegerValueField(.mouseEventClickState, value: clicks)
    event?.post(tap: .cghidEventTap)
}

func glide(to target: CGPoint, seconds: Double, dragging: Bool = false) {
    let start = pointer()
    let steps = max(1, Int(seconds * 60))
    for i in 1...steps {
        let t = Double(i) / Double(steps)
        let ease = t < 0.5 ? 2 * t * t : 1 - pow(-2 * t + 2, 2) / 2
        let p = CGPoint(x: start.x + (target.x - start.x) * ease, y: start.y + (target.y - start.y) * ease)
        post(dragging ? .leftMouseDragged : .mouseMoved, p)
        usleep(useconds_t(seconds / Double(steps) * 1_000_000))
    }
}

let keyCodes: [String: CGKeyCode] = [
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12,
    "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23,
    "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34,
    "p": 35, "return": 36, "enter": 36, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43,
    "/": 44, "n": 45, "m": 46, ".": 47, "tab": 48, "space": 49, "`": 50, "delete": 51, "backspace": 51,
    "escape": 53, "esc": 53, "f5": 96, "f6": 97, "f7": 98, "f3": 99, "f8": 100, "f9": 101, "f11": 103,
    "f10": 109, "f12": 111, "f4": 118, "f2": 120, "f1": 122, "left": 123, "right": 124, "down": 125,
    "up": 126, "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
]

// Some apps (pynput hotkeys, for one) ignore key events that carry the sending
// process's ID, since that marks them as synthetic. Demos want the app to react
// as it would to a real key press.
func asIfTyped(_ event: CGEvent?) {
    event?.setIntegerValueField(.eventSourceUnixProcessID, value: 0)
}

// Modifier keys and the flag each one sets.
let modifiers: [String: (code: CGKeyCode, flag: CGEventFlags)] = [
    "cmd": (55, .maskCommand), "command": (55, .maskCommand),
    "shift": (56, .maskShift),
    "alt": (58, .maskAlternate), "option": (58, .maskAlternate), "opt": (58, .maskAlternate),
    "ctrl": (59, .maskControl), "control": (59, .maskControl),
]

func postKey(_ code: CGKeyCode, down: Bool, flags: CGEventFlags) {
    // For a modifier's key code this makes a flagsChanged event.
    let event = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: down)
    event?.flags = flags
    asIfTyped(event)
    event?.post(tap: .cghidEventTap)
}

// Modifiers that are down right now, so a Ctrl-C or kill during `hold` can let
// them go instead of leaving the desk with Shift stuck down. Same for a mouse
// button (a drag's, or a click's between its down and up): Desk Runner stops a
// command whose client goes away, and one cut off there would leave it held.
var modifiersDown: [CGKeyCode] = []
var keyDown: CGKeyCode?
var buttonUp: (() -> Void)?
let stateLock = NSLock()
// The cleanup posts CoreGraphics events, which isn't safe inside a signal
// handler (the main thread may be inside CoreGraphics holding its locks). So
// the signals are caught by dispatch sources on another thread instead.
let signalQueue = DispatchQueue(label: "deskctl.signals")
let signalSources = [SIGINT, SIGTERM, SIGHUP].map { sig -> DispatchSourceSignal in
    signal(sig, SIG_IGN)
    let source = DispatchSource.makeSignalSource(signal: sig, queue: signalQueue)
    source.setEventHandler {
        stateLock.lock()
        if let keyDown { postKey(keyDown, down: false, flags: []) }
        for code in modifiersDown.reversed() { postKey(code, down: false, flags: []) }
        buttonUp?()
        exit(128 + sig)
    }
    source.resume()
    return source
}

// Press the modifiers down one at a time, then the key, then let go in reverse,
// like a person would. Setting the flags on the key event alone isn't enough:
// macOS works out the event's text (what keyboardGetUnicodeString returns) from
// the keyboard's modifier state, so "S" came out as "s" and the next key got the
// Shift instead, and the modifiers could still be down for the next mouse event.
func key(_ combo: String, hold: Double = 0) {
    var held: [(code: CGKeyCode, flag: CGEventFlags)] = []
    var name = ""
    for part in combo.lowercased().split(separator: "+").map(String.init) {
        if let modifier = modifiers[part] { held.append(modifier) } else { name = part }
    }
    // With no key besides modifiers ("hold shift 2"), just the modifiers are held.
    let code = keyCodes[name]
    if code == nil, !name.isEmpty || held.isEmpty { fatalError("unknown key: \(combo)") }

    var flags: CGEventFlags = []
    for modifier in held {
        flags.insert(modifier.flag)
        stateLock.lock()
        modifiersDown.append(modifier.code)
        postKey(modifier.code, down: true, flags: flags)
        stateLock.unlock()
        usleep(10_000)
    }
    if let code {
        stateLock.lock()
        keyDown = code
        postKey(code, down: true, flags: flags)
        stateLock.unlock()
    }
    // Not usleep: a long hold overflows its 32-bit microseconds and traps with
    // the modifiers still down.
    Thread.sleep(forTimeInterval: max(hold, 0.03))
    if let code {
        stateLock.lock()
        postKey(code, down: false, flags: flags)
        keyDown = nil
        stateLock.unlock()
    }
    for modifier in held.reversed() {
        usleep(10_000)
        flags.remove(modifier.flag)
        stateLock.lock()
        postKey(modifier.code, down: false, flags: flags)
        modifiersDown.removeLast()
        stateLock.unlock()
    }
    usleep(30_000)
}

let shifted: [Character: String] = [
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
    "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\", ":": ";", "\"": "'", "<": ",", ">": ".", "?": "/", "~": "`",
]

// Press real keys where there is one, so every app sees ordinary typing.
// Anything else (accents, emoji) is sent as a Unicode string.
func type(_ text: String, perKey: Double) {
    for character in text {
        let lower = String(character).lowercased()
        if character == "\n" {
            key("return")
        } else if character == " " {
            key("space")
        } else if let base = shifted[character] {
            key("shift+\(base)")
        } else if keyCodes[lower] != nil, lower.count == 1 {
            key(character.isUppercase ? "shift+\(lower)" : lower)
        } else {
            var units = Array(String(character).utf16)
            for down in [true, false] {
                let event = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: down)
                event?.keyboardSetUnicodeString(stringLength: units.count, unicodeString: &units)
                asIfTyped(event)
                event?.post(tap: .cghidEventTap)
            }
        }
        usleep(useconds_t(perKey * 1_000_000))
    }
}

func windows(app filter: String?) {
    let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
    for info in list {
        guard (info[kCGWindowLayer as String] as? Int) == 0 else { continue }
        let owner = info[kCGWindowOwnerName as String] as? String ?? ""
        if let filter, !owner.localizedCaseInsensitiveContains(filter) { continue }
        let b = info[kCGWindowBounds as String] as? [String: Double] ?? [:]
        let title = info[kCGWindowName as String] as? String ?? ""
        print("\(info[kCGWindowNumber as String] ?? 0)\t\(owner)\t\(title)\t\(Int(b["X"] ?? 0)) \(Int(b["Y"] ?? 0)) \(Int(b["Width"] ?? 0)) \(Int(b["Height"] ?? 0))")
    }
}

var args = Array(CommandLine.arguments.dropFirst())
guard !args.isEmpty else { print("usage: deskctl move|click|rightclick|drag|type|key|hold|scroll|windows|pos ..."); exit(2) }
let command = args.removeFirst()
let n = args.compactMap(Double.init)

switch command {
case "move":
    glide(to: CGPoint(x: n[0], y: n[1]), seconds: n.count > 2 ? n[2] : 0.6)
case "click", "rightclick":
    let p = CGPoint(x: n[0], y: n[1])
    glide(to: p, seconds: 0.6)
    let count = command == "click" && n.count > 2 ? Int64(n[2]) : 1
    let right = command == "rightclick"
    for i in 1...count {
        stateLock.lock()
        buttonUp = { post(right ? .rightMouseUp : .leftMouseUp, p, right ? .right : .left, clicks: i) }
        post(right ? .rightMouseDown : .leftMouseDown, p, right ? .right : .left, clicks: i)
        stateLock.unlock()
        usleep(60_000)
        stateLock.lock()
        buttonUp?()
        buttonUp = nil
        stateLock.unlock()
        usleep(80_000)
    }
case "drag":
    // Check every number before the button goes down: one that's missing or
    // can't be used mid-drag would crash with the left button held. Ten minutes
    // at most, as glide counts its steps in an Int.
    guard (4...5).contains(args.count), n.count == args.count, n.allSatisfy(\.isFinite), n.count < 5 || (0...600).contains(n[4]) else {
        print("usage: deskctl drag X1 Y1 X2 Y2 [seconds, up to 600]")
        exit(2)
    }
    glide(to: CGPoint(x: n[0], y: n[1]), seconds: 0.5)
    stateLock.lock()
    buttonUp = { post(.leftMouseUp, pointer()) }
    post(.leftMouseDown, CGPoint(x: n[0], y: n[1]))
    stateLock.unlock()
    usleep(120_000)
    glide(to: CGPoint(x: n[2], y: n[3]), seconds: n.count > 4 ? n[4] : 0.8, dragging: true)
    usleep(120_000)
    stateLock.lock()
    post(.leftMouseUp, CGPoint(x: n[2], y: n[3]))
    buttonUp = nil
    stateLock.unlock()
case "type":
    type(args[0], perKey: args.count > 1 ? Double(args[1]) ?? 0.04 : 0.04)
case "key":
    key(args[0])
case "hold":
    key(args[0], hold: Double(args[1]) ?? 1)
case "scroll":
    let steps = n.count > 1 ? Int(n[1]) : 10
    for _ in 0..<steps {
        CGEvent(scrollWheelEvent2Source: source, units: .pixel, wheelCount: 1, wheel1: Int32(n[0]) / Int32(steps), wheel2: 0, wheel3: 0)?.post(tap: .cghidEventTap)
        usleep(16_000)
    }
case "button":
    let p = pointer()
    let number = Int64(n[0])
    func postOther(_ type: CGEventType) {
        let event = CGEvent(mouseEventSource: source, mouseType: type, mouseCursorPosition: p, mouseButton: .center)
        event?.setIntegerValueField(.mouseEventButtonNumber, value: number)
        event?.post(tap: .cghidEventTap)
    }
    stateLock.lock()
    buttonUp = { postOther(.otherMouseUp) }
    postOther(.otherMouseDown)
    stateLock.unlock()
    usleep(80_000)
    stateLock.lock()
    buttonUp?()
    buttonUp = nil
    stateLock.unlock()
    usleep(80_000)
case "windows":
    windows(app: args.first)
case "pos":
    let p = pointer()
    print("\(Int(p.x)) \(Int(p.y))")
default:
    print("unknown command \(command)")
    exit(2)
}
