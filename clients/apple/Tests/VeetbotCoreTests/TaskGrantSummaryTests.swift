import Foundation
import Testing

@testable import VeetbotCore

/// The line a tool row shows for a browser action a task permission allowed
/// without a card (ADR-0129 G7). It is the owner's only record of what was
/// done on their behalf, so it names the action and its target, and it never
/// repeats what was typed into a secret field.
@Suite @MainActor struct TaskGrantSummaryTests {
    private func summary(_ view: [String: JSONValue], kind authorization: String = "browser_task_grant") -> String? {
        var recorded: [String: JSONValue] = [
            "view": .string("browser.act.v1"), "described": .bool(true),
            "page_origin": .string("https://bank.example"), "page_path": .string("/sign-in"),
            "consequence": .string("routine"), "refused": .bool(false),
        ]
        recorded.merge(view) { _, new in new }
        let reducer = RunStateReducer()
        reducer.reduce(
            SSEFrame(
                id: 1, event: "tool.call.authorized",
                data: [
                    "call_id": .string("call-1"), "name": .string("browser.act"),
                    "authorization_kind": .string(authorization),
                    "authorization_view": .object(recorded),
                ]
            )
        )
        return reducer.tools.first?.taskGrantSummary
    }

    @Test(arguments: ["password", "one_time_code", "payment"])
    func whatWasTypedIntoASecretFieldIsNeverShown(field: String) {
        let line = summary([
            "kind": .string("type"), "element_role": .string("textbox"),
            "element_name": .string("Password"), "field": .string(field),
            "text": .string("hunter2-correct-horse"),
        ])

        #expect(line == "Type into textbox “Password” on bank.example/sign-in: hidden text")
        #expect(line?.contains("hunter2") == false)
    }

    /// The server redacts before recording; the marker itself is not shown as
    /// if the owner had typed it.
    @Test
    func textTheServerRedactedIsShownAsHidden() {
        let line = summary([
            "kind": .string("type"), "element_role": .string("textbox"),
            "element_name": .string("Notes"), "field": .string("text"), "text": .string("[REDACTED]"),
        ])

        #expect(line == "Type into textbox “Notes” on bank.example/sign-in: hidden text")
    }

    @Test
    func aTypeActionWithNoRecordedTextSaysItIsHiddenRatherThanEmpty() {
        let line = summary(["kind": .string("type"), "element_role": .string("textbox"), "field": .string("text")])

        #expect(line == "Type into textbox on bank.example/sign-in: hidden text")
    }

    @Test(arguments: [
        ("click", ["element_role": JSONValue.string("button"), "element_name": .string("Continue")],
         "Click button “Continue” on bank.example/sign-in"),
        ("select", ["element_role": .string("combobox"), "element_name": .string("Country"), "option": .string("Portugal")],
         "Choose “Portugal” in combobox “Country” on bank.example/sign-in"),
        ("check", ["element_role": .string("checkbox"), "element_name": .string("Remember me")],
         "Toggle checkbox “Remember me” on bank.example/sign-in"),
        ("press", ["key": .string("Enter")], "Press Enter on bank.example/sign-in"),
        ("press", [:], "Press a key on bank.example/sign-in"),
        ("scroll", [:], "Scroll bank.example/sign-in"),
        ("click", [:], "Click on bank.example/sign-in"),
        ("drag", ["element_role": .string("slider")], "Act on slider on bank.example/sign-in"),
    ] as [(String, [String: JSONValue], String)])
    func eachKindOfActionNamesWhatItDidAndWhere(kind: String, view: [String: JSONValue], line: String) {
        var recorded = view
        recorded["kind"] = .string(kind)

        #expect(summary(recorded) == line)
    }

    /// Only a described view of a call a task permission allowed has a line:
    /// an action the server could not describe is not summarized from guesses.
    @Test
    func anUndescribedOrDifferentlyAuthorizedCallHasNoSummary() {
        #expect(summary(["kind": .string("click"), "described": .bool(false)]) == nil)
        #expect(summary(["kind": .string("click"), "view": .string("browser.act.v2")]) == nil)
        #expect(summary(["element_role": .string("button")]) == nil, "a view without a kind is not a view")
        #expect(summary(["kind": .string("click")], kind: "approval") == nil)
    }
}
