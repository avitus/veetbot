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

func controls(_ roots: [AXUIElement], until deadline: Date) -> [AXUIElement] {
  var pending = roots
  var visited = Set<AXUIElement>()
  var result = [AXUIElement]()
  var next = 0
  // Menus can expose thousands of commands. The timeline and browser are in the window content.
  while Date() < deadline && next < pending.count && result.count < 3000 {
    let item = pending[next]
    next += 1
    guard visited.insert(item).inserted else { continue }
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

func ancestor(_ element: AXUIElement, role: String) -> AXUIElement? {
  var item = element
  for _ in 0..<32 {
    if attribute(item, "AXRole") as? String == role { return item }
    guard let parent = attribute(item, "AXParent"),
      CFGetTypeID(parent) == AXUIElementGetTypeID() else { return nil }
    item = unsafeDowncast(parent, to: AXUIElement.self)
  }
  return nil
}

func revealEvent(_ items: [AXUIElement], library: String, event: String) {
  // A newly opened library can start collapsed with no event selected.
  // Its name, event, project and sample all include this job's random ID.
  if let text = items.first(where: { label($0).contains(event) }),
    let row = ancestor(text, role: "AXRow"),
    let outline = ancestor(row, role: "AXOutline") {
    if attribute(row, "AXSelected") as? Bool != true {
      _ = AXUIElementSetAttributeValue(outline, "AXSelectedRows" as CFString, [row] as CFArray)
    }
  } else if let text = items.first(where: { label($0).contains(library) }),
    let row = ancestor(text, role: "AXRow"),
    attribute(row, "AXDisclosing") as? Bool != true {
    _ = AXUIElementSetAttributeValue(row, "AXDisclosing" as CFString, kCFBooleanTrue)
  }
}

func openProject(_ items: [AXUIElement], named project: String, pid: pid_t) -> Bool {
  // Final Cut can import into the browser without opening the project in the timeline.
  guard
    let item = items.first(where: {
      ["AXGroup", "AXRow", "AXCell", "AXImage"].contains(
        attribute($0, "AXRole") as? String ?? "")
        && label($0).contains(project) && ancestor($0, role: "AXScrollArea") != nil
    })
  else { return false }
  if AXUIElementPerformAction(item, "AXOpen" as CFString) == .success { return true }
  // Final Cut 13 exposes the browser project as a pressable filmstrip group.
  _ = AXUIElementPerformAction(item, kAXPressAction as CFString)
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
  // A PID-directed mouse event must also identify the receiving window.
  guard let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements],
      kCGNullWindowID) as? [[String: Any]] else { return false }
  for window in windows where window[kCGWindowOwnerPID as String] as? Int32 == pid {
    guard let number = window[kCGWindowNumber as String] as? Int,
      let dict = window[kCGWindowBounds as String] as? NSDictionary,
      let rect = CGRect(dictionaryRepresentation: dict), rect.contains(point),
      window[kCGWindowLayer as String] as? Int == 0 else { continue }
    let local = CGPoint(x: point.x - rect.minX, y: rect.maxY - point.y)
    for click in 1...2 {
      for type: NSEvent.EventType in [.leftMouseDown, .leftMouseUp] {
        let event = NSEvent.mouseEvent(with: type, location: local, modifierFlags: [],
          timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: number,
          context: nil, eventNumber: click, clickCount: click, pressure: 1)?.cgEvent
        event?.location = point
        event?.postToPid(pid)
      }
      pause(0.05)
    }
    return true
  }
  return false
}

func analyze(_ app: NSRunningApplication, _ project: String, _ library: URL) -> String {
  let root = AXUIElementCreateApplication(app.processIdentifier)
  AXUIElementSetMessagingTimeout(root, 0.5)
  let deadline = Date().addingTimeInterval(35)
  var nextProjectAttempt = Date.distantPast
  var openedInspector = false
  var enabled = false
  var reachedShot = false
  while !app.isTerminated && Date() < deadline {
    let items = controls(attribute(root, "AXWindows") as? [AXUIElement] ?? [], until: deadline)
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
      if Date() >= nextProjectAttempt {
        revealEvent(items, library: library.deletingPathExtension().lastPathComponent,
          event: project.replacingOccurrences(of: "Veetbot cut ", with: "Veetbot event "))
        if openProject(items, named: project, pid: app.processIdentifier) {
          nextProjectAttempt = Date().addingTimeInterval(3)
        }
      }
      pause(0.5)
      continue
    }
    reachedShot = true
    guard let area = ancestor(target, role: "AXLayoutArea") else { return "timeline" }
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
    guard let window = ancestor(target, role: "AXWindow") else { return "inspector" }
    let inspectorItems = controls([window], until: deadline)
    if let checkbox = inspectorItems.first(where: {
      guard attribute($0, "AXRole") as? String == "AXCheckBox" else { return false }
      // The adjacent Show/Hide disclosure also mentions Stabilization in AXHelp.
      let titleText = attribute($0, "AXTitle") as? String ?? ""
      if ["Show", "Hide"].contains(titleText) { return false }
      if [titleText, attribute($0, "AXDescription") as? String ?? ""].contains(where: {
        $0.localizedCaseInsensitiveContains("Stabilization")
      }) { return true }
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
    } else if let toggle = inspectorItems.first(where: {
      attribute($0, "AXRole") as? String == "AXCheckBox" &&
        label($0).localizedCaseInsensitiveContains("Inspector") &&
        ancestor($0, role: "AXToolbar") != nil
    }), (attribute(toggle, "AXValue") as? NSNumber)?.boolValue == false {
      _ = AXUIElementPerformAction(toggle, kAXPressAction as CFString)
      openedInspector = true
    } else if let video = inspectorItems.first(where: {
      ["AXRadioButton", "AXButton", "AXCheckBox"].contains(attribute($0, "AXRole") as? String ?? "")
        && label($0).localizedCaseInsensitiveContains("Video Inspector")
    }) {
      if (attribute(video, "AXValue") as? NSNumber)?.boolValue != true {
        _ = AXUIElementPerformAction(video, kAXPressAction as CFString)
      }
    } else if !openedInspector && !inspectorItems.contains(where: {
      label($0).localizedCaseInsensitiveContains("Inspector") && ancestor($0, role: "AXToolbar") != nil
    }) {
      shortcut(app.processIdentifier, 21)
      openedInspector = true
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

func runPrivate(_ python: String, _ project: String, _ library: URL) -> String {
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
  files.insert(NSAppleEventDescriptor(fileURL: library), at: 1)
  event.setParam(files, forKeyword: AEKeyword(keyDirectObject))
  var outcome = "document"
  // Send Open Documents to the recorded PID. Ask the OS to refuse the send if
  // consent is missing. A separate permission probe can race app registration.
  let noPrompt = NSAppleEventDescriptor.SendOptions(rawValue: UInt(kAEDoNotPromptForUserConsent))
  let openDeadline = Date().addingTimeInterval(12)
  while child.isRunning && Date() < openDeadline {
    do {
      _ = try event.sendEvent(options: [.noReply, .neverInteract, noPrompt], timeout: 2)
      outcome = analyze(app, project, library)
      break
    } catch let error as NSError {
      if [Int(errAEEventWouldRequireUserConsent), Int(errAEEventNotPermitted)].contains(error.code) {
        outcome = "automation"
        break
      }
      if error.code != Int(procNotFound) { break }
      pause(0.3)
    }
  }
  _ = app.terminate()
  if waitForExit(app, seconds: 8) {
    try? FileManager.default.removeItem(at: record)
    return outcome
  }
  // Recovery verifies that the recorded instance exited. Preserve the analysis
  // result so the worker can read the committed library or report the actual blocker.
  return recover(record) ? "recovered:" + outcome : "cleanup"
}

let args = CommandLine.arguments
if args.count == 3 && args[1] == "--recover" {
  print(recover(URL(fileURLWithPath: args[2])) ? "closed" : "cleanup")
} else if args.count == 4 {
  guard AXIsProcessTrusted() else { print("accessibility"); exit(0) }
  print(runPrivate(args[1], args[2], URL(fileURLWithPath: args[3])))
} else { exit(2) }
