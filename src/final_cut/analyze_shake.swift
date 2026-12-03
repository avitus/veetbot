// Run only against a new Final Cut process and a private, uniquely named scratch project.
import AppKit
import ApplicationServices
import Foundation

func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
  var result: CFTypeRef?
  guard AXUIElementCopyAttributeValue(element, name as CFString, &result) == .success else {
    return nil
  }
  return result
}

func label(_ item: AXUIElement) -> String {
  ["AXTitle", "AXDescription", "AXHelp", "AXValue"].compactMap {
    attribute(item, $0) as? String
  }.joined(separator: " ")
}

func controls(_ root: AXUIElement, until deadline: Date) -> [AXUIElement] {
  var pending = attribute(root, "AXWindows") as? [AXUIElement] ?? []
  var visited = Set<CFHashCode>()
  var result = [AXUIElement]()
  var next = 0
  // Menus can expose thousands of commands. The timeline and browser are in the window content.
  while Date() < deadline && next < pending.count && result.count < 3000 {
    let item = pending[next]
    next += 1
    guard visited.insert(CFHash(item)).inserted else { continue }
    if ["AXMenu", "AXMenuItem", "AXMenuBar"].contains(attribute(item, "AXRole") as? String ?? "") {
      continue
    }
    result.append(item)
    pending.append(contentsOf: attribute(item, "AXChildren") as? [AXUIElement] ?? [])
  }
  return result
}

func shortcut(_ pid: pid_t, _ key: CGKeyCode) {
  for down in [true, false] {
    let event = CGEvent(keyboardEventSource: nil, virtualKey: key, keyDown: down)
    event?.flags = [.maskCommand]
    event?.postToPid(pid)
  }
}

func pause(_ seconds: TimeInterval) {
  RunLoop.current.run(until: Date().addingTimeInterval(seconds))
}

func openProject(_ items: [AXUIElement], named project: String, pid: pid_t) -> Bool {
  // Final Cut can import into the browser without opening the project in the timeline.
  guard
    let item = items.first(where: {
      ["AXGroup", "AXRow", "AXCell", "AXImage"].contains(
        attribute($0, "AXRole") as? String ?? "")
        && label($0).contains(project)
    })
  else { return false }
  if AXUIElementPerformAction(item, "AXOpen" as CFString) == .success { return true }
  guard let position = attribute(item, "AXPosition"), let size = attribute(item, "AXSize"),
    CFGetTypeID(position) == AXValueGetTypeID(), CFGetTypeID(size) == AXValueGetTypeID()
  else { return false }
  var point = CGPoint.zero
  var bounds = CGSize.zero
  guard AXValueGetValue(unsafeDowncast(position, to: AXValue.self), .cgPoint, &point),
    AXValueGetValue(unsafeDowncast(size, to: AXValue.self), .cgSize, &bounds),
    bounds.width > 0 && bounds.height > 0
  else { return false }
  point.x += bounds.width / 2
  point.y += bounds.height / 2
  for click in 1...2 {
    for type: CGEventType in [.leftMouseDown, .leftMouseUp] {
      let event = CGEvent(
        mouseEventSource: nil, mouseType: type, mouseCursorPosition: point,
        mouseButton: .left)
      event?.setIntegerValueField(.mouseEventClickState, value: Int64(click))
      event?.postToPid(pid)
    }
  }
  return true
}

func analyze(_ app: NSRunningApplication, _ project: String, _ library: URL) -> String {
  let root = AXUIElementCreateApplication(app.processIdentifier)
  AXUIElementSetMessagingTimeout(root, 0.5)
  let deadline = Date().addingTimeInterval(35)
  var openedProject = false
  var openedInspector = false
  var enabled = false
  var reachedShot = false
  while !app.isTerminated && Date() < deadline {
    let items = controls(root, until: deadline)
    // Select the uniquely named timeline item by its accessibility identity.
    // A browser row or a same-named project in another window cannot select a shot.
    if items.contains(where: { attribute($0, "AXSubrole") as? String == "AXSystemDialog" }) {
      return "dialog"
    }
    let sample = project.replacingOccurrences(of: "Veetbot cut ", with: "Veetbot sample ")
    guard
      let target = items.first(where: {
        (attribute($0, "AXRole") as? String) == "AXLayoutItem" && label($0).contains(sample)
      })
    else {
      if !openedProject {
        openedProject = openProject(items, named: project, pid: app.processIdentifier)
      }
      pause(0.5)
      continue
    }
    reachedShot = true
    var ancestor = target
    var area: AXUIElement?
    for _ in 0..<8 {
      guard let parent = attribute(ancestor, "AXParent"),
        CFGetTypeID(parent) == AXUIElementGetTypeID()
      else { break }
      ancestor = unsafeDowncast(parent, to: AXUIElement.self)
      if attribute(ancestor, "AXRole") as? String == "AXLayoutArea" {
        area = ancestor
        break
      }
    }
    guard let area else { return "timeline" }
    let selected = attribute(area, "AXSelectedChildren") as? [AXUIElement] ?? []
    if selected.count != 1 || !CFEqual(selected[0], target) {
      guard
        AXUIElementSetAttributeValue(
          area, "AXSelectedChildren" as CFString,
          [target] as CFArray) == .success
      else { return "selection" }
      pause(0.3)
      continue
    }
    if let checkbox = items.first(where: {
      guard attribute($0, "AXRole") as? String == "AXCheckBox" else { return false }
      if label($0).localizedCaseInsensitiveContains("Stabilization") { return true }
      guard let title = attribute($0, "AXTitleUIElement"),
        CFGetTypeID(title) == AXUIElementGetTypeID()
      else { return false }
      return label(unsafeDowncast(title, to: AXUIElement.self))
        .localizedCaseInsensitiveContains("Stabilization")
    }) {
      if (attribute(checkbox, "AXValue") as? NSNumber)?.boolValue == true {
        enabled = true
        break
      }
      if AXUIElementPerformAction(checkbox, kAXPressAction as CFString) != .success {
        return "inspector"
      }
    } else if !openedInspector {
      shortcut(app.processIdentifier, 21)  // Command-4 opens the inspector.
      openedInspector = true
    } else if let video = items.first(where: {
      ["AXRadioButton", "AXButton"].contains(attribute($0, "AXRole") as? String ?? "")
        && label($0).localizedCaseInsensitiveContains("Video Inspector")
    }) {
      _ = AXUIElementPerformAction(video, kAXPressAction as CFString)
    }
    pause(0.5)
  }
  guard enabled else { return reachedShot ? "inspector" : "timeline" }
  // Positive analysis output is useful even when the UI has no per-clip completion receipt.
  // Require files in this new library before treating a quiet period as progress.
  var previous: [String: Date] = [:]
  var quietSince = Date()
  let finish = Date().addingTimeInterval(45)
  while !app.isTerminated && Date() < finish {
    var files: [String: Date] = [:]
    if let entries = FileManager.default.enumerator(
      at: library,
      includingPropertiesForKeys: [.isRegularFileKey, .contentModificationDateKey])
    {
      for case let url as URL in entries where url.pathComponents.contains("Analysis Files") {
        if let info = try? url.resourceValues(forKeys: [
          .isRegularFileKey, .contentModificationDateKey,
        ]),
          info.isRegularFile == true, let modified = info.contentModificationDate
        {
          files[url.path] = modified
        }
      }
    }
    if previous != files {
      previous = files
      quietSince = Date()
    }
    if !files.isEmpty && Date().timeIntervalSince(quietSince) >= 3 { return "complete" }
    pause(0.5)
  }
  return "analysis"
}

struct Owner: Codable {
  let pid: Int32
  let seconds: UInt64
  let micros: UInt64
}

func identity(_ pid: Int32) -> Owner? {
  var info = proc_bsdinfo()
  let size = Int32(MemoryLayout<proc_bsdinfo>.size)
  guard proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, size) == size else { return nil }
  return Owner(pid: pid, seconds: info.pbi_start_tvsec, micros: info.pbi_start_tvusec)
}

func waitForExit(_ app: NSRunningApplication, seconds: TimeInterval) -> Bool {
  let deadline = Date().addingTimeInterval(seconds)
  while !app.isTerminated && Date() < deadline { pause(0.1) }
  return app.isTerminated
}

func recover(_ record: URL) -> Bool {
  guard let data = try? Data(contentsOf: record),
    let owner = try? JSONDecoder().decode(Owner.self, from: data) else { return false }
  let current = identity(owner.pid)
  if let current {
    if current.seconds == owner.seconds && current.micros == owner.micros {
      guard let app = NSRunningApplication(processIdentifier: owner.pid),
        let bundle = app.bundleIdentifier else { return false }
      guard bundle == "com.apple.FinalCut" else { return false }
      _ = app.forceTerminate()
      if !waitForExit(app, seconds: 3) { return false }
    }
  } else if kill(owner.pid, 0) == 0 || errno != ESRCH { return false }
  do { try FileManager.default.removeItem(at: record); return true } catch { return false }
}

func runPrivate(_ python: String, _ url: URL, _ project: String, _ library: URL) -> String {
  let record = library.deletingLastPathComponent().appendingPathComponent("owner.json")
  let appURL = URL(fileURLWithPath: "/Applications/Final Cut Pro.app")
  guard let executable = Bundle(url: appURL)?.executableURL else { return "launch" }
  // A directly launched child has a known PID before it receives the scratch document.
  let child = Process()
  // The bootstrap cannot exec Final Cut until its PID and birth time are durable.
  // EOF closes the gate if the supervisor exits before recording ownership.
  let gate = Pipe()
  child.standardInput = gate
  child.executableURL = URL(fileURLWithPath: python)
  child.arguments = ["-I", "-c", """
    import os, sys
    if os.read(0, 1) == b'1':
        os.execv(sys.argv[1], [sys.argv[1], '-ApplePersistenceIgnoreState', 'YES'])
    """, executable.path]
  child.standardOutput = FileHandle.nullDevice
  child.standardError = FileHandle.nullDevice
  do { try child.run() } catch { return "launch" }
  let pid = child.processIdentifier
  defer { if child.isRunning { kill(pid, SIGKILL) } }
  guard let owner = identity(pid) else { return "launch" }
  do {
    try JSONEncoder().encode(owner).write(to: record, options: .atomic)
    try gate.fileHandleForWriting.write(contentsOf: Data([49]))
    try gate.fileHandleForWriting.close()
  } catch { return "launch" }
  let deadline = Date().addingTimeInterval(15)
  var running: NSRunningApplication?
  while child.isRunning && Date() < deadline {
    if let app = NSRunningApplication(processIdentifier: pid),
      app.bundleIdentifier == "com.apple.FinalCut" {
      running = app
      break
    }
    pause(0.2)
  }
  guard let app = running else { return "launch" }
  let target = NSAppleEventDescriptor(processIdentifier: pid)
  let event = NSAppleEventDescriptor(eventClass: AEEventClass(kCoreEventClass),
    eventID: AEEventID(kAEOpenDocuments), targetDescriptor: target,
    returnID: AEReturnID(kAutoGenerateReturnID), transactionID: AETransactionID(kAnyTransactionID))
  let files = NSAppleEventDescriptor.list()
  files.insert(NSAppleEventDescriptor(fileURL: url), at: 1)
  event.setParam(files, forKeyword: AEKeyword(keyDirectObject))
  var outcome = "document"
  // Check consent without displaying a system permission prompt.
  if AEDeterminePermissionToAutomateTarget(target.aeDesc, AEEventClass(kCoreEventClass),
    AEEventID(kAEOpenDocuments), false) == noErr {
    do {
      _ = try event.sendEvent(options: [.noReply, .neverInteract], timeout: 2)
      outcome = analyze(app, project, library)
    } catch { outcome = "document" }
  }
  _ = app.terminate()
  if waitForExit(app, seconds: 8) {
    try? FileManager.default.removeItem(at: record)
    return outcome
  }
  return recover(record) ? "close" : "cleanup"
}

let args = CommandLine.arguments
if args.count == 3 && args[1] == "--recover" {
  print(recover(URL(fileURLWithPath: args[2])) ? "closed" : "cleanup")
} else if args.count == 5 {
  guard AXIsProcessTrusted() else { print("accessibility"); exit(0) }
  print(runPrivate(args[1], URL(fileURLWithPath: args[2]), args[3], URL(fileURLWithPath: args[4])))
} else { exit(2) }
