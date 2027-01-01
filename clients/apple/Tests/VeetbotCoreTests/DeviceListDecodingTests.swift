import Foundation
import Testing

@testable import VeetbotCore

/// `GET /v1/devices` lists every device of the principal, inbound surfaces
/// included. One row this client does not push to must not fail the page: the
/// Notifications settings, device registration and the forward-message intent
/// all read it.
@Suite struct DeviceListDecodingTests {
    private func device(
        _ index: Int, kind: String, platform: String, provider: String?, muted: [String] = []
    ) -> String {
        let id = String(format: "00000000-0000-0000-0000-%012d", index)
        let pushProvider = provider.map { "\"\($0)\"" } ?? "null"
        let mutedKinds = muted.map { "\"\($0)\"" }.joined(separator: ",")
        return """
            {"id":"\(id)","client_device_id":"device-\(index)","name":"Device \(index)","kind":"\(kind)",\
            "platform":"\(platform)","app_bundle_id":null,"push_provider":\(pushProvider),\
            "push_environment":null,"push_token_fingerprint":null,"push_token_updated_at":null,\
            "push_token_invalidated_at":null,"muted_kinds":[\(mutedKinds)],"capabilities":[],\
            "status":"active","revoked_at":null,"last_seen_at":"2026-12-01T00:00:00Z",\
            "created_at":"2026-12-01T00:00:00Z","updated_at":"2026-12-01T00:00:00Z"}
            """
    }

    private func page(_ rows: [String]) throws -> Page<DeviceView> {
        try JSONDecoder.server.decode(
            Page<DeviceView>.self,
            from: Data("{\"items\":[\(rows.joined(separator: ","))],\"next_cursor\":null}".utf8)
        )
    }

    @Test
    func aWhatsAppSurfaceIsListedBesideTheOwnersDevices() throws {
        let decoded = try page([
            device(1, kind: "mobile", platform: "ios", provider: "apns"),
            device(2, kind: "surface", platform: "telegram", provider: "telegram"),
            device(3, kind: "surface", platform: "whatsapp", provider: "whatsapp"),
        ])

        #expect(decoded.items.map { $0.pushProvider?.rawValue } == ["apns", "telegram", "whatsapp"])
        #expect(decoded.items.map(\.kind) == [.mobile, .surface, .surface])
    }

    @Test
    func aProviderOrMutedKindFromANewerServerReadsAsAbsent() throws {
        let decoded = try page([
            device(1, kind: "mobile", platform: "ios", provider: "apns", muted: ["run_failed"]),
            device(
                2, kind: "surface", platform: "signal", provider: "signal",
                muted: ["run_failed", "a_kind_added_later"]
            ),
            device(3, kind: "surface", platform: "telegram", provider: nil),
        ])

        #expect(decoded.items.count == 3)
        #expect(decoded.items.map { $0.pushProvider?.rawValue } == ["apns", nil, nil])
        #expect(decoded.items[1].mutedKinds == [.runFailed])
    }
}
