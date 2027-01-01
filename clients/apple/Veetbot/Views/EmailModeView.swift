import SwiftUI

#if os(macOS)
    import AppKit
#else
    import UIKit
#endif

/// The text sizes of the A2 Email reference: 13 / 13 / 12 / 11.5 points on the
/// Mac and 16 / 15 / 13.5 / 12.5 on the iPhone, expressed as the nearest
/// Dynamic Type styles so the owner's text size still applies.
enum EmailType {
    #if os(macOS)
    static let sender: VeetType.Role = .ui
    static let subject: VeetType.Role = .ui
    static let gist: VeetType.Role = .meta
    static let note: VeetType.Role = .meta
    static let meta: VeetType.Role = .meta
    static let rowSpacing: CGFloat = 2
    static let handledHit: CGFloat = 28
    #else
    static let sender: VeetType.Role = .ui
    static let subject: VeetType.Role = .ui
    static let gist: VeetType.Role = .meta
    static let note: VeetType.Role = .meta
    static let meta: VeetType.Role = .meta
    static let rowSpacing: CGFloat = 3
    static let handledHit: CGFloat = 44
    #endif
    static let handledDiameter: CGFloat = 18
}

private extension EmailThreadView {
    /// The people line of a row or heading; a conversation with no sender still reads.
    var correspondentsOrUnknown: String { correspondents.isEmpty ? "Unknown sender" : correspondents }
    var needsOwnerReply: Bool { needsReply && !isHandled && !isArchived && !isInSpam }

    static let replyAttention = "Needs you"

    /// Surface delivery and approval problems even when the row omits routine draft states.
    var compactAttention: String? {
        switch draft?.status {
        case "failed": return "Draft needs attention"
        case "uncertain": return "Check send status"
        case "awaiting_approval": return "Awaiting approval"
        default:
            return needsOwnerReply ? Self.replyAttention : nil
        }
    }
}

#if os(macOS)
/// The inbox width the owner chose by dragging the Mac Email divider, kept on
/// this Mac and never sent to the server. Before any drag, and for an
/// unreadable value, the split view lays the inbox out as it always has.
struct EmailInboxWidthStore {
    static let key = "veetbot.email.inboxWidth"
    static let bounds: ClosedRange<CGFloat> = 260...480
    /// The design's starting width (MagicPath cozy-evening-6871).
    static let idealWidth: CGFloat = 300
    /// This launch's store: the owner's defaults, or a UI journey's own suite.
    static let app: EmailInboxWidthStore = {
        #if DEBUG && !SWIFT_PACKAGE
        if let store = ConversationNavigationUITestFixture.makeEmailInboxWidthIfRequested() { return store }
        #endif
        return EmailInboxWidthStore()
    }()
    var defaults: UserDefaults = .standard
    /// The event AppKit is handling, which tells the owner's drag from a layout pass.
    var currentEvent: () -> NSEvent? = { NSApp?.currentEvent }

    /// The remembered width, held within the column's bounds.
    var width: CGFloat? {
        guard let stored = defaults.object(forKey: Self.key) as? Double, stored.isFinite, stored > 0 else {
            return nil
        }
        return Self.clamped(CGFloat(stored))
    }

    func remember(_ width: CGFloat) {
        guard width.isFinite, width > 0 else { return }
        defaults.set(Double(Self.clamped(width)), forKey: Self.key)
    }

    private static func clamped(_ width: CGFloat) -> CGFloat {
        min(max(width, bounds.lowerBound), bounds.upperBound)
    }
}

/// The mailbox sidebar width the owner chose by dragging its edge, kept on
/// this Mac like the inbox width and never sent to the server. Before any
/// drag it is the design's 320 points (MagicPath cozy-evening-6871).
struct EmailSidebarWidthStore {
    static let key = "veetbot.email.sidebarWidth"
    static let bounds: ClosedRange<CGFloat> = ModeSidebarLayout.bounds
    static var defaultWidth: CGFloat { A2Metrics.sidebarWidth }
    /// This launch's store: the owner's defaults, or a UI journey's own suite.
    static let app: EmailSidebarWidthStore = {
        #if DEBUG && !SWIFT_PACKAGE
        if let store = ConversationNavigationUITestFixture.makeEmailSidebarWidthIfRequested() { return store }
        #endif
        return EmailSidebarWidthStore()
    }()
    var defaults: UserDefaults = .standard

    /// The remembered width, held within the column's bounds.
    var width: CGFloat {
        guard let stored = defaults.object(forKey: Self.key) as? Double, stored.isFinite, stored > 0 else {
            return Self.defaultWidth
        }
        return Self.clamped(CGFloat(stored))
    }

    func remember(_ width: CGFloat) {
        guard width.isFinite, width > 0 else { return }
        defaults.set(Double(Self.clamped(width)), forKey: Self.key)
    }

    /// A double-click on the divider returns the sidebar to the design width.
    func forget() {
        defaults.removeObject(forKey: Self.key)
    }

    static func clamped(_ width: CGFloat) -> CGFloat {
        min(max(width, bounds.lowerBound), bounds.upperBound)
    }
}

/// How the Mac Email columns share a window: the sidebar, the inbox and the
/// right panel take the widths the owner gave them, and the reader the rest.
enum EmailColumnLayout {
    /// A drag stops before the reader would fall below this (the design's
    /// `READER_MIN`).
    static let readerMinimum: CGFloat = 420
    /// A window too narrow for every column squeezes the reader to this
    /// before it squeezes the sidebar.
    static let readerSqueezeMinimum: CGFloat = 250

    /// Where a drag of the sidebar's edge to `width` leaves it, `available`
    /// being the room for the sidebar, the inbox and the reader. Narrowing is
    /// always allowed; widening stops where the reader keeps its minimum, and
    /// never pulls the column in from where it already is.
    static func sidebarDrag(to width: CGFloat, from current: CGFloat, available: CGFloat, inbox: CGFloat) -> CGFloat {
        let room = available - inbox - readerMinimum
        return EmailSidebarWidthStore.clamped(min(width, max(current, room)))
    }

    /// The sidebar's and the inbox's hairlines.
    static let hairlines: CGFloat = 2

    /// The width the sidebar shows at: the owner's, unless the window cannot
    /// hold it beside the narrowest inbox and a squeezed reader.
    static func sidebarShown(stored: CGFloat, available: CGFloat) -> CGFloat {
        let room = available - EmailInboxWidthStore.bounds.lowerBound - readerSqueezeMinimum - hairlines
        return EmailSidebarWidthStore.clamped(min(stored, room))
    }
}

/// Sits inside the inbox column of the Mac Email split. `HSplitView` neither
/// saves its divider nor honours an ideal width, so this view moves the divider
/// to the remembered width once the split first lays out, and remembers the
/// width the owner drags it to.
private struct EmailInboxWidthAutosave: NSViewRepresentable {
    let store: EmailInboxWidthStore

    func makeNSView(context: Context) -> EmailInboxWidthAutosaveView {
        let view = EmailInboxWidthAutosaveView()
        view.store = store
        return view
    }

    func updateNSView(_ view: EmailInboxWidthAutosaveView, context: Context) {
        view.store = store
    }
}

private final class EmailInboxWidthAutosaveView: NSView {
    var store = EmailInboxWidthStore()
    private weak var split: NSSplitView?
    private var restoreScheduled = false
    private var restored = false
    private var restoring = false

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        let enclosing = sequence(first: self as NSView, next: \.superview)
            .lazy.compactMap { $0 as? NSSplitView }.first
        guard enclosing !== split else { return }
        let center = NotificationCenter.default
        if let split { center.removeObserver(self, name: NSSplitView.didResizeSubviewsNotification, object: split) }
        split = enclosing
        guard let enclosing else { return }
        center.addObserver(self, selector: #selector(splitResizedSubviews),
                           name: NSSplitView.didResizeSubviewsNotification, object: enclosing)
        scheduleRestore()
    }

    override func setFrameSize(_ newSize: NSSize) {
        super.setFrameSize(newSize)
        scheduleRestore()
    }

    /// AppKit reports every divider move, including the ones a layout pass
    /// makes to keep the reading column at its minimum in a narrow window.
    /// Only a pointer drag in this window, outside a live resize of the window
    /// itself, is the owner choosing a width; a squeezed column leaves the
    /// choice alone. The split view is in live resize during its own divider
    /// drag, so only the window's state tells the two drags apart.
    @objc private func splitResizedSubviews() {
        guard restored, !restoring, let split, let column = inboxColumn,
              let event = store.currentEvent(), event.type == .leftMouseDragged,
              let window = split.window, event.windowNumber == window.windowNumber, !window.inLiveResize
        else { return }
        store.remember(column.frame.width)
    }

    /// The split subview that holds the inbox.
    private var inboxColumn: NSView? {
        split?.subviews.first { isDescendant(of: $0) }
    }

    /// Restores after the layout pass in progress, never from inside it.
    private func scheduleRestore() {
        guard !restored, !restoreScheduled, split != nil else { return }
        restoreScheduled = true
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            restoreScheduled = false
            restoreOnceLaidOut()
        }
    }

    private func restoreOnceLaidOut() {
        guard !restored, let split, split.bounds.width > 0, let column = inboxColumn,
              let index = split.subviews.firstIndex(of: column), index < split.subviews.count - 1
        else { return }
        restored = true
        // Before any drag the inbox opens at the design's width.
        let width = store.width ?? EmailInboxWidthStore.idealWidth
        // Restoring is not a choice: a window too narrow for the remembered
        // width holds the column below it, and the remembered width stays.
        restoring = true
        split.setPosition(column.frame.minX + width, ofDividerAt: index)
        restoring = false
    }
}
#endif

public struct EmailModeView: View {
    @ObservedObject var model: EmailViewModel
    var viewportHeight: CGFloat? = nil
    /// False once the Mac window's sidebar button hides the sidebar.
    var mailboxSidebarVisible = true
    #if os(macOS)
    @State private var nearListEnd = false
    var inboxWidth = EmailInboxWidthStore.app
    var sidebarStore = EmailSidebarWidthStore.app
    #endif
    let discussInChat: () async -> Void
    var openChat: () -> Void = {}
    /// Switch modes from the mailbox sidebar or compact Email title.
    var openMode: (ClientMode) -> Void = { _ in }
    var newChat: () -> Void = {}
    var openMemory: () -> Void = {}
    var openPeople: () -> Void = {}
    var openSchedules: () -> Void = {}
    var openPersona: () -> Void = {}
    var openSettings: () -> Void = {}
    var chatAttention: [SidebarAttention.Row] = []
    var openAttention: (UUID) -> Void = { _ in }
    /// The Mac right panel and the run stream its Activity tab replays (ADR-0237).
    var inspector: InspectorModel? = nil
    var runFrames: ((UUID) -> AsyncThrowingStream<SSEFrame, Error>)? = nil
    @EnvironmentObject private var appearance: AppearancePreferences
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.activeClientMode) private var activeMode
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var showingLearning = false
    @State private var showingSubscriptions = false
    @State private var showingBudgetDetails = false
    @State private var showingOtherMailViews = false
    @State private var showingMailboxes = false
    @State private var openingSubscriptions = false
    @State private var showingSearch = false
    @FocusState private var searchFocused: Bool
    @State private var navigationPath: [UUID] = []
    #if os(macOS)
    /// The sidebar's live width while its edge is dragged; nil reads the store.
    @State private var draggedSidebarWidth: CGFloat?
    /// The width the four columns share, measured without affecting their layout.
    @State private var columnsWidth: CGFloat = 0
    #endif
    #if os(iOS)
        @Environment(\.horizontalSizeClass) private var sizeClass
    #endif

    private var directSelection: Bool {
        #if os(macOS)
            true
        #else
            sizeClass == .regular
        #endif
    }

    /// Without the mailbox sidebar, its search, accounts and collections sit above the inbox.
    private var showsMailboxSidebar: Bool { directSelection && mailboxSidebarVisible }

    /// Preserves platform navigation and presents learning and exact-send review above the inbox.
    public var body: some View {
        Group {
            if directSelection {
                #if os(macOS)
                macColumns
                #else
                TabletSidebarSplit(mode: .email) {
                    if showsMailboxSidebar { mailboxSidebar }
                } detail: {
                    VStack(spacing: 0) {
                        emailHeading
                        GeometryReader { geometry in
                            if geometry.size.width >= 660 {
                                HStack(spacing: 0) {
                                    inbox.frame(width: 300)
                                    HairlineDivider().frame(width: 1)
                                    detail.frame(maxWidth: .infinity)
                                }
                            } else if model.selectedThreadID != nil {
                                VStack(spacing: 0) {
                                    Button { model.clearSelection() } label: {
                                        Label("Inbox", systemImage: "chevron.left")
                                            .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
                                    }
                                    .padding(.horizontal, 16)
                                    .accessibilityIdentifier("email.back-to-inbox")
                                    detail
                                }
                            } else {
                                inbox
                            }
                        }
                    }
                }
                #endif
            } else {
                NavigationStack(path: $navigationPath) {
                    inbox.navigationDestination(for: UUID.self) { id in
                        detail.task { if model.selectedThreadID != id { await model.openThread(id) } }
                    }
                }
            }
        }
        .tint(AppTheme.teal)
        .sheet(isPresented: Binding(get: { model.review != nil }, set: { if !$0 { model.closeReview() } })) {
            EmailSendReview(model: model)
        }
        .sheet(isPresented: $showingLearning) { EmailLearningScreen(model: model) }
        .sheet(isPresented: $showingSubscriptions) {
            EmailSubscriptionsScreen(model: model.subscriptions, accounts: model.accounts)
        }
        // A server that stops advertising support must not leave the surface open.
        .onChange(of: model.unsubscribeAvailable) { _, available in
            if !available { showingSubscriptions = false }
        }
        .onAppear {
            if let id = model.selectedThreadID, navigationPath.last != id { navigationPath = [id] }
        }
        .onChange(of: model.selectedThreadID) { _, id in
            if let id, navigationPath.last != id { navigationPath = [id] } else if id == nil { navigationPath = [] }
            inspector?.threadChanged()
        }
        .onChange(of: navigationPath) { _, path in
            if path.isEmpty, !directSelection, model.selectedThreadID != nil { model.clearSelection() }
        }
    }

    /// On a compact iPhone the thread is pushed, so its actions join the back
    /// button in the navigation bar, as the A2 iPhone reference draws it.
    private var detail: some View {
        EmailThreadScreen(
            model: model, subscriptions: model.subscriptions, discussInChat: discussInChat,
            actionsInNavigationBar: !directSelection
        )
        .id(model.selectedThreadID)
    }

    #if os(macOS)
    /// The thread's right panel beside the inbox and reading columns, when the
    /// root provides one (ADR-0237).
    @ViewBuilder
    private func withPanel<Content: View>(_ content: Content) -> some View {
        if let inspector {
            content.macInspector(inspector, mode: .email) {
                EmailInspectorPanel(model: model, inspector: inspector, runFrames: runFrames)
            }
        } else {
            content
        }
    }

    /// The four Mac columns of the clean reader (MagicPath cozy-evening-6871):
    /// the sidebar, the inbox and the right panel each keep the width the
    /// owner drags them to, and the reader takes the rest. The window's
    /// toolbar carries the title (RootView), so no heading sits above them.
    private var macColumns: some View {
        let panel = inspector.map { $0.isOpen(.email) ? $0.width(.email) + 1 : 0 } ?? 0
        let available = columnsWidth > 0 ? columnsWidth - panel : .infinity
        let inbox = inboxWidth.width ?? EmailInboxWidthStore.idealWidth
        let sidebar = draggedSidebarWidth ?? sidebarStore.width
        let shownSidebar = showsMailboxSidebar ? EmailColumnLayout.sidebarShown(stored: sidebar, available: available) + 1 : 0
        return HStack(spacing: 0) {
            if showsMailboxSidebar {
                mailboxSidebar
                    .frame(width: shownSidebar - 1)
                    .frame(maxHeight: .infinity)
                // The drag starts from the width on screen: a narrow window may
                // squeeze the sidebar below the width the owner stored.
                MacColumnDivider(
                    edge: .trailing, width: shownSidebar - 1, label: "Sidebar width", identifier: "email.sidebar.resize",
                    resize: { width, remember in
                        let next = EmailColumnLayout.sidebarDrag(
                            to: width, from: shownSidebar - 1, available: available, inbox: inbox)
                        if remember {
                            sidebarStore.remember(next)
                            draggedSidebarWidth = nil
                        } else {
                            draggedSidebarWidth = next
                        }
                    },
                    reset: {
                        sidebarStore.forget()
                        draggedSidebarWidth = nil
                    }
                )
                // The hairline's grab area reaches into both neighbours; the
                // inbox split view starts where the hairline ends, and a later
                // sibling is hit-tested first, so without this the half of the
                // grab area over the inbox, and the boundary point itself on a
                // 1x display, belong to the inbox list instead of the hairline.
                .zIndex(1)
            }
            // The toolbar's hairline (the design's scrolled toolbar) also keeps the
            // inbox and the thread from scrolling up beneath the window toolbar.
            withPanel(VStack(spacing: 0) {
                HairlineDivider()
                macSplit
            })
        }
        .onGeometryChange(for: CGFloat.self) { $0.size.width } action: { columnsWidth = $0 }
        // The panel's edge stops where the reader would fall below its minimum.
        .onChange(of: columnsWidth - shownSidebar - inbox - EmailColumnLayout.readerMinimum - 1, initial: true) {
            _, limit in inspector?.setWidthLimit(columnsWidth > 0 ? limit : nil, for: .email)
        }
    }

    /// Uses a native divider while the shared root owns the Mac window toolbar.
    private var macSplit: some View {
        HSplitView {
            inbox
                .frame(minWidth: EmailInboxWidthStore.bounds.lowerBound, idealWidth: EmailInboxWidthStore.idealWidth,
                       maxWidth: EmailInboxWidthStore.bounds.upperBound)
                .frame(maxHeight: .infinity)
                .background(EmailInboxWidthAutosave(store: inboxWidth))
            detail
                .frame(minWidth: EmailColumnLayout.readerSqueezeMinimum, maxWidth: .infinity)
                .frame(maxHeight: .infinity)
                .layoutPriority(1)
        }
    }
    #endif

    private var visibleAccounts: [EmailAccountView] {
        model.accounts.filter { model.selectedAccountID == nil || $0.id == model.selectedAccountID }
    }

    /// Groups triage controls above independently actionable rows and per-account freshness below them.
    private var inbox: some View {
        VStack(spacing: 0) {
            #if os(iOS)
            if !directSelection { compactEmailBar }
            #endif
            if !showsMailboxSidebar { inboxHeader.fixedSize(horizontal: false, vertical: true) }
            HairlineDivider()
            inboxList
                .frame(minHeight: 0, maxHeight: .infinity)
            if !visibleAccounts.isEmpty && (directSelection || mailboxNeedsAttention || model.isRefreshing) {
                HairlineDivider()
                mailboxDetails
            }
        }
        .background(AppTheme.paper)
        .navigationTitle("Email")
        #if os(iOS)
        .navigationBarTitleDisplayMode(.inline)
        .toolbar(directSelection ? .automatic : .hidden, for: .navigationBar)
        .sheet(isPresented: $showingMailboxes, onDismiss: {
            // Present the census only after Mailboxes has finished dismissing.
            if openingSubscriptions {
                openingSubscriptions = false
                showingSubscriptions = model.unsubscribeAvailable
            }
        }) {
            NavigationStack {
                ScrollView {
                    VStack(alignment: .leading, spacing: 16) {
                        accountsPicker
                        mailViewControl
                        moreMailRows
                        if !visibleAccounts.isEmpty { mailboxDetails }
                        if model.unsubscribeAvailable {
                            Button("Subscriptions", systemImage: "tray.full") {
                                openingSubscriptions = true
                                showingMailboxes = false
                            }
                            .accessibilityIdentifier("email.subscriptions.open")
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(20)
                }
                .background(AppTheme.paper)
                .navigationTitle("Mailboxes")
                .navigationBarTitleDisplayMode(.inline)
                .toolbar {
                    Button("Done") { showingMailboxes = false }
                }
            }
            .presentationDetents([.medium, .large])
        }
        .toolbar {
            // Remove inactive items themselves so the other mode inherits no empty toolbar slots.
            ToolbarItemGroup {
                if directSelection && activeMode == .email {
                    // An account that advertises no unsubscribe support offers no
                    // entry, and nothing else is offered in its place.
                    if model.unsubscribeAvailable {
                        Button {
                            showingSubscriptions = true
                        } label: {
                            Image(systemName: "tray.full")
                        }
                        .accessibilityLabel("Subscriptions").help("Subscriptions")
                        .accessibilityIdentifier("email.subscriptions.open")
                    }
                    Button {
                        showingLearning = true
                    } label: {
                        Image(systemName: "slider.horizontal.3")
                    }
                    .accessibilityLabel("Email learning").help("Email learning")
                    .accessibilityIdentifier("email.learning")
                    EmailRefreshButton(model: model)
                }
            }
        }
        #endif
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("email.inbox")
    }

    private var mailboxDetails: some View {
        DisclosureGroup {
            VStack(alignment: .leading, spacing: 12) {
                Text("Check a conversation to archive it in Gmail.")
                    .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                if visibleAccounts.contains(where: { $0.archiveSupported != true }) {
                    Text("Gmail archiving is unavailable for accounts without archive support. Email browsing remains available.")
                        .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                }
                ForEach(visibleAccounts) { account in
                    VStack(alignment: .leading, spacing: 4) {
                        Text(account.label).veetType(.ui, weight: .semibold)
                        if let update = account.updateMessage {
                            Text(update).foregroundColor(account.hasRefreshFailure ? AppTheme.amberText : AppTheme.inkSoft)
                        } else if let date = account.lastSyncedAt {
                            HStack(spacing: 4) {
                                Text("Last updated")
                                Text(date, style: .relative)
                            }
                            .foregroundColor(AppTheme.inkSoft)
                        } else {
                            Text("Not yet synchronized.").foregroundColor(AppTheme.inkSoft)
                        }
                        if let coverage = account.coverageMessage() {
                            Text(coverage).foregroundColor(AppTheme.inkSoft)
                        }
                    }.veetType(.meta)
                }
            }.padding(.top, 10).frame(maxWidth: .infinity, alignment: .leading)
        } label: {
            Label(
                mailboxStatus,
                systemImage: mailboxNeedsAttention ? "exclamationmark.circle" : "arrow.triangle.2.circlepath"
            )
            .veetType(.meta).foregroundColor(mailboxNeedsAttention ? AppTheme.amberText : AppTheme.inkSoft)
        }
        .padding(.horizontal, 12).padding(.vertical, 10)
        .accessibilityIdentifier("email.mailbox-status")
    }

    @ViewBuilder private var inboxList: some View {
        #if os(macOS)
        scrollingList
        #else
        pagedList
        #endif
    }

    /// Touch keeps the List rows and fetches the next page as its end scrolls into view;
    /// a failed page offers the press that retries it (ADR-0326).
    private var pagedList: some View {
        List {
            inboxNotices
            ForEach(model.items) { thread in
                inboxRow(thread)
                    .modifier(EmailRowChrome(selected: thread.id == model.selectedThreadID, compact: !directSelection))
            }
            if model.hasMore && model.pagingFailed {
                Button(model.listView == "priority" ? "More important" : "More mail") {
                    Task { await model.loadMore() }
                }
                .buttonStyle(QuietCapsuleButtonStyle())
                // Disabled whenever More mail would do nothing: a read is out, or a refusal waits.
                .disabled(!model.canLoadMore).padding(.vertical, 8)
                .emailHideSeparator()
            } else if model.hasMore {
                ProgressView()
                    .frame(maxWidth: .infinity).padding(.vertical, 8)
                    // Re-runs whenever More mail becomes able to ask, so a skipped fetch is not
                    // lost. The fetch runs in its own task: it flips this identity itself, and a
                    // fetch owned by the view task would be cancelled by its own start and never
                    // apply its page.
                    .task(id: model.canLoadMore) { if model.canLoadMore { Task { await model.loadMore() } } }
                    .accessibilityIdentifier("email.list.loading-more")
                    .emailHideSeparator()
            }
        }
        .animation(reduceMotion ? nil : .spring(duration: 0.45, bounce: 0.15), value: model.items.map(\.id))
        .listStyle(.plain)
        .scrollContentBackground(.hidden)
    }

    #if os(macOS)
    private var scrollingList: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(spacing: 0) {
                    inboxNotices
                    ForEach(model.items) { thread in
                        inboxRow(thread)
                            .padding(.horizontal, 10).padding(.vertical, 8)
                            .background(RoundedRectangle(cornerRadius: 10)
                                .fill(thread.id == model.selectedThreadID ? AppTheme.selected : .clear))
                            .padding(.horizontal, 6)
                            .id(thread.id)
                    }
                }
                .scrollTargetLayout()
            }
            .onScrollTargetVisibilityChange(idType: UUID.self, threshold: 0.01) { visible in
                model.scrollAnchor = visible.first
            }
            .onScrollGeometryChange(for: Bool.self) { geometry in
                geometry.visibleRect.maxY + 180 >= geometry.contentSize.height
            } action: { _, nearEnd in nearListEnd = nearEnd }
            .onChange(of: nearListEnd && model.canLoadMore && !model.pagingFailed,
                      initial: true) { _, shouldLoad in
                if shouldLoad { Task { await model.loadMore() } }
            }
            .onReceive(model.restoreScrollAnchor) { id in
                // Apply the new row order before positioning the conversation back at the top.
                DispatchQueue.main.async { proxy.scrollTo(id, anchor: .top) }
            }
        }
    }
    #endif

    @ViewBuilder private var inboxNotices: some View {
        if model.unavailable {
            EmailEmptyState(
                symbol: "envelope.badge", title: "Email isn’t available",
                message: "This server does not support Email mode yet."
            )
            .emailHideSeparator()
        } else if let error = model.errorMessage {
            VStack(alignment: .leading, spacing: 12) {
                Label("Mail couldn’t be updated", systemImage: "exclamationmark.circle").veetType(.ui, weight: .semibold)
                Text(error).veetType(.ui).foregroundColor(AppTheme.inkSoft)
                Button("Try again") {
                    Task {
                        await model.reload(preserveOrder: true)
                        await model.refresh()
                    }
                }
                .buttonStyle(SecondaryCapsuleButtonStyle())
            }.padding(.vertical, 16).emailHideSeparator()
        }
        if !showsMailboxSidebar, let pause = model.budgetPauseMessage {
            budgetPause(pause)
                .listRowInsets(EdgeInsets(top: 6, leading: 12, bottom: 6, trailing: 12))
                .emailHideSeparator()
        }
        if model.isLoading && model.items.isEmpty {
            ProgressView("Finding your mail…").padding(.vertical, 32)
                .frame(maxWidth: .infinity).emailHideSeparator()
        } else if model.items.isEmpty && !model.unavailable && model.errorMessage == nil && model.budgetPauseMessage == nil {
            emptyInbox.emailHideSeparator()
        }
    }

    /// Build the shared selectable row used by the Important and other mailbox lists.
    private func inboxRow(_ thread: EmailThreadView) -> some View {
        HStack(alignment: .top, spacing: directSelection ? 10 : 0) {
            EmailHandledCircle(model: model, thread: thread, accessibilityID: "email.handled.\(thread.id.uuidString)")
            VStack(alignment: .leading, spacing: EmailType.rowSpacing) {
                threadRow(thread)
                    .accessibilityIdentifier("email.thread.\(thread.id.uuidString)")
                // Beside the row's button, not inside its label: AppKit folds a
                // button's label into one element, and the journeys read this text.
                EmailArchiveStatus(model: model, thread: thread)
            }
        }
        .buttonStyle(.plain)
        .modifier(EmailArrivalWash(model: model, threadID: thread.id))
        // An arrival slides down into its place; a row that leaves fades.
        .transition(reduceMotion ? .opacity : .asymmetric(
            insertion: .move(edge: .top).combined(with: .opacity), removal: .opacity))
    }

    #if os(iOS)
    /// Search replaces the compact toolbar so filtering never pushes the list down.
    private var compactEmailBar: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 2) {
                if showingSearch || !model.searchText.isEmpty {
                    searchField
                        .onAppear { if showingSearch { searchFocused = true } }
                    Button("Cancel") {
                        searchFocused = false
                        showingSearch = false
                        if !model.searchText.isEmpty { model.setSearchText("") }
                    }
                    .veetType(.dense).foregroundColor(AppTheme.tealText)
                    .frame(minHeight: 44).padding(.horizontal, 8)
                    .accessibilityIdentifier("email.search.toggle")
                } else {
                    Menu {
                        ForEach(ClientMode.allCases) { mode in
                            Button(mode.title, systemImage: mode == .email ? "checkmark" : mode.symbol) {
                                openMode(mode)
                            }
                            .accessibilityIdentifier("mode.\(mode.rawValue)")
                        }
                    } label: {
                        HStack(spacing: 6) {
                            Text("Email").veetType(.display).lineLimit(1).minimumScaleFactor(0.75)
                            Image(systemName: "chevron.down").veetIcon(.small, weight: .medium)
                        }
                        .frame(minHeight: 44).contentShape(Rectangle())
                    }
                    .menuOrder(.fixed).menuIndicator(.hidden)
                    .accessibilityLabel("Email, switch mode")
                    .accessibilityIdentifier("email.mode-menu")
                    Spacer(minLength: 0)
                    Button { showingSearch = true } label: {
                        Image(systemName: "magnifyingglass").veetIcon(.regular)
                            .frame(width: 44, height: 44).contentShape(Rectangle())
                    }
                    .accessibilityLabel("Search mail")
                    .accessibilityIdentifier("email.search.toggle")
                    Button { showingMailboxes = true } label: {
                        Image(systemName: "slider.horizontal.3").veetIcon(.regular)
                            .frame(width: 44, height: 44).contentShape(Rectangle())
                    }
                    .accessibilityLabel("Mailboxes and filters")
                    .accessibilityIdentifier("email.other-mail-views")
                    compactMoreMenu
                }
            }
            .buttonStyle(.plain).foregroundColor(AppTheme.ink)
            .padding(.leading, 18).padding(.trailing, 8).padding(.vertical, 5)
            if let subtitle = compactMailboxLabel {
                Button { showingMailboxes = true } label: {
                    HStack(spacing: 6) {
                        Text(subtitle).veetType(.meta)
                        Image(systemName: "chevron.down").veetIcon(.small)
                    }
                    .frame(minHeight: 32)
                }
                .padding(.horizontal, 18)
            }
        }
    }

    private var compactMoreMenu: some View {
        Menu {
            Button("Refresh mail", systemImage: "arrow.clockwise") { Task { await model.refresh() } }
                .disabled(model.isRefreshing || model.unavailable)
                .accessibilityIdentifier("email.refresh")
            Button("Email learning", systemImage: "slider.horizontal.3") { showingLearning = true }
                .accessibilityIdentifier("email.learning")
            Button(colorScheme == .dark ? "Light appearance" : "Dark appearance",
                   systemImage: colorScheme == .dark ? "sun.max" : "moon") {
                appearance.theme = colorScheme == .dark ? .light : .dark
            }
            .accessibilityIdentifier("email.appearance")
            Divider()
            ClientUtilityButtons()
        } label: {
            Group {
                if model.isRefreshing { ProgressView().controlSize(.small) }
                else { Image(systemName: "ellipsis").veetIcon(.regular, weight: .medium) }
            }
            .frame(width: 44, height: 44).contentShape(Rectangle())
        }
        .menuOrder(.fixed).menuIndicator(.hidden)
        .accessibilityLabel("More")
        .accessibilityIdentifier("email.more")
    }

    private var emailHeading: some View {
        HStack(alignment: .top) {
            VStack(alignment: .leading, spacing: 4) {
                Text("Email").veetType(.display)
                Text(emailSubtitle).veetType(.meta).foregroundColor(AppTheme.inkSoft)
            }
            Spacer()
            EmailRefreshButton(model: model)
            ClientUtilitiesMenu(identifier: "email.more", mode: .email)
            EmailAppearanceButton().buttonStyle(QuietCapsuleButtonStyle())
        }
        .padding(.horizontal, 24).padding(.vertical, 16)
        .background(AppTheme.paper)
    }
    #endif

    #if os(macOS)
    /// The Mac sidebar in the design's order (MagicPath cozy-evening-6871):
    /// the mode switch and Search mail, then Mail (the collections), then
    /// More (other mail, subscriptions and learning). The account picker,
    /// Chat's pending attention and the shortcuts to the other surfaces keep
    /// their places beneath, in the same quiet rows.
    private var mailboxSidebar: some View {
        VStack(spacing: 0) {
            VStack(alignment: .leading, spacing: VeetSpace.s2) {
                ModeSegment(selected: .email, choose: openMode)
                    .frame(maxWidth: .infinity)
                searchField
            }
            .padding(.horizontal, A2Metrics.sidebarGutter).padding(.top, VeetSpace.s3).padding(.bottom, VeetSpace.s2)
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    SidebarSectionLabel(title: "Mail")
                    mailCollectionRows
                    SidebarSectionLabel(title: "More")
                    moreMailRows
                    if model.unsubscribeAvailable {
                        Button { showingSubscriptions = true } label: {
                            SidebarRow { Image(systemName: "envelope") } title: { Text("Subscriptions") }
                                .padding(.horizontal, VeetSpace.s2)
                        }.buttonStyle(.plain)
                        .accessibilityIdentifier("email.mailbox.subscriptions")
                    }
                    Button { showingLearning = true } label: {
                        SidebarRow { Image(systemName: "slider.horizontal.3") } title: { Text("Email learning") }
                            .padding(.horizontal, VeetSpace.s2)
                    }.buttonStyle(.plain)
                    otherMailDisclosure
                        .padding(.horizontal, VeetSpace.s2).padding(.top, VeetSpace.s2)
                    if !chatAttention.isEmpty {
                        SidebarSectionLabel(title: "Needs you")
                        ForEach(chatAttention) { row in
                            Button { openAttention(row.entry.sessionID) } label: {
                                SidebarRow { AttentionDot(kind: row.kind) } title: {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(row.label)
                                        Text(row.entry.title).veetType(.meta).foregroundColor(AppTheme.inkSoft).lineLimit(1)
                                    }
                                }
                                .padding(.horizontal, VeetSpace.s2)
                            }.buttonStyle(.plain)
                            .accessibilityLabel("\(row.label), \(row.entry.title)")
                            .accessibilityIdentifier("email.chat-attention.\(row.id)")
                        }
                    }
                    SidebarSectionLabel(title: "Accounts")
                    accountsPicker.padding(.horizontal, VeetSpace.s1)
                    if let pause = model.budgetPauseMessage { budgetPause(pause).padding(.top, VeetSpace.s3) }
                }
                .padding(.horizontal, A2Metrics.sidebarGutter).padding(.bottom, VeetSpace.s4)
            }
            HStack {
                Button(action: newChat) { Image(systemName: "square.and.pencil").frame(maxWidth: .infinity, minHeight: 32) }
                    .buttonStyle(.plain).foregroundColor(AppTheme.inkSoft)
                    .accessibilityLabel("New chat").help("New chat")
                    .accessibilityIdentifier("email.new-chat")
                globalButton("Chat", "bubble.left", openChat)
                globalButton("Memory", "brain", openMemory)
                globalButton("People", "person.2", openPeople)
                globalButton("Schedules", "calendar.badge.clock", openSchedules)
                globalButton("Persona", "sparkles", openPersona)
                globalButton("Settings", "gearshape", openSettings)
            }.padding(10)
        }.background(AppTheme.paperDeep)
    }
    #else
    private var mailboxSidebar: some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 8) {
                    ModeSegment(selected: .email, choose: openMode)
                    searchField
                    Button(action: newChat) { Label("New chat", systemImage: "plus").frame(maxWidth: .infinity) }
                        .primaryCapsule().accessibilityIdentifier("email.new-chat")
                    if !chatAttention.isEmpty {
                        SidebarSectionLabel(title: "Needs you")
                        ForEach(chatAttention) { row in
                            Button { openAttention(row.entry.sessionID) } label: {
                                SidebarRow { AttentionDot(kind: row.kind) } title: {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(row.label)
                                        Text(row.entry.title).veetType(.meta).foregroundColor(AppTheme.inkSoft).lineLimit(1)
                                    }
                                }
                            }.buttonStyle(.plain)
                            .accessibilityLabel("\(row.label), \(row.entry.title)")
                            .accessibilityIdentifier("email.chat-attention.\(row.id)")
                        }
                    }
                    SidebarSectionLabel(title: "Mail")
                    mailCollectionRows
                    SidebarSectionLabel(title: "More")
                    moreMailRows
                    if model.unsubscribeAvailable {
                        Button { showingSubscriptions = true } label: {
                            SidebarRow { Image(systemName: "tray.full") } title: { Text("Subscriptions") }
                        }.buttonStyle(.plain)
                        #if os(macOS)
                        .accessibilityIdentifier("email.mailbox.subscriptions")
                        #else
                        .accessibilityIdentifier("email.subscriptions.open")
                        #endif
                    }
                    Button { showingLearning = true } label: {
                        SidebarRow { Image(systemName: "slider.horizontal.3") } title: { Text("Email learning") }
                    }.buttonStyle(.plain)
                    #if os(iOS)
                    .accessibilityIdentifier("email.learning")
                    #endif
                    otherMailDisclosure
                    accountsPicker
                    if let pause = model.budgetPauseMessage { budgetPause(pause) }
                }.padding(12)
            }
        }.background(AppTheme.paperDeep)
    }

    #endif

    /// Keep the four primary mailboxes in the same order on every device.
    private var mailCollectionRows: some View {
        Group {
            mailNavigationButton("Important", symbol: "star", count: model.collectionCounts?.priority,
                                 view: "priority", identifier: "email.collection.important")
            ForEach(EmailCollection.allCases, id: \.self) { collection in
                if !directSelection { Spacer(minLength: 6) }
                mailNavigationButton(collectionTitle(collection), symbol: collectionSymbol(collection),
                                     count: model.collectionCounts?.count(for: collection),
                                     view: collection.rawValue,
                                     identifier: "email.collection.\(collectionID(collection))")
            }
        }
    }

    private var moreMailRows: some View {
        mailNavigationButton("Suspected spam", symbol: "shield.lefthalf.filled",
                             count: model.collectionCounts?.suspectedSpam, view: "suspected_spam",
                             identifier: "email.collection.suspectedSpam")
    }

    /// Share selection across sidebar rows, compact tabs and secondary mailbox buttons.
    @ViewBuilder private func mailNavigationButton(_ title: String, symbol: String, count: Int?,
                                      view: String, identifier: String) -> some View {
        let tab = !directSelection && view != "suspected_spam"
        let selected = model.listView == view
        let button = Button {
            model.setListView(view)
            showingMailboxes = false
        } label: {
            if showsMailboxSidebar {
                SidebarRow {
                    if view == "needs_you" {
                        Circle().fill(AppTheme.amber).frame(width: 6, height: 6)
                    } else {
                        Image(systemName: symbol)
                    }
                } title: {
                    Text(title).fontWeight(model.listView == view ? .medium : .regular)
                } trailing: { _ in
                    if let count { Text(count, format: .number) }
                }
                .padding(.horizontal, VeetSpace.s2)
                .background(RoundedRectangle(cornerRadius: A2Metrics.rowRadius, style: .continuous)
                    .fill(model.listView == view ? AppTheme.selected : .clear))
            } else if tab {
                HStack(spacing: 5) {
                    Text(title).veetType(.dense, weight: selected ? .semibold : .medium)
                        .foregroundColor(selected ? AppTheme.tealText : AppTheme.inkSoft)
                    if let count {
                        Text(count, format: .number).veetType(.meta).monospacedDigit()
                            .foregroundColor(selected ? AppTheme.tealText : AppTheme.inkFaint)
                    }
                }
                .fixedSize().padding(.horizontal, 2).frame(minHeight: 44)
                .contentShape(Rectangle())
                .overlay(alignment: .bottom) {
                    if selected { Capsule().fill(AppTheme.tealFill).frame(height: 2.5) }
                }
            } else {
                HStack(spacing: 6) {
                    Text(title)
                    if let count { Text(count, format: .number) }
                }
            }
        }
        .accessibilityAddTraits(model.listView == view ? .isSelected : [])
        .accessibilityIdentifier(identifier)
        if showsMailboxSidebar || tab {
            button.buttonStyle(.plain)
        } else {
            button.buttonStyle(FilterPillButtonStyle(selected: model.listView == view))
        }
    }

    private func globalButton(_ title: String, _ symbol: String, _ action: @escaping () -> Void) -> some View {
        Button(action: action) { Image(systemName: symbol).frame(maxWidth: .infinity, minHeight: 32) }
            .buttonStyle(.plain).foregroundColor(AppTheme.inkSoft)
            .accessibilityLabel(title).help(title)
            .accessibilityIdentifier("email.global.\(title.lowercased())")
    }

    private func collectionID(_ value: EmailCollection) -> String {
        switch value { case .inbox: "inbox"; case .needsYou: "needsYou"; case .handled: "handled" }
    }
    private func collectionTitle(_ value: EmailCollection) -> String {
        switch value { case .inbox: "Inbox"; case .needsYou: "Needs you"; case .handled: "Handled" }
    }
    private func collectionSymbol(_ value: EmailCollection) -> String {
        switch value { case .inbox: "tray"; case .needsYou: "flag"; case .handled: "checkmark" }
    }

    /// A paused budget is one short note on paperDeep, three lines tall with
    /// its accounting folded, so the first row still starts near the top.
    private func budgetPause(_ pause: String) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(alignment: .firstTextBaseline) {
                Label("Processing paused", systemImage: "pause.circle")
                    .veetType(.meta, weight: .semibold).foregroundColor(AppTheme.amberText)
                Spacer(minLength: 4)
                Button("Check again") { Task { await model.refresh() } }
                    .buttonStyle(.plain).veetType(.meta, weight: .medium).foregroundColor(AppTheme.tealText)
            }
            Text(pause).veetType(.meta).foregroundColor(AppTheme.inkSoft)
            HStack(alignment: .firstTextBaseline) {
                if let retryAt = model.budgetRetryAt {
                    Text("Next check: \(retryAt.formatted(date: .abbreviated, time: .shortened))")
                        .veetType(.meta).foregroundColor(AppTheme.inkSoft).lineLimit(1)
                }
                Spacer(minLength: 4)
                Button {
                    showingBudgetDetails.toggle()
                } label: {
                    Label("Details", systemImage: showingBudgetDetails ? "chevron.down" : "chevron.right")
                }
                .buttonStyle(.plain).veetType(.meta, weight: .medium).foregroundColor(AppTheme.inkSoft)
                .accessibilityValue(showingBudgetDetails ? "Expanded" : "Collapsed")
                .accessibilityIdentifier("email.budget-details")
            }
            if showingBudgetDetails {
                VStack(alignment: .leading, spacing: 3) {
                    ForEach(model.budgetPauseDetails, id: \.self) { Text($0) }
                    Text("Cached mail and editing remain available.")
                }.frame(maxWidth: .infinity, alignment: .leading)
                    .veetType(.meta).foregroundColor(AppTheme.inkSoft)
            }
        }
        .padding(8).frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(AppTheme.paperDeep))
    }

    @ViewBuilder private var inboxHeader: some View {
        if directSelection {
            VStack(alignment: .leading, spacing: 8) {
                accountsPicker
                searchField
                ScrollView(.horizontal) {
                    HStack(spacing: 8) { mailCollectionRows }
                }
                .scrollIndicators(.hidden)
                moreMailRows
                otherMailDisclosure
            }
            .padding(12)
        } else {
            // Keep all counts in view when possible. Larger text and totals can scroll.
            ViewThatFits(in: .horizontal) {
                HStack(spacing: 0) { mailCollectionRows }
                ScrollView(.horizontal) {
                    HStack(spacing: 0) { mailCollectionRows }
                }
                .scrollIndicators(.hidden)
            }
            .padding(.horizontal, 16)
        }
    }

    private var accountsPicker: some View {
        Picker("Accounts", selection: Binding(get: { model.selectedAccountID }, set: { model.setAccount($0) })) {
            Text("All accounts").tag(String?.none)
            ForEach(model.accounts) { account in Text(account.label).tag(Optional(account.id)) }
        }
        .pickerStyle(.menu).labelsHidden().accessibilityLabel("Accounts")
        .accessibilityIdentifier("email.accounts")
    }

    /// The mail search field; the Mac sidebar calls it Search mail, as the design does.
    private var searchField: some View {
        #if os(macOS)
        let prompt = showsMailboxSidebar ? "Search mail" : "Find mail"
        #else
        let prompt = "Search mail"
        #endif
        return HStack(spacing: 8) {
            Image(systemName: "magnifyingglass").foregroundColor(AppTheme.inkSoft)
            TextField(prompt, text: Binding(get: { model.searchText }, set: { model.setSearchText($0) }), prompt: .a2Prompt(prompt))
                .textFieldStyle(.plain).focused($searchFocused).accessibilityLabel("Find mail")
                .accessibilityIdentifier("email.search")
            if !model.searchText.isEmpty {
                Button {
                    model.setSearchText("")
                } label: {
                    Image(systemName: "xmark.circle.fill")
                }
                .buttonStyle(.plain).foregroundColor(AppTheme.inkSoft).accessibilityLabel("Clear search")
            }
        }
        .veetType(.ui)
        #if os(macOS)
        .padding(.horizontal, VeetSpace.s2).frame(minHeight: A2Metrics.controlHeight)
        .background(RoundedRectangle(cornerRadius: A2Metrics.fieldRadius, style: .continuous).fill(AppTheme.field))
        #else
        .padding(.horizontal, 10).frame(minHeight: A2Metrics.controlHeight + 4)
        .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(AppTheme.field))
        #endif
    }

    private var otherMailDisclosure: some View {
        VStack(alignment: .leading, spacing: 8) {
            Button {
                showingOtherMailViews.toggle()
            } label: {
                HStack {
                    Text("Find other mail")
                    Spacer()
                    Image(systemName: showingOtherMailViews ? "chevron.up" : "chevron.down")
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .veetType(.meta).foregroundColor(AppTheme.inkSoft)
            .accessibilityIdentifier("email.other-mail-views")
            .accessibilityValue(showingOtherMailViews ? "Expanded" : "Collapsed")
            if showingOtherMailViews { mailViewControl }
        }
    }

    /// Important and Other mail: a segmented control on the Mac, filter pills on touch.
    @ViewBuilder private var mailViewControl: some View {
        #if os(macOS)
        Picker("Mail view", selection: Binding(get: { model.listView }, set: { model.setListView($0) })) {
            Text("Important").tag("priority")
            Text("Other mail").tag("other")
        }.pickerStyle(.segmented).labelsHidden().accessibilityLabel("Mail view")
            .accessibilityIdentifier("email.mail-view")
        #else
        HStack(spacing: 8) {
            ForEach([("priority", "Important"), ("other", "Other mail")], id: \.0) { key, title in
                Button(title) {
                    model.setListView(key)
                    showingMailboxes = false
                }
                    .buttonStyle(FilterPillButtonStyle(selected: model.listView == key))
                    .accessibilityAddTraits(model.listView == key ? .isSelected : [])
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Mail view")
        .accessibilityIdentifier("email.mail-view")
        #endif
    }

    /// Compact filters already carry counts. Only identify a selection outside the filter row.
    private var compactMailboxLabel: String? {
        let account = model.accounts.first { $0.id == model.selectedAccountID }?.label
        let prefix = account.map { "\($0) · " } ?? ""
        if model.listView == "other" { return prefix + "Other mail" }
        if model.listView == "suspected_spam" { return prefix + "Suspected spam" }
        return account
    }

    private var emailSubtitle: String {
        let counts = EmailCollection(rawValue: model.listView) != nil ? model.collectionCounts : nil
        let count = counts?.count(for: model.collection) ?? model.items.count
        let needing = counts?.needsYou ?? model.items.filter(\.needsOwnerReply).count
        var line = "\(count) \(count == 1 ? "thread" : "threads")"
        if needing > 0 { line += " · \(needing) \(needing == 1 ? "needs" : "need") a reply" }
        return line
    }

    private var mailboxNeedsAttention: Bool {
        visibleAccounts.contains { $0.status != "ready" || $0.lastSyncedAt == nil }
    }

    private var mailboxStatus: String {
        if visibleAccounts.contains(where: { $0.hasRefreshFailure }) { return "An account couldn’t be updated" }
        if !model.isRefreshing && visibleAccounts.contains(where: { $0.status == "unavailable" }) {
            return "Waiting for an email update · results may be incomplete"
        }
        if model.isRefreshing || mailboxNeedsAttention { return "Updating mail · results may be incomplete" }
        return "Mailbox status · updated while you’re here"
    }

    private var emptyInbox: some View {
        let incomplete = model.accounts.contains { $0.status != "ready" || $0.lastSyncedAt == nil }
        return EmailEmptyState(
            symbol: model.searchText.isEmpty ? "tray" : "magnifyingglass",
            title: model.accounts.isEmpty
                ? "Your mail belongs here"
                : incomplete
                    ? "Getting your mail ready"
                    : model.searchText.isEmpty ? "Nothing needs your attention here" : "No matching mail",
            message: model.accounts.isEmpty
                ? "Connected accounts will appear here."
                : incomplete
                    ? "The scan is still incomplete. Your priorities will appear as mail is assessed."
                    : model.searchText.isEmpty
                        ? "Refresh for updates, or explore Other mail." : "Try a different name, subject, or phrase."
        )
    }

    /// Opens the selected thread directly in regular layouts or through compact navigation.
    @ViewBuilder private func threadRow(_ thread: EmailThreadView) -> some View {
        if directSelection {
            Button {
                Task { await model.openThread(thread.id) }
            } label: {
                EmailThreadRow(model: model, thread: thread)
            }
        } else {
            Button { navigationPath.append(thread.id) } label: {
                EmailThreadRow(model: model, thread: thread, compact: true)
            }
        }
    }
}

/// Row chrome from the reference: on the Mac a rounded row that takes the
/// selected tint and no separator; on touch a full-width row above a hairline.
private struct EmailRowChrome: ViewModifier {
    let selected: Bool
    let compact: Bool

    func body(content: Content) -> some View {
        #if os(macOS)
        content
            .listRowInsets(EdgeInsets(top: 8, leading: 16, bottom: 8, trailing: 16))
            .listRowSeparator(.hidden)
            .listRowBackground(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(selected ? AppTheme.selected : Color.clear)
                    .padding(.horizontal, 6).padding(.vertical, 1))
        #else
        // The 44-point archive target sits flush with the text column.
        let vertical: CGFloat = compact ? 11 : 12
        content
            .listRowInsets(EdgeInsets(top: vertical, leading: compact ? 2 : 16,
                                     bottom: vertical, trailing: compact ? 17 : 16))
            .listRowSeparatorTint(AppTheme.hairline)
            .listRowBackground(selected ? AppTheme.selected : Color.clear)
        #endif
    }
}

/// One thread as the reference draws it: who (by name) and when (by recency),
/// the subject, Veetbot's gist, and what the conversation needs from the owner
/// as a chip or compact attention line. Handled and archived mail reads in soft ink.
private struct EmailThreadRow: View {
    @ObservedObject var model: EmailViewModel
    let thread: EmailThreadView

    var compact = false
    @Environment(\.dynamicTypeSize) private var typeSize

    private var settled: Bool { thread.isHandled || thread.isArchived || thread.isInSpam }

    var body: some View {
        // Give delivery warnings and enlarged text a separate line.
        let attention = compact ? thread.compactAttention : nil
        let inline = typeSize <= .xLarge && attention == EmailThreadView.replyAttention
        let warning = inline ? nil : attention
        VStack(alignment: .leading, spacing: compact ? 2 : EmailType.rowSpacing) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(thread.correspondentsOrUnknown)
                    .veetType(EmailType.sender, weight: settled ? .regular : .semibold)
                    .foregroundColor(settled ? AppTheme.inkSoft : AppTheme.ink)
                    .lineLimit(1)
                if inline, let attention {
                    Text(attention).veetType(EmailType.note, weight: .medium)
                        .foregroundColor(AppTheme.amberText)
                        .fixedSize().padding(.vertical, 1).padding(.horizontal, 6)
                        .background(AppTheme.amberWash, in: RoundedRectangle(cornerRadius: 5))
                }
                Spacer(minLength: compact ? 0 : 4)
                // The time today, Yesterday, the weekday within the week, then the date.
                TimelineView(.everyMinute) { context in
                    Text(EmailRowDate.label(for: thread.updatedAt, relativeTo: context.date))
                        .veetType(EmailType.meta).foregroundColor(AppTheme.inkFaint).monospacedDigit().fixedSize()
                }
            }
            Text(thread.subject.isEmpty ? "No subject" : thread.subject)
                .veetType(compact ? .dense : EmailType.subject)
                .foregroundColor(settled ? AppTheme.inkSoft : AppTheme.ink).lineLimit(1)
            Text(thread.summary).veetType(EmailType.gist).foregroundColor(AppTheme.inkSoft)
                .lineLimit(compact && !typeSize.isAccessibilitySize ? 1 : 2)
                .fixedSize(horizontal: false, vertical: true)
            if !compact || warning != nil || model.accounts.count > 1 {
                HStack(alignment: .center, spacing: 6) {
                    if let warning {
                        Text(warning).veetType(EmailType.note, weight: .medium).foregroundColor(AppTheme.amberText)
                    } else if !compact {
                        EmailThreadStatus(thread: thread)
                    }
                    if model.accounts.count > 1 {
                        Spacer(minLength: 4)
                        Text(model.accounts.first { $0.id == thread.accountID }?.label ?? thread.accountID)
                            .veetType(.label, weight: .medium).foregroundColor(AppTheme.inkFaint).lineLimit(1)
                    }
                }
                .padding(.top, 1)
            }
            if !thread.complete {
                Label("Partial thread", systemImage: "exclamationmark.circle")
                    .veetType(EmailType.meta).foregroundColor(AppTheme.amberText)
            }
            if thread.isSuspectedSpam {
                Label("Suspected spam", systemImage: "exclamationmark.octagon")
                    .veetType(EmailType.meta).foregroundColor(AppTheme.amberText)
                    .accessibilityIdentifier("email.spam.tag.\(thread.id.uuidString)")
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading).contentShape(Rectangle())
    }
}

/// The Handled circle of the reference: an empty ring while the conversation
/// sits in the Inbox, a filled teal check once Gmail has archived it. It is the
/// same reversible Gmail label change under the same name, and only a
/// confirmed Inbox state fills it.
private struct EmailHandledCircle: View {
    @ObservedObject var model: EmailViewModel
    let thread: EmailThreadView
    let accessibilityID: String

    var body: some View {
        Button {
            Task { await model.setThreadArchived(thread, archived: !thread.isArchived) }
        } label: {
            ZStack {
                Circle().fill(thread.isArchived ? AppTheme.tealFill : Color.clear)
                Circle().strokeBorder(thread.isArchived ? AppTheme.tealFill : AppTheme.hairlineStrong, lineWidth: 1.5)
                if thread.isArchived {
                    Image(systemName: "checkmark")
                        .veetIcon(.small, weight: .semibold)
                        .foregroundColor(AppTheme.onTeal)
                }
            }
            .frame(width: EmailType.handledDiameter, height: EmailType.handledDiameter)
            .frame(width: EmailType.handledHit, height: EmailType.handledHit)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        // The ring, not its hit area, lines up with the sender's first line.
        .alignmentGuide(.top) { _ in (EmailType.handledHit - EmailType.handledDiameter) / 2 - 1 }
        .disabled(!model.canArchive(thread))
        .accessibilityIdentifier(accessibilityID)
        .accessibilityLabel(thread.isArchived ? "Move to Inbox" : "Archive in Gmail")
        .accessibilityValue(thread.isArchived ? "Archived" : "In Inbox")
        .help(thread.isArchived ? "Move this conversation to its Gmail account's Inbox"
              : "Archive this conversation in its originating Gmail account")
    }
}

/// The detail's archive control: the same Gmail label change as the circle,
/// named in a hairline capsule.
private struct EmailArchiveButton: View {
    @ObservedObject var model: EmailViewModel
    let thread: EmailThreadView
    let accessibilityID: String
    /// The icon alone, for a navigation bar, which draws its own glass behind it.
    var iconOnly = false

    var body: some View {
        if iconOnly {
            button.labelStyle(.iconOnly)
        } else {
            button.buttonStyle(SecondaryCapsuleButtonStyle())
        }
    }

    private var button: some View {
        Button {
            Task { await model.setThreadArchived(thread, archived: !thread.isArchived) }
        } label: {
            Label(thread.isArchived ? "Move to Inbox" : "Archive in Gmail",
                  systemImage: thread.isArchived ? "checkmark.circle.fill" : "archivebox")
        }
        .disabled(!model.canArchive(thread))
        .accessibilityIdentifier(accessibilityID)
        .accessibilityLabel(thread.isArchived ? "Move to Inbox" : "Archive in Gmail")
        .accessibilityValue(thread.isArchived ? "Archived" : "In Inbox")
        .help(thread.isArchived ? "Move this conversation to its Gmail account's Inbox"
              : "Archive this conversation in its originating Gmail account")
    }
}

/// What Gmail said about the last label change, and the way to ask again.
private struct EmailArchiveStatus: View {
    @ObservedObject var model: EmailViewModel
    let thread: EmailThreadView
    var showsAvailability = false

    var body: some View {
        if let message = model.archiveMessage(for: thread) {
            Text(message).veetType(.meta).foregroundColor(AppTheme.inkSoft)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("email.archive.status.\(thread.id.uuidString)")
            if thread.archiveOperation != nil {
                Button(thread.archiveOperation?.status == "uncertain" ? "Check recorded status" : "Check status") {
                    Task { await model.checkArchiveStatus(thread.id) }
                }
                .buttonStyle(.plain).veetType(.meta, weight: .medium).foregroundColor(AppTheme.tealText)
                .labelStyle(.titleOnly)
                .accessibilityIdentifier("email.archive.check.\(thread.id.uuidString)")
            }
        } else if showsAvailability, let reason = model.archiveUnavailableReason(for: thread) {
            Text(reason).veetType(.meta).foregroundColor(AppTheme.inkSoft)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

private struct EmailThreadScreen: View {
    private enum Field: Hashable { case to, cc, bcc, subject, body, refinement }
    @ObservedObject var model: EmailViewModel
    @ObservedObject var subscriptions: EmailSubscriptionsViewModel
    let discussInChat: () async -> Void
    /// Archive and the thread menu sit in the navigation bar beside the back
    /// button instead of on a row of their own above the subject.
    var actionsInNavigationBar = false
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.activeClientMode) private var activeMode
    @State private var refinement = ""
    @State private var showingDiscard = false
    @State private var showingExclusion = false
    @State private var showingRevisions = false
    @State private var showingEnvelope = false
    @State private var showingDetails = false
    @State private var composerClosed = false
    @State private var composing = false
    /// Reply or Draft with Veetbot has just opened the composer; see the keyboard observer.
    @State private var revealsReplyWithKeyboard = false
    @State private var undoWindowShownAt = Date.now
    @State private var previewDraftFile: EmailDraftAttachment?
    @State private var peopleLookup: PeopleLookup?
    @FocusState private var focusedField: Field?
    @FocusState private var feedbackFocused: Bool
    /// On the Mac the sender's card and Teach Veetbot live in the right panel.
    @Environment(\.inspectorReveal) private var inspectorReveal

    /// The Mac's right panel describes the thread (ADR-0237, MagicPath
    /// cozy-evening-6871): Veetbot's gist, the account, who wrote and to whom,
    /// Unsubscribe, the spam flag and Show original. Without a panel the
    /// thread describes itself.
    private var describesInline: Bool { inspectorReveal == nil }

    /// macOS jumps to avoid stale accessibility hit-testing after an animated scroll.
    private var replyScrollAnimation: Animation? {
        #if os(macOS)
        nil
        #else
        reduceMotion ? nil : .easeInOut(duration: 0.2)
        #endif
    }

    /// Keeps reading scrollable while reply and Chat actions remain reachable at the bottom edge.
    var body: some View {
        Group {
            if model.isLoadingThread {
                ProgressView("Opening thread…").frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if let thread = model.thread {
                ScrollViewReader { proxy in
                    ScrollView {
                        VStack(alignment: .leading, spacing: actionsInNavigationBar ? 14 : 22) {
                            threadHeader(thread)
                            if describesInline {
                                EmailGistBlock(thread: thread, draft: model.draft, compact: actionsInNavigationBar)
                            }
                            if let error = model.threadReadMessage {
                                Label(error, systemImage: "exclamationmark.circle").foregroundColor(AppTheme.red)
                                    .accessibilityIdentifier("email.read-error")
                            }
                            conversation(thread, proxy: proxy)
                                .id(thread.id)
                                .environment(\.emailImageLoader, { messageID, index in
                                    try await model.loadImage(threadID: thread.id, messageID: messageID, index: index)
                                })
                            if !composing {
                                if !actionsInNavigationBar { discussButton.buttonStyle(QuietCapsuleButtonStyle()) }
                                if describesInline {
                                    EmailTeachCard(model: model, explanationFocused: $feedbackFocused, compact: actionsInNavigationBar)
                                }
                            }
                            draftEditor.id("reply")
                        }
                        #if os(macOS)
                        .padding(.horizontal, VeetSpace.s6).padding(.top, VeetSpace.s4).padding(.bottom, VeetSpace.s7)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        #else
                        .padding(.horizontal, actionsInNavigationBar ? 18 : 24)
                        .padding(.top, actionsInNavigationBar ? 10 : 20)
                        .padding(.bottom, actionsInNavigationBar ? 24 : 28)
                        .frame(maxWidth: 680, alignment: .leading).frame(maxWidth: .infinity)
                        #endif
                    }
                    .accessibilityIdentifier("email.detail")
                    .safeAreaInset(edge: .bottom, spacing: 0) {
                        if !composing && model.draft?.status != "sending" {
                            HStack(spacing: 12) {
                                Button {
                                    withAnimation(replyScrollAnimation) { proxy.scrollTo("reply", anchor: .top) }
                                    Task {
                                        guard await model.selectReply(manual: true), model.selectedThreadID == thread.id else { return }
                                        composing = true
                                        composerClosed = false
                                        withAnimation(replyScrollAnimation) { proxy.scrollTo("reply", anchor: .top) }
                                        revealsReplyWithKeyboard = true
                                        focusedField = .body
                                    }
                                } label: {
                                    Label(model.draft?.isManual == true ? "Continue reply" : "Reply",
                                          systemImage: "arrowshape.turn.up.left")
                                        .frame(minWidth: actionsInNavigationBar ? 76 : nil)
                                }
                                .lineLimit(2).minimumScaleFactor(0.85)
                                .buttonStyle(PrimaryCapsuleButtonStyle(expands: !actionsInNavigationBar || model.draft?.isManual == true))
                                .disabled(!model.canSelectReply)
                                .accessibilityIdentifier("email.jump-to-reply")
                                Button {
                                    withAnimation(replyScrollAnimation) { proxy.scrollTo("reply", anchor: .top) }
                                    Task {
                                        guard await model.selectReply(manual: false), model.selectedThreadID == thread.id else { return }
                                        composing = true
                                        composerClosed = false
                                        withAnimation(replyScrollAnimation) { proxy.scrollTo("reply", anchor: .top) }
                                        revealsReplyWithKeyboard = true
                                        focusedField = .body
                                    }
                                } label: {
                                    if model.isGeneratingDraft {
                                        ProgressView(model.draftPreparationMessage)
                                    } else {
                                        Label(model.hasVeetbotDraft ? "Use Veetbot draft" : "Draft with Veetbot", systemImage: "sparkles")
                                    }
                                }
                                .lineLimit(2).minimumScaleFactor(0.85)
                                .buttonStyle(SecondaryCapsuleButtonStyle(expands: true))
                                .disabled(model.isPerformingAction || !model.canSelectReply)
                                .accessibilityIdentifier("email.draft-with-veetbot")
                            }
                            .padding(.horizontal, actionsInNavigationBar ? 18 : VeetSpace.s5)
                            .padding(.vertical, actionsInNavigationBar ? 9 : 10)
                        #if os(iOS)
                            // Leave room for the floating keyboard Done control above the keyboard.
                            .padding(.bottom, focusedField == nil && !feedbackFocused ? 0 : 44)
                        #endif
                            .background(AppTheme.paper.opacity(0.88).background(.ultraThinMaterial))
                            .overlay(alignment: .top) { HairlineDivider() }
                        }
                    }
                    #if os(iOS)
                    // Opening a reply scrolls it to the top, but on an iPhone the short composing
                    // page cannot move that far until the keyboard has taken its share of the
                    // screen, which left one line of the reply showing above the keys. The
                    // scroll is finished once the keyboard is up.
                    .onReceive(NotificationCenter.default.publisher(for: UIResponder.keyboardDidShowNotification)) { _ in
                        guard revealsReplyWithKeyboard, focusedField == .body else { return }
                        revealsReplyWithKeyboard = false
                        withAnimation(replyScrollAnimation) { proxy.scrollTo("reply", anchor: .top) }
                    }
                    #endif
                }
            } else {
                EmailEmptyState(
                    symbol: "envelope.open", title: "Make room for what matters",
                    message: "Choose a thread to read, reply, or think it through with Veetbot."
                )
                .frame(maxWidth: 400).frame(maxWidth: .infinity, maxHeight: .infinity)
                if let error = model.draftError { Text(error).foregroundColor(AppTheme.red) }
            }
        }
        .background(AppTheme.paper)
        .sheet(item: $previewDraftFile) { file in
            ArtifactViewerView(artifactID: file.artifactID, load: model.loadDraftAttachment)
        }
        .onChange(of: model.draft?.sendUndoUntil, initial: true) { undoWindowShownAt = .now }
        .onChange(of: model.selectedThreadID) { composerClosed = false; composing = false }
        .onChange(of: model.draft?.id) { if model.draft == nil { composing = false } }
        // A sent or discarded reply keeps its place on the thread, so the draft itself never clears.
        .onChange(of: model.draft?.status) {
            if model.draft?.status == "sent" || model.draft?.status == "discarded" { composing = false }
        }
        .onChange(of: focusedField) {
            if focusedField == .body { composing = true } else { revealsReplyWithKeyboard = false }
        }
        .confirmationDialog("Discard this reply?", isPresented: $showingDiscard, titleVisibility: .visible) {
            Button("Discard draft", role: .destructive) { Task { await model.discardDraft() } }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("This removes the saved reply from Veetbot. It does not change Gmail.")
        }
        .confirmationDialog("Exclude this email thread?", isPresented: $showingExclusion, titleVisibility: .visible) {
            Button("Exclude thread", role: .destructive) { Task { await model.excludeSelectedThread() } }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text(
                "Retained email source copies and learning from ‘\(model.thread?.subject ?? "this thread")’ will be removed. Gmail mail and unrelated Chat history remain."
            )
        }
        .sheet(isPresented: $showingRevisions) { EmailRevisionsScreen(model: model) }
        // One confirmation state serves both surfaces, so each presents only its own.
        .sheet(isPresented: Binding(
            get: { subscriptions.confirmation?.source == .thread },
            set: { if !$0 { subscriptions.cancelConfirmation() } })
        ) {
            EmailUnsubscribeConfirmationSheet(model: subscriptions)
        }
        #if os(iOS)
        .fullScreenCover(item: $peopleLookup) { lookup in PeopleLookupSheet(lookup: lookup) }
        #else
        .sheet(item: $peopleLookup) { lookup in PeopleLookupSheet(lookup: lookup) }
        #endif
        #if os(iOS)
            .toolbar {
                ToolbarItemGroup(placement: .keyboard) {
                    Spacer()
                    Button("Done") {
                        focusedField = nil
                        feedbackFocused = false
                    }.accessibilityIdentifier("email.keyboard-done")
                }
            }
            .toolbar {
                if actionsInNavigationBar, activeMode == .email, let thread = model.thread {
                    ToolbarItemGroup(placement: .topBarTrailing) {
                        EmailArchiveButton(
                            model: model, thread: thread, accessibilityID: "email.handled.detail", iconOnly: true)
                        threadActionsMenu(thread)
                    }
                }
            }
            // Paper behind the bar: the glass back button never floats over the subject
            // or the conversation as they scroll beneath it.
            .toolbarBackground(AppTheme.paper, for: .navigationBar)
            .toolbarBackgroundVisibility(actionsInNavigationBar ? .visible : .automatic, for: .navigationBar)
        #endif
    }

    /// The subject in the display face, then who wrote and when; the reversible
    /// handling controls sit on the line above them.
    private func threadHeader(_ thread: EmailThreadView) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            if !actionsInNavigationBar {
                HStack(alignment: .center, spacing: 8) {
                    if describesInline {
                        Label(model.accountDescription(for: thread.accountID), systemImage: "envelope")
                            .veetType(.meta).foregroundColor(AppTheme.inkFaint).lineLimit(1)
                    }
                    Spacer(minLength: 8)
                    // The capsule keeps its full name; the account label is what gives way.
                    EmailArchiveButton(model: model, thread: thread, accessibilityID: "email.handled.detail")
                        .fixedSize().layoutPriority(1)
                    threadActionsMenu(thread)
                }
            }
            // What Gmail said about an archive the owner just asked for stays
            // beside the button; why archiving is unavailable is a fact about
            // the account, which the Mac shows in the panel.
            EmailArchiveStatus(model: model, thread: thread, showsAvailability: describesInline && (!actionsInNavigationBar || showingDetails))
            VStack(alignment: .leading, spacing: 4) {
                Text(thread.subject.isEmpty ? "No subject" : thread.subject)
                    .veetType(.display)
                    .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                if actionsInNavigationBar {
                    compactSender(thread)
                } else {
                    Text("\(thread.correspondentsOrUnknown) · \(thread.updatedAt, format: .dateTime.month(.abbreviated).day())")
                        .veetType(EmailType.gist).foregroundColor(AppTheme.inkSoft)
                }
            }
            if describesInline {
                // Bulk mail only, on an account that advertises the action, with
                // verified evidence. Everything else offers nothing here.
                if let block = thread.subscription, block.canUnsubscribe,
                   model.unsubscribeSupported(for: thread.accountID) {
                    HStack(spacing: 8) {
                        Text(thread.senders.first ?? block.destination)
                            .veetType(.meta).foregroundColor(AppTheme.inkSoft).lineLimit(1)
                        Button("Unsubscribe") { subscriptions.beginUnsubscribe(thread: thread) }
                            .buttonStyle(SecondaryCapsuleButtonStyle())
                            .accessibilityLabel("Unsubscribe from \(thread.senders.first ?? block.destination)")
                            .accessibilityIdentifier("email.unsubscribe.thread")
                    }
                }
            }
            if describesInline {
                EmailSpamControls(model: model, thread: thread)
            }
        }
    }

    /// The sender line doubles as the disclosure for envelope and account details.
    private func compactSender(_ thread: EmailThreadView) -> some View {
        let messages = thread.messages ?? []
        let message = messages.count == 1 ? messages.first : nil
        let date = message?.sentAt ?? thread.updatedAt
        let summary = EmailThreadSummary.make(thread: thread, draft: model.draft)
        return VStack(alignment: .leading, spacing: 6) {
            Button {
                showingDetails.toggle()
            } label: {
                HStack(spacing: 6) {
                    Text("\(thread.correspondentsOrUnknown) · \(EmailRowDate.label(for: date, relativeTo: .now))")
                    Image(systemName: showingDetails ? "chevron.up" : "chevron.down")
                }
                .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityHint("Shows or hides message details")
            .accessibilityValue(showingDetails ? "Expanded" : "Collapsed")
            .accessibilityIdentifier("email.reader.details")
            if showingDetails {
                Text(model.accountDescription(for: thread.accountID))
                if let message {
                    Text("From: \(message.sender)")
                    recipients(message)
                    peopleButton(message)
                }
                Text(date, format: .dateTime.month().day().year().hour().minute())
                if let reason = summary.reason, !thread.needsOwnerReply {
                    Text(reason)
                }
            }
        }
        .veetType(.meta).foregroundColor(AppTheme.inkSoft)
    }

    private var discussButton: some View {
        Button { Task { await discussInChat() } } label: {
            Label("Discuss in Chat", systemImage: "bubble.left.and.bubble.right")
        }
        .accessibilityIdentifier("email.discuss")
    }

    /// Report spam and exclusion from learning, behind one ellipsis.
    private func threadActionsMenu(_ thread: EmailThreadView) -> some View {
        Menu {
            if actionsInNavigationBar { discussButton }
            Button(thread.isHandled ? "Mark not handled" : "Mark handled") {
                Task { await model.setThreadHandled(thread, handled: !thread.isHandled) }
            }
            .disabled(model.isPerformingAction)
            .accessibilityIdentifier("email.attention.toggle")
            Divider()

            if model.canReportSpam(thread), !thread.isSuspectedSpam {
                Button("Report spam") { Task { await model.setThreadSpam(thread, spam: true) } }
                    .accessibilityIdentifier("email.spam.menu.report")
            }
            Button("Exclude this thread from learning", role: .destructive) { showingExclusion = true }
        } label: {
            // The system menu button: a styled Menu hit-tests differently on
            // macOS 26 and the journeys click what sits beside it.
            Image(systemName: "ellipsis").frame(width: 32, height: 32).contentShape(Rectangle())
        }
        // The quiet icon button of the design, built as Draft options is.
        .menuStyle(.button).buttonStyle(.borderless).menuIndicator(.hidden).fixedSize()
        .foregroundColor(AppTheme.inkSoft).tint(AppTheme.inkSoft)
        .accessibilityLabel("Thread actions").help("Thread actions")
        .disabled(model.isPerformingAction)
    }

    /// Two or more messages read as a conversation, and a complex thread opens
    /// on its brief (ADR-0301); a single message stays prose.
    @ViewBuilder private func conversation(_ thread: EmailThreadView, proxy: ScrollViewProxy) -> some View {
        if (thread.messages ?? []).count >= 2 {
            let owner = model.accounts.first { $0.id == thread.accountID }?.emailAddress
            PreparedEmailConversation(thread: thread, ownerAddress: owner) { conversation, reader in
                EmailThreadConversationView(
                    thread: thread,
                    conversation: conversation,
                    showsOriginal: inspectorReveal?.showsOriginal,
                    showsSummary: !describesInline,
                    proxy: proxy,
                    onName: { message in
                        if let inspectorReveal {
                            inspectorReveal.message(message)
                        } else {
                            peopleLookup = .correspondent(message.sender, at: message.sentAt)
                        }
                    },
                    onFiles: inspectorReveal.map { reveal in { reveal.attachments() } },
                    attachmentLine: { attachmentLine($0) }, reader: reader
                )
            }
            .id(thread.id)
        } else {
            proseConversation(thread)
        }
    }

    /// The compact header already names the sender of a single message.
    private func proseConversation(_ thread: EmailThreadView) -> some View {
        let messages = thread.messages ?? []
        return VStack(alignment: .leading, spacing: 18) {
            ForEach(messages) { message in
                VStack(alignment: .leading, spacing: 10) {
                    if !actionsInNavigationBar {
                        // A sender too long to share the line puts the date below
                        // it rather than wrapping letter by letter.
                        ViewThatFits(in: .horizontal) {
                            HStack(alignment: .firstTextBaseline, spacing: 8) {
                                senderName(message)
                                Spacer(minLength: 4)
                                sentDate(message)
                            }
                            VStack(alignment: .leading, spacing: 2) {
                                senderName(message)
                                sentDate(message)
                            }
                        }
                        if describesInline {
                            peopleButton(message)
                            DisclosureGroup {
                                recipients(message)
                            } label: {
                                Text("Message details")
                            }
                            .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                        }
                    }
                    EmailReadingView(message: message, showsOriginal: inspectorReveal?.showsOriginal,
                                     compact: actionsInNavigationBar)
                    if !message.complete {
                        Label(
                            "This message is incomplete. Refresh before relying on its full contents.",
                            systemImage: "exclamationmark.circle"
                        )
                        .veetType(.ui).foregroundColor(AppTheme.amberText)
                    }
                    attachmentLine(message)
                }
                if message.id != messages.last?.id { HairlineDivider() }
            }
        }
    }

    private func peopleButton(_ message: EmailMessageView) -> some View {
        Button {
            peopleLookup = .correspondent(message.sender, at: message.sentAt)
        } label: {
            Label("View in People", systemImage: "person.crop.circle")
        }
        .buttonStyle(.plain).veetType(.meta, weight: .medium).foregroundColor(AppTheme.tealText)
        .accessibilityLabel("View people matching \(message.sender)")
        .accessibilityIdentifier("email.sender.people")
    }

    private func recipients(_ message: EmailMessageView) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Text("To: \(message.to.joined(separator: ", "))")
            if !message.cc.isEmpty { Text("Cc: \(message.cc.joined(separator: ", "))") }
        }.textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading).padding(.top, 6)
    }

    /// Who wrote, in semibold. On the Mac the name opens their card and this
    /// message's envelope in the panel.
    @ViewBuilder private func senderName(_ message: EmailMessageView) -> some View {
        if let inspectorReveal {
            Button {
                inspectorReveal.message(message)
            } label: {
                Text(message.sender).veetType(EmailType.sender, weight: .semibold).foregroundColor(AppTheme.ink)
            }
            .buttonStyle(.plain)
            #if os(macOS)
            .pointerStyle(.link)
            #endif
            .help("Show who wrote this in the panel")
            .accessibilityHint("Shows who wrote this message in the panel")
            .accessibilityIdentifier("email.sender.people")
        } else {
            Text(message.sender).veetType(EmailType.sender, weight: .semibold).textSelection(.enabled)
        }
    }

    private func sentDate(_ message: EmailMessageView) -> some View {
        Text(message.sentAt, format: .dateTime.month(.abbreviated).day().year().hour().minute())
            .veetType(EmailType.meta).foregroundColor(AppTheme.inkFaint).fixedSize()
    }

    /// Attachment names and the fact they were not read. The Mac lists them in
    /// the panel, so the message keeps one quiet line that opens that list.
    @ViewBuilder private func attachmentLine(_ message: EmailMessageView) -> some View {
        let attachments = message.attachments ?? []
        if let inspectorReveal, !attachments.isEmpty {
            Button {
                inspectorReveal.attachments()
            } label: {
                Label(attachments.count == 1 ? "1 attachment" : "\(attachments.count) attachments",
                      systemImage: "paperclip")
            }
            .buttonStyle(.plain).veetType(.meta).foregroundColor(AppTheme.inkSoft)
            .help("Show the attachments in the panel")
            .accessibilityIdentifier("email.message.attachments")
        } else {
            ForEach(Array(attachments.enumerated()), id: \.offset) { index, attachment in
                HStack(spacing: VeetSpace.s2) {
                    Label("\(attachment.filename) · attachment not read", systemImage: "paperclip")
                        .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                    Spacer(minLength: 0)
                    if let threadID = model.thread?.id {
                        EmailAttachmentSaveControl(
                            model: model,
                            key: EmailAttachmentKey(threadID: threadID, messageID: message.id, index: index),
                            attachment: attachment)
                    }
                }
            }
        }
    }

    /// Compact readers open drafts on request. Keep recovery actions and send undo reachable.
    private func showsEditor(_ draft: EmailDraftView) -> Bool {
        if draft.status == "sending" { return true }
        if composerClosed { return false }
        if !actionsInNavigationBar || composing || model.conflict != nil { return true }
        return draft.status == "failed" || draft.status == "uncertain"
            || draft.status == "awaiting_approval" || draft.stale
    }

    @ViewBuilder private var draftEditor: some View {
        if let draft = model.draft, let edit = model.currentEdit {
            draftNotices(draft, edit: edit)
        }
        if let draft = model.draft, let edit = model.currentEdit, showsEditor(draft) {
            VStack(alignment: .leading, spacing: 14) {
                HairlineDivider()
                HStack {
                    Button {
                        showingEnvelope.toggle()
                    } label: {
                        HStack(spacing: 6) {
                            Image(systemName: "arrowshape.turn.up.left")
                            Text("Reply to \(edit.to.isEmpty ? "recipient" : edit.to)").lineLimit(2)
                            Image(systemName: showingEnvelope ? "chevron.up" : "chevron.down")
                        }
                    }
                    .buttonStyle(.plain).veetType(.ui).foregroundColor(AppTheme.inkSoft)
                    .accessibilityIdentifier("email.draft-envelope")
                    .accessibilityValue(showingEnvelope ? "Expanded" : "Collapsed")
                    Spacer()
                    if draft.canEdit {
                        Button {
                            Task {
                                let selected = model.selectedThreadID
                                guard await model.saveDraft(), model.currentEdit?.isDirty == false,
                                      model.selectedThreadID == selected else { return }
                                focusedField = nil
                                composing = false
                                composerClosed = true
                            }
                        } label: {
                            Image(systemName: "xmark").frame(minWidth: A2Metrics.controlHeight, minHeight: A2Metrics.controlHeight)
                        }
                        .buttonStyle(.plain).foregroundColor(AppTheme.inkSoft)
                        .disabled(model.isSelectingReply || model.isPreparingSend || model.conflict != nil)
                        .accessibilityLabel("Close draft").accessibilityIdentifier("email.save-close")
                    }
                }.frame(minHeight: A2Metrics.controlHeight)
                draftWell(draft, edit: edit).disabled(model.isSelectingReply)
                draftActions(draft, edit: edit)
                // A refused send belongs next to the control that asked for it; above the
                // conversation it reads as the button having done nothing.
                if let error = model.draftActionMessage {
                    Label(error, systemImage: "exclamationmark.circle").foregroundColor(AppTheme.red)
                        .veetType(.ui).fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("email.action-error")
                }
                if let message = model.sendProgressMessage {
                    HStack(spacing: 8) {
                        ProgressView().controlSize(.small)
                        Text(message).veetType(.ui).foregroundColor(AppTheme.inkSoft)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    .accessibilityElement(children: .combine)
                    .accessibilityIdentifier("email.send-progress")
                }
                if let message = model.styleExampleMessage {
                    Text(message).veetType(.meta).foregroundColor(AppTheme.inkSoft)
                }
                DisclosureGroup {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack(alignment: .center, spacing: 8) {
                            TextField("How should the reply change?", text: $refinement, prompt: .a2Prompt("How should the reply change?")).focused(
                                $focusedField, equals: .refinement
                            )
                            .textFieldStyle(.plain).veetType(.ui).a2Field()
                            .disabled(model.isGeneratingDraft)
                            Button { Task { await model.generateDraft(instruction: refinement) } } label: {
                                // A rewrite takes many seconds; without this the press reads as ignored.
                                if model.isGeneratingDraft {
                                    HStack(spacing: 6) {
                                        ProgressView().controlSize(.small)
                                        Text("Refining…")
                                    }
                                } else {
                                    Text("Refine draft")
                                }
                            }
                            .buttonStyle(SecondaryCapsuleButtonStyle())
                            .disabled(
                                refinement.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                                    || model.isPerformingAction || model.conflict != nil)
                            .accessibilityIdentifier("email.refine-draft")
                        }
                        if model.isGeneratingDraft {
                            Text(model.draftPreparationMessage).veetType(.meta).foregroundColor(AppTheme.inkSoft)
                                .fixedSize(horizontal: false, vertical: true)
                                .accessibilityIdentifier("email.refine-progress")
                        }
                    }.padding(.top, 8)
                } label: {
                    Label("Refine with Veetbot", systemImage: "sparkles")
                        .veetType(.ui, weight: .medium).foregroundColor(AppTheme.inkSoft)
                }
                .tint(AppTheme.inkSoft)
            }
            .onAppear { showingEnvelope = !edit.cc.isEmpty || !edit.bcc.isEmpty }
            .onChange(of: draft.id) { showingEnvelope = !edit.cc.isEmpty || !edit.bcc.isEmpty }
            .onChange(of: draft.canEdit) { _, canEdit in if !canEdit { focusedField = nil } }
        } else {
            VStack(alignment: .leading, spacing: 10) {
                if !actionsInNavigationBar {
                    Text("Your reply").veetType(.title)
                    Text("Write your own reply, or ask Veetbot for a draft.").veetType(.ui)
                        .foregroundColor(AppTheme.inkSoft)
                }
                if model.isSelectingReply { ProgressView("Opening reply…") }
                if let error = model.draftActionMessage {
                    Label(error, systemImage: "exclamationmark.circle").foregroundColor(AppTheme.red)
                        .veetType(.ui).accessibilityIdentifier("email.action-error")
                }
            }.frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    /// Envelope details expand above the inline body. Attachments remain visible.
    private func draftWell(_ draft: EmailDraftView, edit: EmailDraftEdit) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            if showingEnvelope {
                VStack(alignment: .leading, spacing: 0) {
                    Text(draft.isManual ? "Written by you" : "Veetbot draft").veetType(.meta).foregroundColor(AppTheme.inkSoft)
                    envelopeRow("From") { Text(model.accountDescription(for: draft.accountID)).veetType(.ui) }
                    envelopeRow("To") {
                        TextField("To", text: editBinding(\.to), prompt: .a2Prompt("To")).textFieldStyle(.plain).veetType(.ui)
                            .focused($focusedField, equals: .to)
                            .accessibilityLabel("To").accessibilityIdentifier("email.draft-to")
                    }
                    envelopeField("Cc", path: \.cc, field: .cc)
                    envelopeField("Bcc", path: \.bcc, field: .bcc)
                    envelopeField("Subject", path: \.subject, field: .subject)
                }.disabled(!draft.canEdit || model.isPreparingSend)
                HairlineDivider()
            }
            let files = (draft.attachments ?? []).filter { edit.attachmentIDs.contains($0.artifactID) }
            if !files.isEmpty {
                VStack(alignment: .leading, spacing: 8) {
                    ForEach(files) { file in
                        HStack(spacing: 8) {
                            Button { previewDraftFile = file } label: {
                                Label(file.filename, systemImage: "paperclip").lineLimit(1)
                            }.buttonStyle(.plain).foregroundColor(AppTheme.tealText)
                                .accessibilityIdentifier("email.draft-file.\(file.artifactID)")
                                .help("Preview or download this attachment")
                            Spacer(minLength: 4)
                            Text(ByteCountFormatter.string(fromByteCount: Int64(file.sizeBytes), countStyle: .file))
                                .foregroundColor(AppTheme.inkSoft)
                            if draft.canEdit {
                                Button { Task { await model.removeDraftAttachment(file.artifactID) } } label: {
                                    Image(systemName: "xmark.circle")
                                }.buttonStyle(.plain).disabled(model.isPreparingSend)
                                    .accessibilityLabel("Remove \(file.filename)")
                            }
                        }.veetType(.meta)
                    }
                }.padding(Self.wellInset)
                HairlineDivider()
            }
            // `.disabled` leaves the AppKit text view editable and focused, so a draft that can
            // no longer change (sending, sent, uncertain) renders as text instead of an editor.
            // Only the editor is disabled: a disabled ancestor would also block selecting the text.
            if draft.canEdit {
                // Measure wrapped text at the editor width so the enclosing reader scrolls.
                Text(edit.body + " ").veetType(.ui).lineSpacing(5)
                    .padding(.horizontal, 5).padding(.vertical, 10)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, minHeight: 84, alignment: .topLeading)
                    .hidden().accessibilityHidden(true)
                    .overlay(alignment: .topLeading) {
                        TextEditor(text: editBinding(\.body)).veetType(.ui).lineSpacing(5)
                            .scrollContentBackground(.hidden)
                            .scrollDisabled(true)
                            .focused($focusedField, equals: .body)
                            // Only a send in progress freezes the text; feedback or a style
                            // endorsement running elsewhere must not stop the owner typing.
                            .disabled(model.isPreparingSend)
                            .accessibilityLabel("Reply body").accessibilityIdentifier("email.draft-body")
                    }
            } else {
                // No accessibilityLabel: on a selectable Text, AppKit resolves the label
                // through the text itself and recurses until the stack overflows.
                Text(edit.body).veetType(.ui).lineSpacing(5).textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .accessibilityIdentifier("email.draft-body")
                    .padding(.horizontal, 5).padding(.vertical, 10)
                    .frame(minHeight: 84, alignment: .topLeading)
            }
        }
    }

    private func draftActions(_ draft: EmailDraftView, edit: EmailDraftEdit) -> some View {
        HStack(spacing: 10) {
            Menu {
                Button("Save now") { Task { await model.saveDraft() } }
                    .disabled(!edit.isDirty || model.isSaving || model.conflict != nil)
                Button("Draft history") { showingRevisions = true }.accessibilityIdentifier(
                    "email.draft-history")
                Button("Use as writing example") { Task { await model.endorseDraftStyle() } }
                    .accessibilityIdentifier("email.endorse-style")
                    .disabled(
                        model.isPerformingAction || model.isSaving || model.conflict != nil
                            || edit.body.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                Divider()
                Button("Discard draft", role: .destructive) { showingDiscard = true }.disabled(!draft.canEdit)
            } label: {
                Label("Draft options", systemImage: "ellipsis.circle")
                    .labelStyle(.iconOnly).imageScale(.large)
                    .frame(minWidth: A2Metrics.controlHeight, minHeight: A2Metrics.controlHeight)
                    .contentShape(Rectangle())
            }
            .menuStyle(.button).buttonStyle(.borderless).menuIndicator(.hidden).fixedSize()
            .foregroundColor(AppTheme.inkSoft).tint(AppTheme.inkSoft)
            .help("Draft options")
            .accessibilityIdentifier("email.draft-options")
            Spacer()
            if draft.status == "sending", let deadline = draft.sendUndoUntil {
                TimelineView(.periodic(from: .now, by: reduceMotion ? 1 : 0.05)) { context in
                    let remaining = deadline.timeIntervalSince(context.date)
                    let duration = deadline.timeIntervalSince(undoWindowShownAt)
                    Button {
                        Task {
                            await model.undoSend()
                            guard model.draft?.id == draft.id, model.draft?.canEdit == true else { return }
                            composerClosed = false
                            composing = true
                            focusedField = .body
                        }
                    } label: {
                        Text(remaining > 0 ? "Undo" : "Sending…")
                            .veetType(.ui, weight: .medium)
                            .frame(minWidth: 84, minHeight: A2Metrics.controlHeight)
                            .foregroundColor(AppTheme.onTeal)
                            .background(AppTheme.tealFill)
                            .overlay {
                                if !reduceMotion, duration > 0 {
                                    GeometryReader { geometry in
                                        Color.white.opacity(0.18)
                                            .frame(width: geometry.size.width * min(1, max(0, remaining / duration)))
                                    }.allowsHitTesting(false)
                                }
                            }
                            .clipShape(Capsule())
                    }
                    .buttonStyle(.plain)
                    .keyboardShortcut("z", modifiers: .command)
                    .disabled(remaining <= 0 || !model.canUndoSend)
                    .accessibilityIdentifier("email.send-undo")
                }
            } else if draft.canEdit {
                Button { Task { await model.sendNow() } } label: {
                    Group {
                        if model.isPreparingSend { ProgressView("Sending…") } else { Text("Send") }
                    }.frame(minWidth: 52)
                }
                .buttonStyle(PrimaryCapsuleButtonStyle())
                .keyboardShortcut(.return, modifiers: .command)
                .disabled(!model.canReview).accessibilityIdentifier("email.send")
            }

        }
    }

    /// Distinguishes draft progress, confirmed sending, uncertainty and recoverable editing conflicts.
    /// Each notice that waits on the owner is one amber-ruled card: what happened, then the
    /// action that answers it beside the sentence.
    @ViewBuilder private func draftNotices(_ draft: EmailDraftView, edit: EmailDraftEdit) -> some View {
        if draft.stale {
            // Name the mail that stalled the reply: who wrote, when, and their first
            // line, so the decision is made from the message rather than a revision.
            let message = model.staleMailMessage()
                ?? "Read the updated thread above, then confirm your reply still fits."
            draftDecision("New mail arrived", message: message) {
                Button("I've read it, keep my reply") { Task { await model.confirmCurrentSourceReviewed() } }
                    .primaryCapsule()
                    .disabled(model.conflict != nil || model.isSaving)
            }
        }
        if draft.status == "uncertain" {
            draftDecision(
                "Send status unknown",
                message:
                    "Check the thread before taking another action. This message will not be resent automatically."
            ) { EmptyView() }
        } else if draft.status == "sent" {
            Label("Sent", systemImage: "checkmark.circle.fill").veetType(.ui, weight: .medium)
                .foregroundColor(AppTheme.tealText)
        } else if draft.isProcessing && !(draft.status == "sending" && draft.sendUndoUntil != nil) {
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text(draft.status == "sending" ? "Sending…" : model.draftPreparationMessage)
                    .veetType(.ui).foregroundColor(AppTheme.inkSoft)
            }
            .accessibilityElement(children: .combine)
        }
        if draft.approvalID != nil && !edit.isDirty && draft.status == "awaiting_approval" {
            draftDecision("Waiting for your approval", message: "Open the send request to approve or decline it.") {
                Button("Open pending approval") { Task { await model.loadReview() } }
                    .buttonStyle(SecondaryCapsuleButtonStyle()).disabled(draft.stale)
            }
        }
        if let conflict = model.conflict {
            VStack(alignment: .leading, spacing: 10) {
                AttentionCardLabel(title: "Edited on another device")
                Text("This draft changed on another device. Your edits are preserved.")
                    .veetType(.ui).foregroundColor(AppTheme.ink).fixedSize(horizontal: false, vertical: true)
                DisclosureGroup {
                    A2Quote { Text(conflict.body).veetType(.ui).textSelection(.enabled) }.padding(.top, 6)
                } label: {
                    Text("Read the server version").veetType(.ui, weight: .medium)
                        .foregroundColor(AppTheme.inkSoft)
                }
                .tint(AppTheme.inkSoft)
                HStack(spacing: 8) {
                    Button("Save my version") { Task { await model.keepLocalDraft() } }
                        .primaryCapsule()
                    Button("Use server version") { model.useServerDraft() }
                        .buttonStyle(SecondaryCapsuleButtonStyle())
                }
            }
            .attentionCard()
            .accessibilityIdentifier("email.draft-conflict")
        }
    }

    /// One decision the draft waits on: an amber eyebrow and a sentence, with
    /// its action beside them when the width allows and beneath them when not.
    private func draftDecision<Action: View>(
        _ title: String, message: String, @ViewBuilder action: () -> Action
    ) -> some View {
        let action = action()
        let words = VStack(alignment: .leading, spacing: 4) {
            AttentionCardLabel(title: title)
            Text(message).veetType(.ui).foregroundColor(AppTheme.ink)
                .fixedSize(horizontal: false, vertical: true)
        }
        return ViewThatFits(in: .horizontal) {
            HStack(alignment: .center, spacing: 16) {
                words.frame(minWidth: 220, alignment: .leading)
                Spacer(minLength: 0)
                action
            }
            VStack(alignment: .leading, spacing: 10) {
                words
                action
            }
        }
        .attentionCard()
    }

    /// The leading inset every row of the reply well shares.
    private static let wellInset: CGFloat = 14

    /// One row of the reply envelope: a faint label in a fixed column, then its value.
    private func envelopeRow<Value: View>(_ title: String, @ViewBuilder value: () -> Value) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Text(title).veetType(.ui).foregroundColor(AppTheme.inkFaint)
                .frame(width: 58, alignment: .leading)
            value()
        }
        .padding(.horizontal, Self.wellInset)
        .frame(minHeight: A2Metrics.rowHeight + 8)
    }

    /// Connects an envelope field to the versioned edit buffer and keyboard focus.
    private func envelopeField(_ title: String, path: WritableKeyPath<EmailDraftEdit, String>, field: Field)
        -> some View
    {
        envelopeRow(title) {
            TextField(title, text: editBinding(path), prompt: .a2Prompt(title)).textFieldStyle(.plain).veetType(.ui)
                .focused($focusedField, equals: field)
                .accessibilityLabel(title).accessibilityIdentifier("email.draft-\(title.lowercased())")
        }
    }

    /// Routes local text changes through the view model's autosave and conflict-preservation path.
    private func editBinding(_ path: WritableKeyPath<EmailDraftEdit, String>) -> Binding<String> {
        Binding(get: { model.currentEdit?[keyPath: path] ?? "" }, set: { model.changeEdit(path, to: $0) })
    }
}

/// Veetbot's reading of the thread behind a teal rule: the gist, then what the
/// conversation needs and why it reached the owner's attention.
/// Teach Veetbot: one card that opens into scoped importance feedback and
/// reports what was applied, with Undo. Below the conversation on touch; in
/// the Mac right panel's Context tab (ADR-0237).
struct EmailTeachCard: View {
    @ObservedObject var model: EmailViewModel
    var explanationFocused: FocusState<Bool>.Binding
    /// On the panel's paperDeep the card is a surface card behind a hairline.
    var inPanel = false
    var compact = false
    /// The thread's unapplied input. The model keeps it, so hiding this card loses nothing.
    private var draft: EmailFeedbackDraft { model.feedbackDraft }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Button {
                model.feedbackDraft.isExpanded.toggle()
            } label: {
                HStack {
                    Text("Teach Veetbot").veetType(.meta, weight: .semibold)
                    Spacer()
                    Image(systemName: draft.isExpanded ? "chevron.up" : "chevron.down").veetType(.meta)
                }.foregroundColor(AppTheme.inkSoft).contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityValue(draft.isExpanded ? "Expanded" : "Collapsed")
            .accessibilityIdentifier("email.feedback")
            if draft.isExpanded {
                feedback
            } else if !compact {
                Text("Say whether mail like this deserves your attention: this thread, a person, or a kind of content.")
                    .veetType(.meta).foregroundColor(AppTheme.inkFaint)
                    .fixedSize(horizontal: false, vertical: true)
            }
            // Importance and reply need each keep their own line and their own Undo.
            ForEach(EmailFeedbackKind.allCases, id: \.self) { kind in
                if let given = model.feedbackGiven[kind] {
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Image(systemName: "checkmark").veetType(.meta, weight: .semibold)
                        Text(given.message).veetType(.meta)
                        Button("Undo") { Task { await model.undoFeedback(kind) } }
                            .buttonStyle(.plain).veetType(.meta, weight: .medium).foregroundColor(AppTheme.tealText)
                            .accessibilityIdentifier("email.feedback-undo.\(kind.rawValue)")
                    }.foregroundColor(AppTheme.inkSoft)
                }
            }
            if model.feedbackGiven.isEmpty, let message = model.feedbackMessage {
                Label(message, systemImage: "checkmark").veetType(.meta).foregroundColor(AppTheme.inkSoft)
            }
        }
        .padding(12).frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(inPanel ? AppTheme.surface : AppTheme.paperDeep))
        .overlay {
            if inPanel { RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(AppTheme.hairline) }
        }
    }

    /// Offer explicit importance feedback with supported person and topic targets.
    private var feedback: some View {
        VStack(alignment: .leading, spacing: 12) {
            Picker("Apply to", selection: $model.feedbackDraft.target) {
                ForEach(EmailFeedbackTarget.allCases, id: \.self) { value in Text(value.title).tag(value) }
            }.pickerStyle(.menu).accessibilityIdentifier("email.feedback-target")
                .onChange(of: draft.target) { model.feedbackDraft.targetValue = "" }
            if draft.target == .person {
                Picker("Person", selection: $model.feedbackDraft.targetValue) {
                    Text("Choose a person").tag("")
                    ForEach(model.thread?.senders ?? [], id: \.self) { person in Text(person).tag(person) }
                }
                .accessibilityIdentifier("email.feedback-person")
            } else if draft.target == .topic {
                let topics = model.thread?.feedbackTopics ?? []
                ScrollView(.horizontal) {
                    HStack(spacing: 8) {
                        ForEach(topics, id: \.self) { topic in
                            Button(topic) { model.feedbackDraft.targetValue = draft.targetValue == topic ? "" : topic }
                                .buttonStyle(FilterPillButtonStyle(selected: draft.targetValue == topic))
                                .accessibilityAddTraits(draft.targetValue == topic ? .isSelected : [])
                                .accessibilityIdentifier("email.feedback-topic-chip.\(topic)")
                        }
                    }
                }
                .accessibilityIdentifier("email.feedback-topic")
                .onChange(of: topics) { _, values in
                    if !values.contains(draft.targetValue) { model.feedbackDraft.targetValue = "" }
                }
                if topics.isEmpty {
                    Text("No content topics are available yet. You can apply feedback to This thread.")
                        .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                }
            }
            TextField("Explain what matters (optional)", text: $model.feedbackDraft.explanation, prompt: .a2Prompt("Explain what matters (optional)")).focused(explanationFocused)
                .textFieldStyle(.plain).a2Field()
            Text("Is it important?").veetType(.meta).foregroundColor(AppTheme.inkSoft)
            HStack(spacing: 8) {
                choice("Important", judgment: "important", identifier: "email.feedback-important")
                choice("Less important", judgment: "less_important", identifier: "email.feedback-less-important")
            }
                .disabled(draft.target == .person && draft.targetValue.isEmpty)
                .disabled(draft.target == .topic && !(model.thread?.feedbackTopics ?? []).contains(draft.targetValue))
            HairlineDivider()
            Text("Does this thread need a reply?").veetType(.meta).foregroundColor(AppTheme.inkSoft)
            HStack(spacing: 8) {
                choice("Needs reply", judgment: "needs_reply", identifier: "email.feedback-needs-reply")
                choice("No reply needed", judgment: "no_reply_needed", identifier: "email.feedback-no-reply")
            }
        }.veetType(.ui).disabled(model.isPerformingAction).padding(.top, 4)
    }

    /// One choice in a row. The two rows are separate judgments, so a choice in one never clears
    /// the other; a row marks the choice already given for the scope now showing.
    private func choice(_ title: String, judgment: String, identifier: String) -> some View {
        let kind = EmailFeedbackKind(judgment: judgment)
        let scope = kind == .replyNeed ? EmailFeedbackTarget.thread : draft.target
        let value = kind == .replyNeed || draft.target == .thread ? "" : draft.targetValue
        let given = model.feedbackGiven[kind]
        let chosen = given?.judgment == judgment && given?.target == scope && given?.targetValue == value
        return Button(title) {
            Task {
                if kind == .replyNeed {
                    await model.giveFeedback(target: .thread, judgment: judgment)
                } else {
                    await model.giveFeedback(
                        target: draft.target, judgment: judgment, explanation: draft.explanation,
                        targetValue: draft.targetValue)
                }
            }
        }
        .buttonStyle(FilterPillButtonStyle(selected: chosen))
        .accessibilityAddTraits(chosen ? .isSelected : [])
        .accessibilityIdentifier(identifier)
    }

}

private struct EmailGistBlock: View {
    let thread: EmailThreadView
    var draft: EmailDraftView? = nil
    var compact = false

    var body: some View {
        let summary = EmailThreadSummary.make(thread: thread, draft: draft)
        VStack(alignment: .leading, spacing: 4) {
            Text("Veetbot").veetType(.meta, weight: .semibold).foregroundColor(AppTheme.tealText)
            Text(thread.summary).veetType(.ui).fixedSize(horizontal: false, vertical: true)
            if !compact {
                EmailThreadStatus(thread: thread, draft: draft, showsReason: true)
            } else if thread.needsOwnerReply {
                Text(summary.reason.map { "Needs you · \($0)" } ?? "Needs you")
                    .veetType(EmailType.note, weight: .medium).foregroundColor(AppTheme.amberText)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(.leading, 12)
        .overlay(alignment: .leading) {
            RoundedRectangle(cornerRadius: 1).fill(AppTheme.teal).frame(width: 2)
        }
    }
}

/// A message's own text, and the quoted chain ending it that the reading view folds.
struct EmailReaderSections: Equatable, Sendable {
    let current: [MarkdownContentBlock]
    let earlier: [MarkdownContentBlock]

    /// History folds only below text of the message's own. A Gmail chain must
    /// end the message, so a reply written below a quote stays in view; an
    /// Outlook header block or unquoted attribution folds what follows it, and
    /// a message that is all quote stays in view (ADR-0301).
    init(markdown: String) {
        let blocks = MarkdownContentParser.parse(markdown)
        if let start = Self.historyStart(in: blocks) {
            current = Array(blocks[..<start])
            earlier = Array(blocks[start...])
        } else {
            current = blocks
            earlier = []
        }
    }

    /// The first block of quoted history, if one starts after text of the message's own.
    private static func historyStart(in blocks: [MarkdownContentBlock]) -> Int? {
        guard blocks.count > 1 else { return nil }
        for index in 1..<blocks.count {
            if isForwardedHeader(blocks[index]) { return index }
            guard case .paragraph(let text) = blocks[index] else { continue }
            let lines = text.split(separator: "\n").map { $0.trimmingCharacters(in: .whitespaces) }
            guard let first = lines.first?.lowercased() else { continue }
            let rest = blocks[(index + 1)...]
            let quotesFollow = !rest.isEmpty && rest.allSatisfy {
                if case .blockquote = $0 { return true } else { return false }
            }
            if first.hasPrefix("on "), first.hasSuffix(" wrote:"), lines.count == 1,
                case .blockquote? = rest.first
            {
                // Gmail's chain: only quoted blocks may follow it.
                if quotesFollow { return index }
                continue
            }
            if first.hasPrefix("on "), let wrote = first.range(of: " wrote:"),
                namesAWriter(first[..<wrote.lowerBound])
            {
                return index
            }
            if first.hasPrefix("from:"), isOutlookHeader(lines.dropFirst().map { $0.lowercased() }) {
                return index
            }
            if first.range(of: #"^-{2,}\s*original message\s*-{2,}$"#, options: .regularExpression) != nil {
                return index
            }
        }
        return nil
    }

    /// The reader's collapsed envelope (`> Forwarded from …`) or a mailer's own dashed line.
    private static func isForwardedHeader(_ block: MarkdownContentBlock) -> Bool {
        if case .blockquote(let inner) = block, case .paragraph(let text)? = inner.first {
            return text.hasPrefix("Forwarded from ")
        }
        guard case .paragraph(let text) = block, let first = text.split(separator: "\n").first else { return false }
        return first.trimmingCharacters(in: .whitespaces).lowercased()
            .range(of: #"^-{2,}\s*forwarded message\s*-{2,}$"#, options: .regularExpression) != nil
    }

    /// Outlook's block names when it was sent and to whom (or about what);
    /// a From line followed only by a date is the writer's own text.
    private static func isOutlookHeader(_ lines: [String]) -> Bool {
        lines.contains { $0.hasPrefix("sent:") || $0.hasPrefix("date:") }
            && lines.contains { $0.hasPrefix("to:") || $0.hasPrefix("subject:") }
    }

    /// An attribution, unlike prose about someone writing, names an address, or
    /// a time on a date: "On the 10:30 call, Priya wrote:" stays the writer's own.
    private static func namesAWriter(_ attribution: Substring) -> Bool {
        if attribution.contains("@") { return true }
        let time = attribution.range(of: #"\b\d{1,2}:\d{2}\b"#, options: .regularExpression) != nil
        let months = "jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec"
        let date = [
            #"\b(19|20)\d{2}\b"#,
            #"\b\d{1,2}/\d{1,2}/\d{2,4}\b"#,
            #"\b(\#(months))[a-z]*\.?\s+\d{1,2}\b"#,
            #"\b\d{1,2}\s+(\#(months))[a-z]*\b"#,
        ].contains { attribution.range(of: $0, options: .regularExpression) != nil }
        return time && date
    }
}

/// Native text only: links open on a gesture; remote images and HTML never load.
struct EmailReadingView: View {
    let message: EmailMessageView
    /// The whole thread's choice from the Mac panel; nil gives this message
    /// its own Reading view and Show original switch.
    var showsOriginal: Bool? = nil
    var compact = false
    @State private var showingOriginal = false
    @State private var showingEarlier = false
    @State private var prepared: (source: String, sections: EmailReaderSections)?

    private var originalToggle: some View {
        Button(showingOriginal ? "Reading view" : "Show original") {
            showingOriginal.toggle()
        }
        .buttonStyle(.plain).veetType(.meta, weight: .medium).foregroundColor(AppTheme.tealText)
        .accessibilityIdentifier("email.reader.original")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            if let reader = message.displayReaderBody, !reader.isEmpty {
                if showsOriginal == nil && !compact {
                    HStack {
                        Text(showingOriginal ? "Original message" : "Reading view")
                            .veetType(.meta).foregroundColor(AppTheme.inkFaint)
                        Spacer()
                        originalToggle
                    }
                }
                if showsOriginal ?? showingOriginal {
                    original
                } else {
                    Group {
                        if let prepared, prepared.source == reader {
                            reading(prepared.sections)
                        } else {
                            ProgressView("Preparing message…")
                        }
                    }
                        .environment(\.openURL, OpenURLAction { url in
                            guard ["https", "http"].contains(url.scheme?.lowercased() ?? ""),
                                  url.host != nil else { return .discarded }
                            return .systemAction
                        })
                }
                if compact && showsOriginal == nil { originalToggle }
            } else {
                original
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .onChange(of: message.id) {
            showingOriginal = false
            showingEarlier = false
        }
        .task(id: message.displayReaderBody) {
            prepared = nil
            guard let reader = message.displayReaderBody, !reader.isEmpty else { return }
            do {
                let sections = try await EmailReadPreparation.run { EmailReaderSections(markdown: reader) }
                try Task.checkCancellation()
                prepared = (reader, sections)
            } catch is CancellationError { /* A newer message owns the view. */ }
            catch { /* Preparation has no other failure path. */ }
        }
    }

    /// The message's own text, with any quoted chain of replies behind its button.
    private func reading(_ sections: EmailReaderSections) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            markdown(sections.current).accessibilityIdentifier("email.reader.content")
            if !sections.earlier.isEmpty {
                Button(showingEarlier ? "Hide earlier replies" : "Show earlier replies") {
                    showingEarlier.toggle()
                }
                .buttonStyle(.plain).veetType(.meta, weight: .medium).foregroundColor(AppTheme.tealText)
                .accessibilityIdentifier("email.reader.earlier")
                if showingEarlier {
                    markdown(sections.earlier).accessibilityIdentifier("email.reader.earlierContent")
                }
            }
        }
    }

    private func markdown(_ blocks: [MarkdownContentBlock]) -> some View {
        EmailMarkdownBlocksView(blocks: blocks, messageID: message.id)
            .id(message.displayReaderBody)
            .textSelection(.enabled)
            .veetType(.ui).lineSpacing(5)
    }

    private var original: some View {
        Text(message.body).veetType(.ui).lineSpacing(5).textSelection(.enabled)
            .frame(maxWidth: .infinity, alignment: .leading)
    }
}

extension View {
    /// Hides separators for inbox notices.
    func emailHideSeparator() -> some View {
        listRowSeparator(.hidden)
    }
}

/// A flag explains itself and offers the owner's two answers; a report offers
/// its undo (ADR-0165). Below the subject on touch; atop Context on the Mac.
struct EmailSpamControls: View {
    @ObservedObject var model: EmailViewModel
    let thread: EmailThreadView

    var body: some View {
        if thread.isInSpam {
            HStack(spacing: 8) {
                Text("Reported as spam. Gmail empties Spam after thirty days.")
                    .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                    .fixedSize(horizontal: false, vertical: true)
                if model.spamSupported(for: thread.accountID) {
                    Button("Not spam") { Task { await model.setThreadSpam(thread, spam: false) } }
                        .buttonStyle(SecondaryCapsuleButtonStyle())
                        .disabled(!model.canReportSpam(thread, spam: false))
                        .accessibilityIdentifier("email.spam.restore")
                }
            }
        } else if thread.isSuspectedSpam {
            VStack(alignment: .leading, spacing: 8) {
                Label("Suspected spam", systemImage: "exclamationmark.octagon")
                    .veetType(.meta, weight: .semibold).foregroundColor(AppTheme.amberText)
                    .accessibilityIdentifier("email.spam.tag.detail")
                Text("Veetbot thinks this may be spam, so it is not in your priority list. Nothing has changed in Gmail.")
                    .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                    .fixedSize(horizontal: false, vertical: true)
                if model.spamSupported(for: thread.accountID) {
                    HStack(spacing: 8) {
                        Button("Report spam") { Task { await model.setThreadSpam(thread, spam: true) } }
                            .buttonStyle(SecondaryCapsuleButtonStyle())
                            .disabled(!model.canReportSpam(thread))
                            .accessibilityIdentifier("email.spam.report")
                        Button("Not spam") { Task { await model.clearSpamFlag(thread) } }
                            .buttonStyle(QuietCapsuleButtonStyle())
                            .accessibilityIdentifier("email.spam.clear")
                    }
                }
                if let error = model.spamFlagErrors[thread.id] {
                    Text(error).veetType(.meta).foregroundColor(AppTheme.inkSoft)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            .padding(10).frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(AppTheme.amberWash))
        }
    }
}

/// One line under the gist, as the reference writes it: an attention state
/// carries its reason in amber; a draft state reads in teal; a settled
/// conversation says so in soft ink. The detail always gives the reason.
private struct EmailThreadStatus: View {
    let thread: EmailThreadView
    var draft: EmailDraftView? = nil
    var showsReason = false

    typealias Tone = EmailThreadSummary.Tone

    private var state: (title: String, tone: Tone) { EmailThreadSummary.state(thread: thread, draft: draft) }

    private func color(for tone: Tone) -> Color {
        switch tone {
        case .attention: AppTheme.amberText
        case .draft: AppTheme.tealText
        case .settled: AppTheme.inkSoft
        }
    }

    /// Summarizes server-confirmed attention and draft state in one line.
    var body: some View {
        let (title, tone) = state
        let reason = thread.reason.trimmingCharacters(in: .whitespacesAndNewlines)
        if !showsReason {
            // In a row the state is a chip; the reason is read in the conversation.
            EmailStateChip(title: title, tone: tone)
        } else if tone == .attention, !reason.isEmpty {
            Text("\(title) · \(reason)")
                .veetType(EmailType.note, weight: .medium).foregroundColor(color(for: tone))
                .lineLimit(showsReason ? nil : 1)
                .fixedSize(horizontal: false, vertical: showsReason)
        } else {
            Text(title).veetType(EmailType.note, weight: .medium).foregroundColor(color(for: tone))
            if showsReason, !reason.isEmpty {
                Text(reason).veetType(EmailType.note).foregroundColor(AppTheme.inkSoft)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

/// A conversation's state as one short chip: an amber wash for attention, teal
/// for a draft, and bare soft ink once the conversation is settled.
private struct EmailStateChip: View {
    let title: String
    let tone: EmailThreadStatus.Tone

    var body: some View {
        Text(title)
            .veetType(EmailType.note, weight: .medium)
            .foregroundColor(foreground)
            .padding(.horizontal, tone == .settled ? 0 : 7)
            .padding(.vertical, tone == .settled ? 0 : 2)
            .background(Capsule().fill(wash))
    }

    private var foreground: Color {
        switch tone {
        case .attention: AppTheme.amberText
        case .draft: AppTheme.tealText
        case .settled: AppTheme.inkSoft
        }
    }

    private var wash: Color {
        switch tone {
        case .attention: AppTheme.amberWash
        case .draft: AppTheme.tealWash
        case .settled: .clear
        }
    }
}

/// A teal wash behind a row the last refresh brought in, fading once the eye
/// has had a moment to find it. Reduce Motion skips the wash.
private struct EmailArrivalWash: ViewModifier {
    @ObservedObject var model: EmailViewModel
    let threadID: UUID
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var washed = false

    func body(content: Content) -> some View {
        content
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(AppTheme.tealWash)
                    .padding(.horizontal, -8).padding(.vertical, -5)
                    .opacity(washed ? 1 : 0)
                    .accessibilityHidden(true)
            )
            .task(id: threadID) {
                guard model.arrivedThreadIDs.contains(threadID) else { return }
                model.acknowledgeArrival(threadID)
                guard !reduceMotion else { return }
                washed = true
                try? await Task.sleep(nanoseconds: 900_000_000)
                withAnimation(.easeOut(duration: 1.4)) { washed = false }
            }
    }
}

struct EmailEmptyState: View {
    let symbol: String
    let title: String
    let message: String
    /// Explains empty, unavailable or unselected mail states without implying a completed scan.
    var body: some View {
        VStack(spacing: 12) {
            Image(systemName: symbol).veetIcon(.emptyState).foregroundColor(AppTheme.teal)
                .frame(width: 60, height: 60).background(Circle().fill(AppTheme.tealWash))
            Text(title).veetType(.title).multilineTextAlignment(.center)
            Text(message).veetType(.ui).foregroundColor(AppTheme.inkSoft).multilineTextAlignment(.center)
        }.padding(.horizontal, 20).padding(.vertical, 36).frame(maxWidth: .infinity)
    }
}

/// Observes refresh state directly even when the window toolbar is owned by the app coordinator's view.
/// Light or dark, from the Email heading on touch and the window toolbar on the Mac.
struct EmailAppearanceButton: View {
    @EnvironmentObject private var appearance: AppearancePreferences
    @Environment(\.colorScheme) private var colorScheme

    var body: some View {
        Button { appearance.theme = colorScheme == .dark ? .light : .dark } label: {
            Image(systemName: colorScheme == .dark ? "sun.max" : "moon")
        }
        .accessibilityLabel(colorScheme == .dark ? "Switch to light appearance" : "Switch to dark appearance")
        .help(colorScheme == .dark ? "Light appearance" : "Dark appearance")
        .accessibilityIdentifier("email.appearance")
    }
}

#if os(macOS)
/// The Mac window's title while Email is showing (MagicPath
/// cozy-evening-6871): the collection in semibold, then how many
/// conversations need the owner in faint ink.
struct EmailToolbarTitle: View {
    @ObservedObject var model: EmailViewModel

    var body: some View {
        Text("\(Text(title).fontWeight(.semibold))\(Text(" · \(detail)").foregroundColor(AppTheme.inkFaint))")
            .veetType(.ui)
            .lineLimit(1)
            .accessibilityIdentifier("email.toolbar-title")
    }

    private var title: String {
        if model.listView == "priority" { return "Important" }
        if model.listView == "other" { return "Other mail" }
        if model.listView == "suspected_spam" { return "Suspected spam" }
        switch model.collection {
        case .inbox: return "Inbox"
        case .needsYou: return "Needs you"
        case .handled: return "Handled"
        }
    }

    /// Prefers the server's count across pages; older servers describe only the loaded rows.
    private var detail: String {
        if model.listView == "priority" || model.listView == "suspected_spam" {
            if let total = model.listTotal { return "\(total) \(total == 1 ? "thread" : "threads")" }
            return model.isLoading && model.items.isEmpty ? "Loading…" : "\(model.items.count) loaded"
        }
        let needing = model.collectionCounts?.count(for: .needsYou)
            ?? model.items.filter { $0.needsReply && !$0.isHandled && !$0.isArchived }.count
        if needing > 0 { return "\(needing) need\(needing == 1 ? "s" : "") you" }
        let count = model.collectionCounts?.count(for: model.collection) ?? model.items.count
        return "\(count) \(count == 1 ? "thread" : "threads")"
    }
}
#endif

struct EmailRefreshButton: View {
    @ObservedObject var model: EmailViewModel

    /// Present the manual refresh action and its loading state.
    var body: some View {
        Button {
            Task { await model.refresh() }
        } label: {
            if model.isRefreshing { ProgressView() } else { Image(systemName: "arrow.clockwise") }
        }
        .disabled(model.isRefreshing || model.unavailable)
        .accessibilityLabel("Refresh email").help("Refresh email")
        .accessibilityIdentifier("email.refresh")
    }
}

/// The head of an Email sheet: the title in the display face and the one way out.
struct EmailSheetHeader: View {
    let title: String
    var dismissTitle = "Done"
    let dismiss: () -> Void

    var body: some View {
        HStack(alignment: .firstTextBaseline) {
            Text(title).veetType(.display)
            Spacer()
            Button(dismissTitle, action: dismiss).buttonStyle(QuietCapsuleButtonStyle())
        }
    }
}

struct EmailLearningScreen: View {
    @ObservedObject var model: EmailViewModel
    @Environment(\.dismiss) private var dismiss
    @State private var resetScope: String?
    @State private var isUpdating = false

    /// Exposes learning consent, pause and reset controls together with historical retrieval progress.
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            EmailSheetHeader(title: "Email learning") { dismiss() }
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    Text(
                        "Veetbot automatically analyzes received and Sent email from the latest 90 days to learn what matters, your writing style, and useful memories shared with Chat and both accounts. Selected email content is processed by Veetbot's hosted models. This updates your assistant's preferences without fine-tuning a model."
                    )
                    .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                    .accessibilityIdentifier("email.learning-disclosure")
                    if let learning = model.learning {
                        Text(learning.paused ? "Learning is paused." : "Learning continues while Email is active.")
                        Text(
                            "\(learning.historyProcessed) \(learning.historyProcessed == 1 ? "thread" : "threads") retrieved · \(learning.styleExamples) \(learning.styleExamples == 1 ? "style example" : "style examples")"
                        )
                        .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                        Text(
                            learning.historyComplete
                                ? "The 90-day window has been retrieved; analysis continues as needed."
                                : "Retrieval of the latest 90 days is incomplete. Older history is paused."
                        )
                        .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                        Button(learning.paused ? "Resume learning" : "Pause learning") {
                            isUpdating = true
                            Task {
                                await model.setLearningPaused(!learning.paused)
                                isUpdating = false
                            }
                        }.buttonStyle(SecondaryCapsuleButtonStyle()).disabled(isUpdating)
                        HairlineDivider()
                        Text(
                            "You can correct a person or topic in a thread, undo feedback, or exclude that thread's sources."
                        )
                        Text("\(learning.excludedSources) \(learning.excludedSources == 1 ? "source" : "sources") excluded")
                            .veetType(.meta)
                        VStack(alignment: .leading, spacing: 4) {
                            Button("Reset importance preferences", role: .destructive) { resetScope = "preferences" }
                            Button("Reset writing style", role: .destructive) { resetScope = "style" }
                            Button("Reset all email learning", role: .destructive) { resetScope = "all" }
                            if model.isResettingLearning {
                                ProgressView("Resetting…").controlSize(.small)
                            }
                        }.buttonStyle(QuietCapsuleButtonStyle(tint: AppTheme.red)).disabled(model.isResettingLearning)
                        DisclosureGroup("History by account") {
                            VStack(alignment: .leading, spacing: 16) {
                                ForEach(model.accounts) { account in
                                    VStack(alignment: .leading, spacing: 5) {
                                        Text(account.label).veetType(.ui, weight: .semibold)
                                        Text("\(account.historyProcessed) \(account.historyProcessed == 1 ? "thread" : "threads") retrieved")
                                            .veetType(.ui)
                                        Text(
                                            account.historyComplete
                                                ? "The 90-day window has been retrieved; analysis continues as needed."
                                                : "More of the 90-day window remains. Older history is paused."
                                        )
                                        .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                                    }
                                }
                            }.padding(.top, 10).frame(maxWidth: .infinity, alignment: .leading)
                        }
                    } else {
                        ProgressView("Loading learning settings…")
                    }
                    if let error = model.errorMessage {
                        Text(error).foregroundColor(AppTheme.red)
                        Button("Retry") { Task { await model.loadLearning() } }
                            .buttonStyle(SecondaryCapsuleButtonStyle())
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .padding(24).sheetFrame(minWidth: 300, macMinWidth: 480, idealWidth: 540, minHeight: 400, idealHeight: 620)
        .background(AppTheme.paper)
        .task { await model.loadLearning() }
        .confirmationDialog(
            "Reset email learning?",
            isPresented: Binding(get: { resetScope != nil }, set: { if !$0 { resetScope = nil } }),
            titleVisibility: .visible
        ) {
            Button("Reset", role: .destructive) {
                guard let scope = resetScope else { return }
                resetScope = nil
                Task { await model.resetLearning(scope: scope) }
            }
            Button("Cancel", role: .cancel) { resetScope = nil }
        } message: {
            Text(
                resetScope == "style"
                    ? "Removes the learned email writing style. Source mail, your draft edits and Chat history remain."
                    : resetScope == "preferences"
                        ? "Removes learned sender and content preferences. Source mail, writing style, your draft edits and Chat history remain."
                        : "Removes learned email preferences and writing style. Source mail, your draft edits and Chat history remain."
            )
        }
    }
}

struct EmailRevisionsScreen: View {
    @ObservedObject var model: EmailViewModel
    @Environment(\.dismiss) private var dismiss
    /// Lists saved draft revisions and restores selected wording into the current edit buffer.
    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            EmailSheetHeader(title: "Draft history") { dismiss() }
            Text(
                "Earlier and conflicting versions remain available. Restoring a version fills your editor; Save creates a new revision."
            )
            .veetType(.meta).foregroundColor(AppTheme.inkSoft)
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    ForEach(Array(model.revisions.enumerated()), id: \.offset) { _, revision in
                        DisclosureGroup("Revision \(revision.revision) · \(revision.updatedAt.formatted())") {
                            VStack(alignment: .leading, spacing: 8) {
                                Text("To: \(revision.to.joined(separator: ", "))")
                                if !revision.cc.isEmpty { Text("Cc: \(revision.cc.joined(separator: ", "))") }
                                if !revision.bcc.isEmpty { Text("Bcc: \(revision.bcc.joined(separator: ", "))") }
                                Text(revision.subject).veetType(.ui, weight: .semibold)
                                Text(revision.body).textSelection(.enabled)
                                Button("Restore in editor") {
                                    model.useRevision(revision)
                                    dismiss()
                                }
                                .buttonStyle(SecondaryCapsuleButtonStyle())
                                .disabled(model.draft?.canEdit != true || model.conflict != nil)
                            }.frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                }
            }
            if let error = model.draftError { Text(error).foregroundColor(AppTheme.red) }
        }.padding(24).sheetFrame(minWidth: 300, macMinWidth: 520, idealWidth: 600, minHeight: 400)
            .background(AppTheme.paper)
            .task { await model.loadRevisions() }
    }
}

struct EmailSendReview: View {
    @ObservedObject var model: EmailViewModel
    /// Shows the frozen envelope and body before the owner explicitly approves or denies this send.
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            EmailSheetHeader(title: "Review & Send", dismissTitle: "Back to editing") { model.closeReview() }
                .padding(24)
            HairlineDivider()
            if let draft = model.reviewDraft {
                ScrollView {
                    VStack(alignment: .leading, spacing: 18) {
                        let account = model.accounts.first { $0.id == draft.accountID }
                        VStack(alignment: .leading, spacing: 6) {
                            Text("From: \(account?.emailAddress ?? account?.label ?? draft.accountID)")
                            Text("To: \(draft.to.joined(separator: ", "))")
                            if !draft.cc.isEmpty { Text("Cc: \(draft.cc.joined(separator: ", "))") }
                            if !draft.bcc.isEmpty { Text("Bcc: \(draft.bcc.joined(separator: ", "))") }
                        }.veetType(.ui).foregroundColor(AppTheme.inkSoft).textSelection(.enabled)
                        HairlineDivider()
                        Text(draft.subject).veetType(.ui, weight: .semibold)
                        if let files = draft.attachments, !files.isEmpty {
                            VStack(alignment: .leading, spacing: 6) {
                                Text("Attachments (\(files.count))").veetType(.ui, weight: .semibold)
                                ForEach(files) { file in
                                    Label(file.filename, systemImage: "paperclip").veetType(.ui)
                                }
                            }
                            .accessibilityIdentifier("email.review-attachments")
                        }
                        Text(draft.body).veetType(.ui).lineSpacing(5).textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }.padding(24).frame(maxWidth: .infinity, alignment: .leading)
                }
                HairlineDivider()
                VStack(alignment: .leading, spacing: 12) {
                    Text("Send approves this exact message once.")
                        .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                    if let error = model.draftError { Text(error).veetType(.ui).foregroundColor(AppTheme.red) }
                    HStack(spacing: 12) {
                        Button("Deny this send", role: .destructive) { Task { await model.resolveSend(.deny) } }
                            .buttonStyle(QuietCapsuleButtonStyle(tint: AppTheme.red)).disabled(model.isPerformingAction)
                        Spacer(minLength: 0)
                        Button("Send") { Task { await model.resolveSend(.approveOnce) } }
                            .primaryCapsule()
                            .disabled(model.isPerformingAction).accessibilityIdentifier("email.approve-send")
                    }
                }.padding(24)
            }
        }.sheetFrame(minWidth: 300, macMinWidth: 520, idealWidth: 600, minHeight: 400, idealHeight: 660)
            .background(AppTheme.paper)
    }
}


/// Save for one attachment, on the Mac panel and the iPhone and iPad message rows
/// (ADR-0296). What it says is the only record of the press until the chat is opened.
struct EmailAttachmentSaveControl: View {
    @ObservedObject var model: EmailViewModel
    let key: EmailAttachmentKey
    let attachment: EmailAttachmentView

    var body: some View {
        switch model.attachmentSave(key) {
        case .saving:
            ProgressView().controlSize(.small)
                .accessibilityLabel("Saving \(attachment.filename)")
                .accessibilityIdentifier("email.attachment.saving")
        case .saved:
            Label("Saved to chat", systemImage: "checkmark")
                .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                .fixedSize()
                .accessibilityIdentifier("email.attachment.saved")
        case .failed(let message):
            VStack(alignment: .trailing, spacing: 2) {
                saveButton(title: "Retry")
                Text(message).veetType(.meta).foregroundColor(AppTheme.inkFaint)
                    .multilineTextAlignment(.trailing)
                    .fixedSize(horizontal: false, vertical: true)
            }
        case nil:
            if EmailAttachmentView.canSave(size: attachment.size) {
                saveButton(title: "Save")
            } else {
                Text("Over 32 MB").veetType(.meta).foregroundColor(AppTheme.inkFaint)
                    .fixedSize()
                    .help("Too large to save. It stays in Gmail.")
            }
        }
    }

    private func saveButton(title: String) -> some View {
        Button(title) {
            Task { await model.saveAttachment(key, filename: attachment.filename) }
        }
        .buttonStyle(.plain).veetType(.meta, weight: .medium).foregroundColor(AppTheme.tealText)
        .fixedSize()
        .help("Keep a copy in this email's chat. A PDF or text file also becomes searchable.")
        .accessibilityLabel("\(title) \(attachment.filename)")
        .accessibilityIdentifier("email.attachment.save")
    }
}
