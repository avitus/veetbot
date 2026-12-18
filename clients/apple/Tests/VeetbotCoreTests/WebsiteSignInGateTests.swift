import Foundation
import Testing

@testable import VeetbotCore

// Only one website sign-in runs at a time; Add website says so instead of
// opening a sheet whose buttons can never start one.

@Suite struct WebsiteSignInGateTests {
    private func login(_ status: BrowserAuthenticationStatus) -> BrowserAuthenticationView {
        BrowserAuthenticationView(
            id: UUID(), profileID: UUID(), status: status,
            expiresAt: Date(timeIntervalSince1970: 1_800_000_000), launchURL: nil
        )
    }

    @Test(arguments: [
        BrowserAuthenticationStatus.authenticationRequired, .needsUser, .expired, .cancelled,
    ])
    func testAnOpenLoginBlocksAddingAWebsiteAndSaysWhy(status: BrowserAuthenticationStatus) {
        #expect(WebsiteSignInGate.blocksNewSignIn(login(status)))
        #expect(WebsiteSignInGate.blockedMessage.contains("one website sign-in"))
        #expect(WebsiteSignInGate.blockedMessage.contains("Start over"))
    }

    @Test
    func testAFinishedOrAbsentLoginLeavesAddingOpen() {
        #expect(!WebsiteSignInGate.blocksNewSignIn(login(.ready)))
        #expect(!WebsiteSignInGate.blocksNewSignIn(nil))
    }
}
