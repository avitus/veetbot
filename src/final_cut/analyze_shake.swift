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

let args = CommandLine.arguments
guard args.count == 4 else { exit(2) }
guard AXIsProcessTrusted() else {
  print("accessibility")
  exit(0)
}
let url = URL(fileURLWithPath: args[1])
let library = URL(fileURLWithPath: args[3])
let existing = Set(
  NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.FinalCut")
    .map(\.processIdentifier))
let config = NSWorkspace.OpenConfiguration()
config.createsNewApplicationInstance = true
config.activates = false
config.addsToRecentItems = false
config.promptsUserIfNeeded = false
config.arguments = ["-ApplePersistenceIgnoreState", "YES"]
let appURL = URL(fileURLWithPath: "/Applications/Final Cut Pro.app")
var launched: NSRunningApplication?
var finished = false
NSWorkspace.shared.open([url], withApplicationAt: appURL, configuration: config) { app, _ in
  DispatchQueue.main.async {
    launched = app
    finished = true
  }
}
let launchDeadline = Date().addingTimeInterval(15)
// The queue's deadline is independent. A late completion still owns the process it created.
while !finished { pause(0.1) }
guard let app = launched, !existing.contains(app.processIdentifier) else {
  print("launch")
  exit(0)
}
let outcome = Date() < launchDeadline ? analyze(app, args[2], library) : "launch"
_ = app.terminate()
let closeDeadline = Date().addingTimeInterval(8)
while !app.isTerminated && Date() < closeDeadline { pause(0.2) }
if !app.isTerminated {
  // Only this helper's new instance can reach here. Retain its scratch until it exits.
  while !app.isTerminated {
    _ = app.forceTerminate()
    pause(0.5)
  }
  print("close")
} else {
  print(outcome)
}
