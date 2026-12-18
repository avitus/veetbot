import SwiftUI

#if os(iOS)
import UIKit
#else
import AppKit
#endif

struct IntegrationKeysSettingsSection: View {
    let api: VeetbotAPIClient?
    @State private var keys: [IntegrationKey] = []
    @State private var error: String?
    @State private var unavailable = false
    @State private var loaded = false
    @State private var busy = false
    @State private var editing: IntegrationKeyDraft?
    @State private var expanded: IntegrationKey.ID?
    @State private var deleting: IntegrationKey?

    var body: some View {
        VStack(alignment: .leading, spacing: VeetSpace.s5) {
            SettingsPageHeader(
                title: "Integration keys",
                summary: "Share references in chat while keeping key values private.",
                actionTitle: loaded && !unavailable ? "Add key" : nil,
                disabled: keys.count >= 100
            ) { editing = IntegrationKeyDraft() }

            if unavailable {
                Text("Integration keys aren't enabled on this Veetbot server.")
            } else {
                VStack(alignment: .leading, spacing: VeetSpace.s2) {
                    HStack {
                        SettingsGroupTitle(title: "Saved keys", icon: "key", count: keys.count)
                        Spacer()
                        Button { Task { await load() } } label: { Image(systemName: "arrow.clockwise") }
                            .accessibilityLabel("Refresh")
                            .buttonStyle(QuietIconButtonStyle())
                    }
                    if loaded {
                        A2Group {
                            if keys.isEmpty { Text("No integration keys yet.").settingsInset() }
                            ForEach(Array(keys.enumerated()), id: \.element.id) { index, key in
                                if index > 0 { HairlineDivider() }
                                keyRow(key)
                            }
                        }
                    } else if busy {
                        ProgressView()
                    }
                    if let error { Text(error).foregroundStyle(AppTheme.red) }
                }
                SettingsGroup(title: "Key privacy", icon: "checkmark.shield") {
                    SettingsRow(icon: "lock", title: "Values stay hidden",
                                detail: "Once saved, a key can’t be viewed or copied. Use narrowly scoped, read-only keys.") {}
                    HairlineDivider()
                    SettingsRow(icon: "link", title: "Access requires approval",
                                detail: "Saving a key does not test the provider or give jobs access.") {}
                }
            }
        }
        .disabled(busy)
        .task { await load() }
        .sheet(item: $editing) { draft in
            IntegrationKeyForm(api: api, draft: draft) { Task { await load() } }
        }
        .confirmationDialog("Delete this integration key?", isPresented: Binding(
            get: { deleting != nil }, set: { if !$0 { deleting = nil } }
        )) {
            if let key = deleting {
                Button("Delete key", role: .destructive) { Task { await remove(key) } }
            }
        } message: {
            Text("Approved jobs will lose access. If the key was compromised, revoke it at the provider too. Old backups may still contain it.")
        }
    }

    private func keyRow(_ key: IntegrationKey) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Button { expanded = expanded == key.id ? nil : key.id } label: {
                SettingsRow(icon: "key", title: key.label, detail: "\(key.origin) · Revision \(key.revision)") {
                    Text(key.authScheme == "bearer" ? "Bearer token" : key.authScheme)
                        .veetType(.meta).foregroundStyle(AppTheme.inkSoft)
                    Image(systemName: expanded == key.id ? "chevron.down" : "chevron.right")
                        .veetIcon(.small)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            if expanded == key.id {
                VStack(alignment: .leading, spacing: VeetSpace.s2) {
                    Text("Created \(key.createdAt.formatted()) · Updated \(key.updatedAt.formatted())")
                        .veetType(.meta).foregroundStyle(AppTheme.inkSoft)
                    ViewThatFits(in: .horizontal) {
                        HStack { keyActions(key) }.fixedSize()
                        VStack(alignment: .leading) { keyActions(key) }
                    }
                }
                .settingsInset()
            }
        }
    }

    @ViewBuilder private func keyActions(_ key: IntegrationKey) -> some View {
        Button("Copy reference") { copyReference(key.reference) }.buttonStyle(SecondaryCapsuleButtonStyle())
        Button("Replace") { editing = IntegrationKeyDraft(key: key) }.buttonStyle(QuietCapsuleButtonStyle())
        Button("Delete", role: .destructive) { deleting = key }.buttonStyle(QuietCapsuleButtonStyle())
    }

    private func load() async {
        guard let api, !busy else { return }
        busy = true
        defer { busy = false }
        do {
            keys = try await api.listIntegrationKeys().secrets
            loaded = true
            unavailable = false
            error = nil
        } catch HTTPTransportError.api(let failure) where failure.statusCode == 404 || failure.statusCode == 405 {
            keys = []
            unavailable = true
        } catch {
            self.error = "Couldn't load integration keys. Check your connection and Settings access, then refresh."
        }
    }

    private func remove(_ key: IntegrationKey) async {
        guard let api, !busy else { return }
        busy = true
        do {
            try await api.deleteIntegrationKey(key)
            keys.removeAll { $0.id == key.id }
            error = nil
        } catch {
            self.error = "Couldn't delete the key. It may have changed; refresh before trying again."
        }
        busy = false
        deleting = nil
    }

    private func copyReference(_ reference: String) {
        #if os(iOS)
        UIPasteboard.general.string = reference
        #else
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(reference, forType: .string)
        #endif
    }
}

/// Contains no key value; stable identity makes a lost-response retry safe.
struct IntegrationKeyDraft: Identifiable {
    let id: UUID
    let key: IntegrationKey?
    init(key: IntegrationKey? = nil) {
        self.key = key
        id = key?.id ?? UUID()
    }
}

private struct IntegrationKeyForm: View {
    let api: VeetbotAPIClient?
    let draft: IntegrationKeyDraft
    let saved: () -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var label = ""
    @State private var origin = ""
    @State private var scheme = "bearer"
    @State private var value = ""
    @State private var busy = false
    @State private var error: String?

    var body: some View {
        SettingsSheet(title: draft.key == nil ? "Add integration key" : "Replace integration key") {
            if let key = draft.key {
                SettingsRow(icon: "key", title: key.label, detail: "\(key.origin) · \(key.authScheme)") {}
                    .a2Card()
                Label("Existing approved jobs will use the replacement on their next request.",
                      systemImage: "exclamationmark.triangle")
                    .veetType(.ui).foregroundStyle(AppTheme.amberText)
                    .settingsInset().background(AppTheme.amberWash, in: RoundedRectangle(cornerRadius: 12))
            } else {
                SettingsField(title: "Label") {
                    TextField("Label", text: $label, prompt: .a2Prompt("Label (not the key)"))
                        .textFieldStyle(.plain).a2Field()
                }
                SettingsField(title: "HTTPS origin") {
                    TextField("HTTPS origin", text: $origin, prompt: .a2Prompt("https://api.example.com"))
                        .textFieldStyle(.plain).a2Field()
                        .autocorrectionDisabled()
                        .accessibilityIdentifier("integration-keys.origin")
                        #if os(iOS)
                        .textInputAutocapitalization(.never).keyboardType(.URL)
                        #endif
                }
                SettingsField(title: "Authentication") {
                    Picker("Authentication", selection: $scheme) {
                        Text("Bearer token").tag("bearer")
                        Text("X-API-Key").tag("x-api-key")
                    }
                    .labelsHidden().pickerStyle(.segmented)
                }
            }
            SettingsField(title: draft.key == nil ? "Key" : "New key") {
                SecureField("Key", text: $value, prompt: .a2Prompt("Enter key"))
                    .textFieldStyle(.plain).a2Field().autocorrectionDisabled().privacySensitive()
            }
            Label("The saved value cannot be viewed or copied. Use a read-only key. GET alone does not guarantee a harmless request.",
                  systemImage: "lock")
                .veetType(.meta).foregroundStyle(AppTheme.inkSoft)
                .settingsInset().background(AppTheme.paperDeep, in: RoundedRectangle(cornerRadius: 12))
            if let error { Text(error).foregroundStyle(AppTheme.red) }
            let compact = VeetType.Platform.current == .iPhone
            let layout = compact ? AnyLayout(VStackLayout()) : AnyLayout(HStackLayout())
            layout {
                if !compact { Spacer() }
                Button("Cancel") { value = ""; dismiss() }
                    .buttonStyle(QuietCapsuleButtonStyle())
                Button("Save") { Task { await save() } }
                    .primaryCapsule(expands: compact)
                    .disabled(value.isEmpty || (draft.key == nil && (label.isEmpty || origin.isEmpty)))
            }
        }
        .disabled(busy)
        .interactiveDismissDisabled(busy)
        .onDisappear { value = "" }
    }

    private func save() async {
        guard let api, !busy else { return }
        busy = true
        defer { busy = false }
        do {
            _ = try await api.saveIntegrationKey(
                id: draft.id, label: draft.key?.label ?? label,
                origin: draft.key?.origin ?? origin, authScheme: draft.key?.authScheme ?? scheme,
                value: value, expectedRevision: draft.key?.revision ?? 0
            )
            value = ""
            dismiss()
            saved()
        } catch HTTPTransportError.api(let failure) where failure.statusCode == 409 {
            value = ""
            error = "The key changed or the key limit was reached. Close this form and refresh."
        } catch {
            // Never display a server or transport description of secret input.
            self.error = "Couldn't save the key. Check the origin, key format, connection and Settings access. Retry, or cancel and refresh."
        }
    }
}
