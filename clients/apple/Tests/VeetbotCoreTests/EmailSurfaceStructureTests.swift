import Foundation
import Testing

@testable import VeetbotCore

/// The A2 Dock Email surface: the thread list reads like the reference rows,
/// the detail opens with a serif subject and Veetbot's gist behind a teal
/// rule, feedback lives in one Teach Veetbot card, and every control keeps
/// the identifier the journeys drive.
@Suite struct EmailSurfaceStructureTests {
    @Test func testCompactDraftWarningsSurviveHandledMailAndUncertainDraftsStayVisible() throws {
        let email = try source(at: "Veetbot/Views/EmailModeView.swift")
        let attention = try #require(email.range(of: "var compactAttention: String?")).upperBound
        let fallback = try #require(email.range(of: "default:", range: attention..<email.endIndex)).lowerBound
        let warnings = email[attention..<fallback]
        #expect(warnings.contains(#"case "awaiting_approval": return "Awaiting approval""#))
        #expect(warnings.contains(#"case "uncertain": return "Check send status""#))
        #expect(warnings.contains(#"case "failed": return "Draft needs attention""#))
        let predicate = try #require(email.range(of: "private func showsEditor")).upperBound
        let end = try #require(email.range(of: "@ViewBuilder", range: predicate..<email.endIndex)).lowerBound
        #expect(email[predicate..<end].contains(#"draft.status == "uncertain""#))
    }

    /// The Mac reader must use the space the split view gives it on large displays.
    @Test func testMacReaderHasNoFixedWidthCeiling() throws {
        let email = try source(at: "Veetbot/Views/EmailModeView.swift")
        let start = try #require(email.range(of: "private struct EmailThreadScreen")).lowerBound
        let end = try #require(email.range(of: ".accessibilityIdentifier(\"email.detail\")", range: start..<email.endIndex)).lowerBound
        let reader = String(email[start..<end])
        #expect(reader.contains(".frame(maxWidth: .infinity, alignment: .leading)"))
        #expect(reader.contains("#else\n                        .padding(.horizontal, actionsInNavigationBar ? 18 : 24)"))
        #expect(!reader.contains("#endif\n                        .frame(maxWidth: 680"))
    }

    @Test
    func testReferenceNavigationAndDirectActionsArePresent() throws {
        let email = try source(at: "Veetbot/Views/EmailModeView.swift")
        let people = try source(at: "Veetbot/Views/PeopleBrowserView.swift")
        let persona = try source(at: "Veetbot/Views/PersonaEditorView.swift")
        let subscriptions = try source(at: "Veetbot/Views/EmailSubscriptionsView.swift")
        #expect(email.contains("email.collection."))
        #expect(email.contains("email.feedback-topic-chip."))
        #expect(people.contains("people.collection."))
        #expect(persona.contains("persona.section."))
        #expect(subscriptions.contains("email.subscription.inline."))
    }

    /// The row names people rather than addresses, dates by recency, keeps its state to a short
    /// chip (the reason waits in the detail), and arrivals slide in from the top.
    @Test
    func testTheThreadRowNamesPeopleAndDatesByRecency() throws {
        let email = try source(at: "Veetbot/Views/EmailModeView.swift")
        let start = try #require(email.range(of: "private struct EmailThreadRow")).upperBound
        let end = email.range(of: "private struct ", range: start..<email.endIndex)?.lowerBound ?? email.endIndex
        let row = String(email[start..<end])
        #expect(row.contains("thread.correspondents"))
        #expect(!row.contains("thread.senders.joined"))
        #expect(row.contains("EmailRowDate.label("))
        #expect(email.contains("struct EmailStateChip"))
        #expect(email.contains(".move(edge: .top)"))
    }

    @Test
    func testAuxiliarySurfacesExposeTheReferenceReadingAndDisclosureControls() throws {
        let artifact = try source(at: "Veetbot/Views/ArtifactViewerView.swift")
        let signIn = try source(at: "Veetbot/Views/DeviceSignInSheet.swift")
        let call = try source(at: "Veetbot/Views/CallResultSheet.swift")
        #expect(artifact.contains("MarkdownContentView(text: preview.text)"))
        #expect(signIn.contains("device-sign-in.instructions"))
        #expect(call.contains("call.transcript"))
    }

    @Test
    func testTheThreadListUsesTheReferenceRowAndKeepsItsControls() throws {
        let source = try source(at: "Veetbot/Views/EmailModeView.swift")

        #expect(source.contains("struct EmailThreadRow"))
        #expect(source.contains("struct EmailHandledCircle"))
        #expect(source.contains("AppTheme.amberText"))
        #expect(source.contains(".accessibilityIdentifier(\"email.thread.\\(thread.id.uuidString)\")"))
        #expect(source.contains("accessibilityID: \"email.handled.\\(thread.id.uuidString)\""))
        #expect(source.contains(".accessibilityIdentifier(\"email.search\")"))
        #expect(source.contains(".accessibilityIdentifier(\"email.mail-view\")"))
        #expect(source.contains(".accessibilityIdentifier(\"email.accounts\")"))
        #expect(source.contains(".accessibilityIdentifier(\"email.mailbox-status\")"))
        #expect(source.contains(".accessibilityIdentifier(\"email.budget-details\")"))
        #expect(!source.contains("EmailSurface.accent"))
    }

    @Test
    func testTheThreadDetailOpensWithTheSerifSubjectAndVeetbotsGist() throws {
        let source = try source(at: "Veetbot/Views/EmailModeView.swift")

        #expect(source.contains(".veetType(.display)"))
        #expect(source.contains("struct EmailGistBlock"))
        #expect(source.contains("Text(\"Veetbot\")"))
        #expect(source.contains("Teach Veetbot"))
        #expect(source.contains(".accessibilityIdentifier(\"email.feedback\")"))
        #expect(source.contains(".accessibilityIdentifier(\"email.jump-to-reply\")"))
        #expect(source.contains(".accessibilityIdentifier(\"email.discuss\")"))
        #expect(source.contains(".accessibilityIdentifier(\"email.send\")"))
        #expect(source.contains(".accessibilityIdentifier(\"email.draft-body\")"))
        #expect(source.contains("PrimaryCapsuleButtonStyle"))
        #expect(!source.contains(".emailCard("))
        #expect(!source.contains("struct EmailAvatar"))
    }

    /// On a compact iPhone the pushed thread keeps its actions beside the back
    /// button in a paper navigation bar, so neither the button nor the bar
    /// covers the subject as the conversation scrolls beneath them.
    @Test
    func testThePushedThreadPutsItsActionsInAPaperNavigationBar() throws {
        let source = try source(at: "Veetbot/Views/EmailModeView.swift")

        #expect(source.contains("actionsInNavigationBar: !directSelection"))
        #expect(source.contains("ToolbarItemGroup(placement: .topBarTrailing)"))
        #expect(source.contains("accessibilityID: \"email.handled.detail\", iconOnly: true)"))
        #expect(source.contains(".toolbarBackground(AppTheme.paper, for: .navigationBar)"))
        #expect(source.contains("if !actionsInNavigationBar {"))
        #expect(source.contains(".accessibilityLabel(\"Thread actions\")"))
    }

    /// The reply composer: a decision the draft waits on reads as one amber
    /// card with its action beside it, the envelope and body share one well
    /// whose shapes never take a click, and the rarer actions sit in a menu.
    @Test
    func testTheReplyComposerPutsEachDecisionBesideItsAction() throws {
        let source = try source(at: "Veetbot/Views/EmailModeView.swift")

        #expect(source.contains("private func draftDecision<Action: View>("))
        #expect(source.contains("draftDecision(\"New mail arrived\""))
        #expect(source.contains("draftDecision(\"Waiting for your approval\""))
        #expect(source.contains("draftDecision(\n                \"Send status unknown\""))
        #expect(source.contains(".attentionCard()\n            .accessibilityIdentifier(\"email.draft-conflict\")"))
        #expect(source.contains("private func draftWell("))
        #expect(source.contains("envelopeRow(\"From\")"))
        #expect(!source.contains("Text(\"From: \\(accountDescription("))
        let editor = try #require(source.components(separatedBy: "private func draftWell(").last?.components(separatedBy: "private func draftActions(").first)
        #expect(!editor.contains("RoundedRectangle"))
        #expect(source.contains("sendUndoUntil"))
        #expect(!source.contains("Button(\"Save & close\")"))
        #expect(!source.contains("You can still take it back for"))
        #expect(source.contains(".menuIndicator(.hidden)"))
        for identifier in [
            "email.draft-to", "email.draft-envelope", "email.draft-history", "email.endorse-style",
            "email.action-error", "email.draft-conflict", "email.draft-options",
        ] {
            #expect(source.contains("\"\(identifier)\")"), "\(identifier)")
        }
        #expect(source.contains(".accessibilityIdentifier(\"email.draft-\\(title.lowercased())\")"))
    }

    /// A refinement runs for many seconds; the button that asked for it must say so until the
    /// new revision lands, or the press reads as having done nothing.
    @Test
    func testRefineDraftShowsProgressWhileVeetbotRewrites() throws {
        let source = try source(at: "Veetbot/Views/EmailModeView.swift")
        let start = try #require(source.range(of: "TextField(\"How should the reply change?\"")).lowerBound
        let end = try #require(source.range(of: "Label(\"Refine with Veetbot\"", range: start..<source.endIndex)).lowerBound
        let refine = String(source[start..<end])
        #expect(refine.contains("if model.isGeneratingDraft {"))
        #expect(refine.contains("Text(\"Refining…\")"))
        #expect(refine.contains("Text(model.draftPreparationMessage)"))
        #expect(refine.contains(".accessibilityIdentifier(\"email.refine-progress\")"))
        #expect(refine.contains(".accessibilityIdentifier(\"email.refine-draft\")"))
        #expect(refine.contains(".disabled(model.isGeneratingDraft)"))
    }

    /// Teach Veetbot comes and goes with the reply composer and the Mac panel's tabs, so what
    /// the owner has entered there is the thread's, kept by the model, never the card's state.
    @Test
    func testTeachVeetbotKeepsNoInputOfItsOwn() throws {
        let source = try source(at: "Veetbot/Views/EmailModeView.swift")
        let start = try #require(source.range(of: "struct EmailTeachCard: View")).upperBound
        let end = try #require(source.range(of: "private struct EmailGistBlock", range: start..<source.endIndex)).lowerBound
        let card = String(source[start..<end])
        #expect(!card.contains("@State"))
        #expect(card.contains("$model.feedbackDraft.explanation"))
        #expect(card.contains("model.feedbackDraft.isExpanded.toggle()"))
    }

    @Test
    func testTheSheetsAndTheCensusWearTheSameSystem() throws {
        let mode = try source(at: "Veetbot/Views/EmailModeView.swift")
        let census = try source(at: "Veetbot/Views/EmailSubscriptionsView.swift")

        #expect(mode.contains("struct EmailSheetHeader"))
        #expect(mode.contains(".accessibilityIdentifier(\"email.approve-send\")"))
        #expect(census.contains("AppTheme.tealText"))
        #expect(census.contains(".accessibilityIdentifier(\"email.unsubscribe.confirm\")"))
        #expect(!census.contains("EmailSurface.accent"))
    }

    /// The Mac window's sidebar button belongs to Chat's split view, mounted
    /// behind Email; Email's mailbox sidebar hides with it, and its controls
    /// then sit above the inbox beside the mode bar.
    @Test
    func testTheMailboxSidebarFollowsTheWindowsSidebarButton() throws {
        let root = try source(at: "Veetbot/Views/RootView.swift")
        let email = try source(at: "Veetbot/Views/EmailModeView.swift")

        #expect(root.contains("NavigationSplitView(columnVisibility: $sidebarVisibility)"))
        #expect(root.contains("mailboxSidebarVisible: mailboxSidebarVisible"))
        #expect(root.contains("case .email: !mailboxSidebarVisible"))
        #expect(email.contains("if showsMailboxSidebar { mailboxSidebar"))
        #expect(email.contains("if !showsMailboxSidebar { inboxHeader"))
    }

    /// The Mac Email chrome follows the clean reader (MagicPath cozy-evening-6871):
    /// the window toolbar carries the title and the appearance toggle instead of
    /// an Email heading, the sidebar has its own draggable hairline and leads with
    /// the mode switch and Search mail, and its rows sit under Mail and More.
    @Test
    func testTheMacEmailChromeFollowsTheCleanReaderDesign() throws {
        let root = try source(at: "Veetbot/Views/RootView.swift")
        let email = try source(at: "Veetbot/Views/EmailModeView.swift")

        #expect(root.contains("EmailToolbarTitle(model: coordinator.email)"))
        #expect(root.contains("EmailAppearanceButton()"))
        #expect(email.contains("identifier: \"email.sidebar.resize\""))
        #expect(email.contains("SidebarSectionLabel(title: \"Mail\")"))
        #expect(email.contains("SidebarSectionLabel(title: \"More\")"))
        #expect(email.contains("\"Search mail\""))
        let start = try #require(email.range(of: "private var macColumns: some View {")).upperBound
        let end = try #require(email.range(of: "private var macSplit: some View {")).lowerBound
        #expect(!email[start..<end].contains("emailHeading"), "The Mac columns carry no Email heading")
    }

    /// A narrow window squeezes the sidebar below its stored width; the divider
    /// then drags from the width on screen, not the hidden stored one, so the
    /// first point of a drag moves the edge instead of waiting for the pointer
    /// to pass the stored width.
    @Test
    func testTheSidebarDividerDragsFromTheWidthOnScreen() throws {
        let email = try source(at: "Veetbot/Views/EmailModeView.swift")

        #expect(email.contains("edge: .trailing, width: shownSidebar - 1, label: \"Sidebar width\""))
        #expect(email.contains("to: width, from: shownSidebar - 1, available: available, inbox: inbox)"))
        #expect(!email.contains("from: sidebar, available: available"), "The stored width is never the drag base")
    }

    /// Keep Important first and suspected spam distinct across the shared device navigation.
    @Test
    func testImportantIsFirstAndSpamIsSeparateOnEveryDevice() throws {
        let email = try source(at: "Veetbot/Views/EmailModeView.swift")
        let start = try #require(email.range(of: "private var mailCollectionRows:")).upperBound
        let end = try #require(email.range(of: "private var moreMailRows:")).lowerBound
        let rows = String(email[start..<end])
        let important = try #require(rows.range(of: "email.collection.important"))
        let inbox = try #require(rows.range(of: "ForEach(EmailCollection.allCases"))
        #expect(important.lowerBound < inbox.lowerBound)
        #expect(email.components(separatedBy: "mailCollectionRows").count >= 4)
        #expect(email.contains("email.collection.suspectedSpam"))
    }

    /// Every device pages 100 rows and fetches the next page near the end (ADR-0326):
    /// a five-row touch page left Important and Inbox at five conversations.
    @Test
    func testEveryDeviceScrollsTheMailListInHundredRowPages() throws {
        let model = try source(at: "Veetbot/ViewModels/EmailViewModel.swift")
        #expect(model.contains("private let pageSize = 100"))
        #expect(!model.contains("scrollsMailList"))
        let email = try source(at: "Veetbot/Views/EmailModeView.swift")
        #expect(!email.contains("scrollsMailList"))
        let start = try #require(email.range(of: "private var pagedList:")).upperBound
        let end = try #require(email.range(of: "private var scrollingList:")).lowerBound
        let touch = String(email[start..<end])
        // The fetch flips the task's identity; owned by the view task it would cancel itself.
        #expect(touch.contains(".task(id: model.canLoadMore) { if model.canLoadMore { Task { await model.loadMore() } } }"))
        #expect(touch.contains("email.list.loading-more"))
    }

    /// Every place the Email view offers or attempts a page asks the model whether it would
    /// fetch one (`canLoadMore`, the condition More mail itself checks), so none offers a page
    /// More mail would refuse: the touch button that retries a failed page, the touch list's
    /// automatic fetch, and the Mac's. The labels and the identifier are as they were.
    @Test
    func testEveryPlaceThatOffersAPageAsksTheModelWhetherItWouldFetchOne() throws {
        let model = try source(at: "Veetbot/ViewModels/EmailViewModel.swift")
        #expect(model.contains("public var canLoadMore: Bool {"))
        #expect(model.contains("guard acceptsRead(connection: connection, activation: foreground), canLoadMore,"),
                "More mail checks the same value it publishes")
        let email = try source(at: "Veetbot/Views/EmailModeView.swift")
        #expect(email.components(separatedBy: "model.loadMore()").count - 1 == 3, "Three places ask for a page")
        let touchStart = try #require(email.range(of: "private var pagedList:")).upperBound
        let macStart = try #require(email.range(of: "private var scrollingList:"))
        let macEnd = try #require(email.range(of: "#endif", range: macStart.upperBound..<email.endIndex)).lowerBound
        let touch = String(email[touchStart..<macStart.lowerBound])
        let mac = String(email[macStart.upperBound..<macEnd])
        // The retry button's own branch, from its condition to the branch that shows progress,
        // so the modifier is found on the button and not on the row beside it.
        let retryStart = try #require(touch.range(of: "if model.hasMore && model.pagingFailed {")).upperBound
        let retryEnd = try #require(touch.range(of: "} else if model.hasMore {", range: retryStart..<touch.endIndex))
        let retry = String(touch[retryStart..<retryEnd.lowerBound])
        let progress = String(touch[retryEnd.upperBound...])
        #expect(retry.contains("Button(model.listView == \"priority\" ? \"More important\" : \"More mail\") {"))
        #expect(retry.contains(".disabled(!model.canLoadMore)"), "The retry button is disabled when More mail would do nothing")
        #expect(touch.components(separatedBy: ".disabled(").count - 1 == 1, "The retry button holds the list's only disabled state")
        #expect(!progress.contains(".disabled("))
        #expect(touch.contains(".task(id: model.canLoadMore) { if model.canLoadMore { Task { await model.loadMore() } } }"))
        #expect(mac.contains(".onChange(of: nearListEnd && model.canLoadMore && !model.pagingFailed,"))
        #expect(mac.contains("if shouldLoad { Task { await model.loadMore() } }"))
        #expect(!email.contains("!model.isLoading && !model.isReadingList"), "No place works the condition out for itself")
    }

    private func source(at relativePath: String) throws -> String {
        let packageRoot = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        return try String(contentsOf: packageRoot.appendingPathComponent(relativePath), encoding: .utf8)
    }
}
