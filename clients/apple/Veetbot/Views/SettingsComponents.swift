import SwiftUI

/// The sidebar and the detail list use the same classification. In particular,
/// a missing sign-in date is not evidence of either expiry or rejection.
enum SettingsReadiness: CaseIterable, Hashable {
    case attention, pending, ready

    init(_ status: MCPServerStatus) {
        switch status {
        case .ready: self = .ready
        case .signInRequired, .unknown: self = .attention
        }
    }

    init(_ status: BrowserProfileStatus) {
        switch status {
        case .ready: self = .ready
        case .provisioning: self = .pending
        case .needsUser, .authenticationRequired, .revoked: self = .attention
        }
    }

    var title: String {
        switch self {
        case .attention: return "Needs attention"
        case .pending: return "Setting up"
        case .ready: return "Ready"
        }
    }

    var icon: String {
        switch self {
        case .attention: return "exclamationmark.triangle"
        case .pending: return "clock"
        case .ready: return "checkmark.circle"
        }
    }

    var tint: Color {
        switch self {
        case .attention: return AppTheme.amberText
        case .pending: return AppTheme.inkSoft
        case .ready: return AppTheme.tealText
        }
    }
}

struct SettingsCountBadge: View {
    let count: Int
    var tint: Color = AppTheme.amberText

    var body: some View {
        if count > 0 {
            Text(verbatim: String(count))
                .veetType(.meta, weight: .semibold)
                .monospacedDigit()
                .foregroundStyle(tint)
                .padding(.horizontal, VeetSpace.s2)
                .padding(.vertical, VeetSpace.s1)
                .background(tint.opacity(0.10), in: Capsule())
        }
    }
}

struct SettingsPageHeader: View {
    let title: String
    let summary: String
    var actionTitle: String?
    var actionIdentifier: String?
    var disabled = false
    var action: (() -> Void)?

    var body: some View {
        ViewThatFits(in: .horizontal) {
            HStack(alignment: .top, spacing: VeetSpace.s4) {
                heading.fixedSize(horizontal: true, vertical: true)
                Spacer(minLength: 0)
                button.fixedSize()
            }
            VStack(alignment: .leading, spacing: VeetSpace.s3) {
                heading
                button
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var heading: some View {
        VStack(alignment: .leading, spacing: VeetSpace.s1) {
            Text(title).veetType(.display).accessibilityAddTraits(.isHeader)
            if !summary.isEmpty {
                Text(summary).veetType(.meta).foregroundStyle(AppTheme.inkSoft)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    @ViewBuilder private var button: some View {
        if let actionTitle, let action {
            Button(action: action) { Label(actionTitle, systemImage: "plus") }
                .primaryCapsule(expands: VeetType.Platform.current == .iPhone)
                .disabled(disabled)
                .accessibilityIdentifier(actionIdentifier ?? actionTitle)
        }
    }
}

struct SettingsGroupTitle: View {
    let title: String
    let icon: String
    var count: Int?
    var tint: Color = AppTheme.inkSoft

    var body: some View {
        HStack(spacing: VeetSpace.s2) {
            Label(title, systemImage: icon).veetType(.ui, weight: .semibold)
            if let count { SettingsCountBadge(count: count, tint: tint) }
        }
        .foregroundStyle(tint)
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(.isHeader)
    }
}

struct SettingsGroup<Content: View>: View {
    let title: String
    let icon: String
    var count: Int?
    var tint: Color = AppTheme.inkSoft
    @ViewBuilder let content: () -> Content

    var body: some View {
        VStack(alignment: .leading, spacing: VeetSpace.s2) {
            SettingsGroupTitle(title: title, icon: icon, count: count, tint: tint)
            A2Group { content() }
        }
    }
}

struct SettingsMark: View {
    let icon: String
    var tint: Color = AppTheme.inkSoft

    var body: some View {
        Image(systemName: icon)
            .veetIcon(.row)
            .frame(width: A2Metrics.rowHeight, height: A2Metrics.rowHeight)
            .foregroundStyle(tint)
            .background(tint.opacity(0.08), in: RoundedRectangle(cornerRadius: A2Metrics.fieldRadius))
            .accessibilityHidden(true)
    }
}

/// Native controls stay separate accessibility elements. At large type and
/// narrow widths an action can move below its description without truncating.
struct SettingsRow<Trailing: View>: View {
    let icon: String
    let title: String
    var detail: String?
    var tint: Color = AppTheme.inkSoft
    @ViewBuilder let trailing: () -> Trailing

    var body: some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: VeetSpace.s3) {
                caption.fixedSize(horizontal: true, vertical: true)
                Spacer(minLength: 0)
                trailing().fixedSize()
            }
            VStack(alignment: .leading, spacing: VeetSpace.s2) {
                caption
                trailing()
            }
        }
        .settingsInset()
    }

    private var caption: some View {
        HStack(spacing: VeetSpace.s3) {
            SettingsMark(icon: icon, tint: tint)
            VStack(alignment: .leading, spacing: VeetSpace.s1) {
                Text(title).veetType(.ui, weight: .medium)
                if let detail {
                    Text(detail).veetType(.meta).foregroundStyle(AppTheme.inkSoft)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
    }
}

extension View {
    func settingsInset() -> some View {
        frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, VeetSpace.s4)
            .padding(.vertical, VeetSpace.s3)
    }
}

struct SettingsField<Content: View>: View {
    let title: String
    var help: String?
    @ViewBuilder let content: () -> Content

    var body: some View {
        VStack(alignment: .leading, spacing: VeetSpace.s2) {
            Text(title).veetType(.meta, weight: .semibold).foregroundStyle(AppTheme.inkSoft)
            content().frame(maxWidth: .infinity, alignment: .leading)
            if let help, !help.isEmpty {
                Text(help).veetType(.meta).foregroundStyle(AppTheme.inkSoft)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

struct SettingsSheet<Content: View>: View {
    let title: String
    @ViewBuilder let content: () -> Content
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text(title).veetType(.title).accessibilityAddTraits(.isHeader)
                Spacer()
                Button { dismiss() } label: { Image(systemName: "xmark") }
                    .buttonStyle(QuietIconButtonStyle()).accessibilityLabel("Close sheet")
            }
            .padding(VeetSpace.s4)
            HairlineDivider()
            ScrollView {
                VStack(alignment: .leading, spacing: VeetSpace.s4) { content() }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(VeetSpace.s5)
            }
            .scrollDismissesKeyboard(.interactively)
        }
        .background(AppTheme.paper)
        .foregroundStyle(AppTheme.ink)
        .tint(AppTheme.tealFill)
        #if os(macOS)
        .frame(minWidth: 440, idealWidth: 620, minHeight: 380, idealHeight: 560)
        #else
        .presentationDragIndicator(.visible)
        #endif
    }
}
